"""Chats in a user list and their reader pins (mixin for `service.db.Database`).

Extracted from the Database facade (step 5): one group of queries. It shares
`self._db` and the small helpers in `service.db_common`; the public method names
are unchanged and the facade inherits them.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite

from service.db_common import (DELIVERY_FORMATS, DEFAULT_DELIVERY, USER_ORDERS,
                               DEFAULT_USER_ORDER, USER_FILTERS, _user_filter_sql,
                               _utcnow_iso, _msknow_iso, EVENT_DETAIL_MAX)
from service.log import ev


class ChatQueries:
    # ── chats (per-user list; membership lives in `memberships`) ───────────
    async def add_chat(self, owner_id: int, chat_id: int,
                       username: Optional[str] = None,
                       now: Optional[str] = None,
                       reader: str = "") -> int:
        """Insert the user's chat row (idempotent); returns the chats row id.

        A manual add CLAIMS the chat: the campaign mark is cleared, because its
        only meaning is «keep this row out of the personal list»
        (`list_chats`). The campaign itself is unaffected — it works from
        `outreach_targets` — and `link_outreach_target` no longer re-marks a row
        the owner has taken (COALESCE there).

        `reader` is the account that will serve the chat (`engine.reader_key`,
        i.e. the guest-reader slot for a guest). It is pinned on INSERT only: a
        row that already exists keeps the account its chat history belongs to —
        switching a running chat to another account would make its membership
        unusable.
        """
        await self._db.execute(
            "INSERT INTO chats (owner_id, chat_id, username, reader, added_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, chat_id) DO UPDATE SET "
            "username = COALESCE(excluded.username, chats.username), "
            "campaign = NULL",
            (int(owner_id), int(chat_id), username, reader or "",
             now or _utcnow_iso()))
        # A manual add takes the chat out of every campaign: the owner asked for
        # it as HIS chat, and the campaign must not keep summarizing or posting
        # into it behind his back. The target row keeps its history, so the
        # report still shows what the campaign knew.
        await self.detach_outreach_target(int(owner_id), int(chat_id))
        cur = await self._db.execute(
            "SELECT id FROM chats WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return int(row["id"])

    async def detach_outreach_target(self, owner_id: int, chat_id: int) -> int:
        """Takes a chat out of the campaign: state `detached`.

        `detached` is not selected by any campaign pass — not the join, the
        check, the leave, the contacts, the fit score or the posting queue
        (`due_outreach_targets` wants `joined`). The plan re-import rewrites
        only plan fields and leaves every state field alone
        (`upsert_outreach_targets`), so editing the plan file does not
        resurrect the chat; a deliberate reset does.

        Returns how many targets changed (0 when the chat was never in a
        campaign, which is the normal case for a guest's add).
        """
        cur = await self._db.execute(
            "UPDATE outreach_targets SET join_state = 'detached', "
            "  next_run_at = NULL, updated_at = ? "
            "WHERE owner_id = ? AND chat_id = ? AND join_state != 'detached'",
            (_utcnow_iso(), int(owner_id), int(chat_id)))
        changed = max(int(cur.rowcount or 0), 0)
        await self._db.commit()
        return changed

    async def list_chats(self, owner_id: int, reader: str) -> list:
        """Rows for the chats list, joined with the chat's OWN reader account.

        Each chat remembers the account that serves it (`chats.reader`, pinned
        when the chat was added); `reader` is only the fallback for a row that
        has no pin yet — a row written before the pool, which meant the
        requester's own account ('admin' | 'guest' | 'u<tg_user_id>'). Outreach
        campaign rows are left out (`campaign IS NOT NULL`): the campaign owner
        may hold thousands of them, and they are managed from files, not from
        this screen.
        """
        cur = await self._db.execute(
            """
            SELECT c.id, c.owner_id, c.chat_id AS chat_id, c.username, c.added_at,
                   c.publish_source AS publish_source,
                   c.topic_id AS topic_id, c.topic_title AS topic_title,
                   m.title AS title,
                   m.join_state AS join_state, m.joined_at AS joined_at,
                   COALESCE(NULLIF(c.reader, ''), ?) AS reader,
                   COALESCE((SELECT MAX(s.id) FROM summaries s
                             WHERE s.owner_id = c.owner_id
                               AND s.chat_id = c.chat_id), 0)
                     > c.seen_summary_id AS has_new
            FROM chats c
            LEFT JOIN memberships m
              ON m.chat_id = c.chat_id
             AND m.reader = COALESCE(NULLIF(c.reader, ''), ?)
            WHERE c.owner_id = ? AND c.campaign IS NULL
            ORDER BY c.added_at DESC
            """,
            (reader, reader, int(owner_id)))
        return await cur.fetchall()

    async def joined_readers(self, chat_id: int) -> list:
        """Accounts that are really inside this chat right now.

        Used when a guest adds a chat: an account already in it is reused
        instead of making a second membership.
        """
        cur = await self._db.execute(
            "SELECT reader FROM memberships WHERE chat_id = ? "
            "AND join_state = 'joined'", (int(chat_id),))
        return [row["reader"] for row in await cur.fetchall()]

    async def chat_reader(self, owner_id: int, chat_id: int) -> str:
        """The account pinned to this chat row, or '' when it has no pin.

        The runner and the publisher ask this instead of deriving the account
        from the owner: one user's chats may be served by different accounts.
        """
        cur = await self._db.execute(
            "SELECT reader FROM chats WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return (row["reader"] or "") if row else ""

    async def pin_chat_reader(self, owner_id: int, chat_id: int,
                              reader: str) -> None:
        """Pins the account that serves this chat (called when it is added)."""
        await self._db.execute(
            "UPDATE chats SET reader = ? WHERE owner_id = ? AND chat_id = ?",
            (reader or "", int(owner_id), int(chat_id)))
        await self._db.commit()

    async def chats_without_reader(self) -> list:
        """Chat rows written before the pool (no account pinned yet)."""
        cur = await self._db.execute(
            "SELECT owner_id, chat_id FROM chats WHERE reader = ''")
        return await cur.fetchall()

    async def orphan_pinned_chats(self) -> list:
        """Rows pinned to an account that has NO membership record for the chat.

        A pin is written together with a membership row (joined, pending or
        failed), so «pinned, yet the account was never asked about this chat»
        means the pin was made by a backfill with a wrong rule. Such a row is
        repaired to its historical account at startup; a legitimately pinned
        chat always has its membership row and is left alone.
        """
        cur = await self._db.execute(
            """
            SELECT c.owner_id, c.chat_id, c.reader FROM chats c
            WHERE c.reader != '' AND NOT EXISTS (
              SELECT 1 FROM memberships m
               WHERE m.chat_id = c.chat_id AND m.reader = c.reader)
            """)
        return await cur.fetchall()


    async def get_chat_row_id(self, owner_id: int, chat_id: int) -> Optional[int]:
        """The owner's `chats` row id for a Telegram chat, or None.

        Used by the runner to point the summary's «Назад» button at the chat
        card; a chat that was deleted from the list simply has no row.
        """
        cur = await self._db.execute(
            "SELECT id FROM chats WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return int(row["id"]) if row else None

    async def mark_chat_seen(self, owner_id: int, chat_id: int) -> None:
        """Clears the chat's 🔥 badge: remembers the newest summary id opened.

        «New» is defined as «summaries created since the chat was last opened»
        (the bot never sees whether a delivered message was actually read), so
        opening the card or the history is what marks the chat as seen.
        """
        await self._db.execute(
            "UPDATE chats SET seen_summary_id = COALESCE("
            "  (SELECT MAX(s.id) FROM summaries s "
            "   WHERE s.owner_id = ? AND s.chat_id = ?), 0) "
            "WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id), int(owner_id), int(chat_id)))
        await self._db.commit()

    async def ensure_chat_row(self, owner_id: int, chat_id: int,
                              username: Optional[str] = None,
                              reader: str = "") -> int:
        """Insert the owner's list entry WITHOUT the add-flow side effects.

        `add_chat` is the MANUAL add: it claims the chat and detaches the
        campaign target. A mention must not do that — mentioning the bot in a
        campaign chat would silently stop its digest — so only the row is
        written here, and only after a live check proved the account is inside.
        """
        await self._db.execute(
            "INSERT INTO chats (owner_id, chat_id, username, reader, added_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, chat_id) DO UPDATE SET "
            "username = COALESCE(excluded.username, chats.username)",
            (int(owner_id), int(chat_id), username, reader or "",
             _utcnow_iso()))
        await self._db.commit()
        cur = await self._db.execute(
            "SELECT id FROM chats WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return int(row["id"])

    async def chat_row_id(self, owner_id: int, chat_id: int) -> Optional[int]:
        """The owner's `chats` row id for a Telegram chat, or None.

        Needed where a screen has no row id at all — a mention in the chat
        itself names the chat, not the owner's list entry.
        """
        cur = await self._db.execute(
            "SELECT id FROM chats WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return int(row["id"]) if row else None

    async def set_chat_topic(self, owner_id: int, chat_id: int,
                             topic_id: Optional[int],
                             title: Optional[str] = None) -> None:
        """Pins the forum topic this chat is read from and posted into.

        `topic_id` is the id of the topic's ROOT message (the value Telethon
        takes as `reply_to`); None clears the pin and returns the chat to the
        whole mixed feed. The title is kept only as a label: the same id always
        resolves back to the topic, so a renamed topic cannot break a run.
        """
        await self._db.execute(
            "UPDATE chats SET topic_id = ?, topic_title = ? "
            "WHERE owner_id = ? AND chat_id = ?",
            (None if topic_id is None else int(topic_id),
             None if topic_id is None else (title or None),
             int(owner_id), int(chat_id)))
        await self._db.commit()

    async def get_chat_topic(self, owner_id: int, chat_id: int) -> tuple:
        """`(topic_id, title)` of the chat's pinned forum topic; `(None, None)`.

        The scheduler reads it by (owner, chat) — its rows know only the chat
        id — so the topic follows the chat, not the screen that set it.
        """
        cur = await self._db.execute(
            "SELECT topic_id, topic_title FROM chats "
            "WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        if row is None or row["topic_id"] is None:
            return None, None
        return int(row["topic_id"]), (row["topic_title"] or None)

    async def get_chat(self, chat_row_id: int) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM chats WHERE id = ?", (int(chat_row_id),))
        return await cur.fetchone()

    async def get_chat_for_owner(self, chat_row_id: int,
                                 owner_id: int) -> Optional[aiosqlite.Row]:
        """Ownership check: a user may only act on their own chats rows."""
        cur = await self._db.execute(
            "SELECT * FROM chats WHERE id = ? AND owner_id = ?",
            (int(chat_row_id), int(owner_id)))
        return await cur.fetchone()

    async def get_chat_for_owner_reader(self, chat_row_id: int, owner_id: int,
                                        reader: str) -> Optional[aiosqlite.Row]:
        """Ownership check plus the reader account's membership, in one row.

        The `chats` row carries no membership state (stage 2: it belongs to a
        reader account), so screens that need both must join `memberships`
        first — indexing `join_state`/`title` on a bare chats row raises.

        The account is the chat's OWN (`c.reader`, pinned when the chat was
        added or when its account was chosen); a row from before the pool has
        no pin and falls back to `reader` — the caller's own account
        (`engine.reader_key`), which is exactly what those rows meant.
        """
        cur = await self._db.execute(
            """
            SELECT c.id, c.owner_id, c.chat_id AS chat_id, c.username, c.added_at,
                   c.publish_source AS publish_source,
                   c.topic_id AS topic_id, c.topic_title AS topic_title,
                   m.title AS title,
                   m.join_state AS join_state, m.joined_at AS joined_at,
                   COALESCE(NULLIF(c.reader, ''), ?) AS reader
            FROM chats c
            LEFT JOIN memberships m
              ON m.chat_id = c.chat_id
             AND m.reader = COALESCE(NULLIF(c.reader, ''), ?)
            WHERE c.id = ? AND c.owner_id = ?
            """,
            (reader, reader, int(chat_row_id), int(owner_id)))
        return await cur.fetchone()

    async def delete_chat(self, chat_row_id: int, owner_id: int) -> dict:
        """Remove a chat from the owner's list together with what keys to it.

        The `chats` row is the owner's list entry; filters, schedules and the
        summary history are keyed by (owner_id, chat_id). Deleting the entry
        alone left a schedule still firing for a chat the owner no longer sees
        and a filter list with no way to reach it, so all four go in one
        transaction.

        Returns {'found', 'filters', 'schedules', 'summaries', 'files'}.
        `files` are saved report paths that no summary row references any more;
        the caller deletes them from disk — this module knows nothing about the
        filesystem, and the history UI tolerates a missing file anyway.
        """
        row = await self.get_chat_for_owner(chat_row_id, owner_id)
        if row is None:
            return {'found': False, 'filters': 0, 'schedules': 0,
                    'summaries': 0, 'files': []}
        chat_id = int(row['chat_id'])
        cur = await self._db.execute(
            "SELECT DISTINCT file_path FROM summaries "
            "WHERE owner_id = ? AND chat_id = ? AND file_path IS NOT NULL",
            (int(owner_id), chat_id))
        paths = [item['file_path'] for item in await cur.fetchall()]
        counts = {}
        # Fixed table names (no user input), one statement per table.
        for table in ('filters', 'schedules', 'summaries', 'publish_state'):
            cur = await self._db.execute(
                f"DELETE FROM {table} WHERE owner_id = ? AND chat_id = ?",
                (int(owner_id), chat_id))
            counts[table] = max(int(cur.rowcount or 0), 0)
        await self._db.execute(
            "DELETE FROM chats WHERE id = ? AND owner_id = ?",
            (int(chat_row_id), int(owner_id)))
        # Keep the single onboarding signal in step with the history rows:
        # deleting the owner's only summarized chat makes him a novice again.
        await self._db.execute(
            "UPDATE users SET has_summary = CASE WHEN EXISTS ("
            "  SELECT 1 FROM summaries s WHERE s.owner_id = ?"
            ") THEN 1 ELSE 0 END WHERE tg_user_id = ?",
            (int(owner_id), int(owner_id)))
        await self._db.commit()
        files = []
        for path in paths:
            cur = await self._db.execute(
                "SELECT 1 FROM summaries WHERE file_path = ? LIMIT 1", (path,))
            if await cur.fetchone() is None:
                files.append(path)
        return {'found': True, 'filters': counts['filters'],
                'schedules': counts['schedules'],
                'summaries': counts['summaries'], 'files': files}

