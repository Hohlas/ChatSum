"""Memberships, presence, pending invites and filters (mixin for `service.db.Database`).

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


class MembershipQueries:
    # ── memberships (per reader account) ──────────────────────────────────
    async def upsert_membership(self, reader: str, chat_id: int,
                                username: Optional[str] = None,
                                title: Optional[str] = None,
                                join_state: str = "unknown",
                                joined_at: Optional[str] = None) -> None:
        """Write one membership row; resets the pending re-check schedule.

        `username`/`title`/`joined_at` keep a known value when the new one is
        NULL (a later write usually knows less, not more). The schedule is
        reset on purpose: `attempts=0, next_check_at=NULL` means «a fresh
        state, check it as soon as the watcher wakes up» — only the watcher
        advances it (`mark_membership_checked`). `pending_since` is the start of
        the give-up clock, so re-adding a chat gives the request a fresh wait.
        """
        pending_since = _msknow_iso() if join_state == "pending" else None
        await self._db.execute(
            """
            INSERT INTO memberships (reader, chat_id, username, title,
                                     join_state, joined_at, attempts,
                                     next_check_at, pending_since)
            VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?)
            ON CONFLICT(reader, chat_id) DO UPDATE SET
                username = COALESCE(excluded.username, memberships.username),
                title = COALESCE(excluded.title, memberships.title),
                join_state = excluded.join_state,
                joined_at = COALESCE(excluded.joined_at, memberships.joined_at),
                attempts = 0,
                next_check_at = NULL,
                pending_since = excluded.pending_since
            """,
            (reader, int(chat_id), username, title, join_state, joined_at,
             pending_since))
        await self._db.commit()

    async def get_membership(self, reader: str, chat_id: int) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM memberships WHERE reader = ? AND chat_id = ?",
            (reader, int(chat_id)))
        return await cur.fetchone()

    async def list_memberships(self, reader: str) -> list:
        cur = await self._db.execute(
            "SELECT * FROM memberships WHERE reader = ? ORDER BY chat_id",
            (reader,))
        return await cur.fetchall()

    async def list_pending_memberships(self) -> list:
        """Every membership row whose join request waits for a chat's admins.

        The state itself lives in Telegram, not here: this table only says «a
        request was sent». The watcher (`service/membership.py`) picks the rows
        that are due (`due_memberships`) and promotes the ones that went through.
        """
        cur = await self._db.execute(
            "SELECT * FROM memberships WHERE join_state = 'pending' "
            "ORDER BY chat_id")
        return await cur.fetchall()

    async def due_memberships(self, now: Optional[str] = None) -> list:
        """Pending memberships whose next re-check is due (NULL = due)."""
        cur = await self._db.execute(
            "SELECT * FROM memberships WHERE join_state = 'pending' "
            "AND (next_check_at IS NULL OR next_check_at <= ?) "
            "ORDER BY next_check_at, chat_id",
            (now or _utcnow_iso(),))
        return await cur.fetchall()

    async def mark_membership_checked(self, reader: str, chat_id: int,
                                      attempts: int,
                                      next_check_at: Optional[str],
                                      pending_since: Optional[str] = None) -> None:
        """Records one failed re-check: how many were made and when is the next.

        `pending_since` is only written when the row has none yet: it starts the
        give-up clock (`membership.GIVE_UP_HOURS`), and a row upgraded from an
        older version has no stamp — the first re-check becomes its start.
        """
        await self._db.execute(
            "UPDATE memberships SET attempts = ?, next_check_at = ?, "
            "pending_since = COALESCE(pending_since, ?) "
            "WHERE reader = ? AND chat_id = ?",
            (int(attempts), next_check_at, pending_since, reader, int(chat_id)))
        await self._db.commit()

    async def claim_pending_membership(self, reader: str, chat_id: int,
                                       joined_at: str) -> bool:
        """Turns a pending join into `joined`; True for the caller that did it.

        Two paths settle the same row now — the poll (`membership.watch`) and
        the reader's own update stream (`membership.JoinWatcher`) — and each of
        them announces «чат подключён». The flip is a conditional write, so
        exactly one of them wins it and only the winner has news to send.
        """
        cur = await self._db.execute(
            "UPDATE memberships SET join_state = 'joined', joined_at = ?, "
            "attempts = 0, next_check_at = NULL "
            "WHERE reader = ? AND chat_id = ? AND join_state = 'pending'",
            (joined_at, reader, int(chat_id)))
        await self._db.commit()
        return cur.rowcount > 0

    async def drop_pending_membership(self, reader: str, chat_id: int) -> bool:
        """Forget a pending request nobody answered (waiting limit reached).

        Only a `pending` row can be removed here: this is the watcher of the
        OWNER's chats, which never leaves anything, and `failed` is a real
        answer from Telegram that the caller may still want to show. (The
        campaign does leave, but it marks the row `left` instead — see
        `service/outreach.py::leave_tick`.)
        """
        cur = await self._db.execute(
            "DELETE FROM memberships WHERE reader = ? AND chat_id = ? "
            "AND join_state = 'pending'", (reader, int(chat_id)))
        await self._db.commit()
        return cur.rowcount > 0

    async def mark_presence_checked(self, reader: str, chat_id: int,
                                    next_check_at: Optional[str],
                                    states=("joined",)) -> None:
        """Schedules the next «is the account still inside?» check of a chat.

        `memberships.next_check_at` is the only clock the campaign can use for
        a chat it already serves: the row is written at the join with
        `next_check_at = NULL` («check as soon as the watcher wakes up»), and
        the presence sweep (`outreach.presence_tick`) is the only writer for a
        `joined` row — the approval watcher owns `pending` ones.

        `states` lets the owner's own sweep stamp a `left` row too: a chat he
        walked out of is asked about once a day, not on every pass.
        """
        marks = ",".join("?" * len(tuple(states)))
        await self._db.execute(
            "UPDATE memberships SET next_check_at = ? "
            f"WHERE reader = ? AND chat_id = ? AND join_state IN ({marks})",
            (next_check_at, reader, int(chat_id), *tuple(states)))
        await self._db.commit()

    async def chats_to_watch(self, now: str) -> list:
        """The owner's own chats whose «are we still inside?» answer is due.

        The campaign has its own sweep over `outreach_targets`; these are the
        chats from the owner's list. Two kinds are watched:

        * published into right now (`publish_source = 1`) and joined — to
          notice an exit he made by hand;
        * already marked left (`chats.left_at`) — to notice a return.

        A `left` membership WITHOUT the mark is the campaign's own exit
        (`leave_tick`): 50 chats on 26.11.2026, and asking about them would
        manufacture fifty «вы вышли» messages about chats the owner never
        entered.

        The result is FILTERED BY READER in the caller: one chat may be joined
        by several accounts, and only the row of the account that serves it
        (`engine.reader_for_chat`) is the one to trust.
        """
        cur = await self._db.execute(
            "SELECT c.id, c.owner_id, c.chat_id, c.username, c.reader, "
            "       c.left_at, m.reader AS m_reader, m.title AS m_title, "
            "       m.join_state AS m_state, m.next_check_at AS m_next "
            "FROM chats c JOIN memberships m ON m.chat_id = c.chat_id "
            "WHERE ((c.publish_source = 1 AND m.join_state = 'joined') "
            "   OR (c.left_at IS NOT NULL "
            "       AND m.join_state IN ('joined', 'left'))) "
            "  AND (m.next_check_at IS NULL OR m.next_check_at <= ?) "
            "ORDER BY COALESCE(m.next_check_at, '') ASC, c.id ASC", (now,))
        return await cur.fetchall()

    async def mark_chat_left(self, owner_id: int, chat_id: int,
                             left_at: Optional[str] = None) -> None:
        """Records that the account is no longer in a chat of the owner's list.

        Both facts in one write: the mark he asked for (`left_at`, UTC like
        every other stamp of this table) and the publication switch off — a chat
        he walked out of must not receive a digest because a schedule still
        points at it.
        """
        await self._db.execute(
            "UPDATE chats SET left_at = COALESCE(?, left_at), "
            " publish_source = 0 WHERE owner_id = ? AND chat_id = ?",
            (left_at or _utcnow_iso(), int(owner_id), int(chat_id)))
        await self._db.commit()

    async def clear_chat_left(self, owner_id: int, chat_id: int) -> None:
        """The account is back in a chat it had left: the mark goes away.

        The publication switch is NOT restored: coming back is a fact, wanting
        the digest there again is a decision, and the owner makes it himself.
        """
        await self._db.execute(
            "UPDATE chats SET left_at = NULL WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        await self._db.commit()

    async def add_pending_invite(self, owner_id: int, reader: str,
                                 invite_hash: str, now: Optional[str] = None,
                                 via: str = "guest",
                                 title: Optional[str] = None) -> None:
        """Remembers an invite link whose join turned into a request.

        The chat id is unknown until the account is let in, so the link itself
        is the only way back to it. Repeated adds of the same link by the same
        owner keep one row (no second notice when it finally goes through).
        `via='panel'` marks a link entered in the admin panel's «чат для
        гостей»: on approval the chat must NOT be added to the presser's list.
        `title` is the chat's name as the link tells it: the request hides the
        id, and once the link dies this name is the only way to tell the person
        WHICH chat the failed connection was about.
        """
        await self._db.execute(
            "INSERT INTO pending_invites "
            "(owner_id, reader, invite_hash, attempts, next_check_at, created_at,"
            " via, title) VALUES (?, ?, ?, 0, NULL, ?, ?, ?) "
            "ON CONFLICT(owner_id, reader, invite_hash) DO UPDATE SET "
            "title = COALESCE(excluded.title, pending_invites.title)",
            (int(owner_id), reader, invite_hash, now or _utcnow_iso(),
             via or "guest", title))
        await self._db.commit()

    async def due_pending_invites(self, now: Optional[str] = None) -> list:
        cur = await self._db.execute(
            "SELECT * FROM pending_invites "
            "WHERE next_check_at IS NULL OR next_check_at <= ? "
            "ORDER BY next_check_at, id",
            (now or _utcnow_iso(),))
        return await cur.fetchall()

    async def list_pending_invites(self, reader: Optional[str] = None) -> list:
        """Every invite link whose join still waits (all readers, or one).

        The update stream (`membership.JoinWatcher`) needs the whole set: an
        update names a chat, and a chat we cannot find a membership row for may
        be exactly one of these links, whose chat id Telegram never told us.
        """
        if reader is None:
            cur = await self._db.execute(
                "SELECT * FROM pending_invites ORDER BY id")
        else:
            cur = await self._db.execute(
                "SELECT * FROM pending_invites WHERE reader = ? ORDER BY id",
                (reader,))
        return await cur.fetchall()

    async def mark_invite_checked(self, row_id: int, attempts: int,
                                  next_check_at: Optional[str]) -> None:
        await self._db.execute(
            "UPDATE pending_invites SET attempts = ?, next_check_at = ? "
            "WHERE id = ?", (int(attempts), next_check_at, int(row_id)))
        await self._db.commit()

    async def delete_pending_invite(self, row_id: int) -> bool:
        """Removes one invite row; True for the caller that removed it.

        The row is the token for «who announces the approval»: the poll and the
        update stream may both find the same link approved, and the one that
        deletes the row first is the one that tells the owner.
        """
        cur = await self._db.execute(
            "DELETE FROM pending_invites WHERE id = ?", (int(row_id),))
        await self._db.commit()
        return cur.rowcount > 0

    async def list_chat_owners(self, chat_id: int) -> list:
        """`(id, owner_id)` of every chat-list row pointing at this chat."""
        cur = await self._db.execute(
            "SELECT id, owner_id FROM chats WHERE chat_id = ? ORDER BY id",
            (int(chat_id),))
        return await cur.fetchall()

    async def count_joins_for_day(self, reader: str, day: str) -> int:
        """Join ACTIONS of one account on a given MSK day (the anti-flood cap).

        The budget is about what the account did, not about the state a chat
        ended up in (owner's rule, 24.11.2026), so three kinds of entry count:

        * `joined`, `verify` (a captcha is waiting) and `left` (we got in and
          gave the slot back) — the account really entered, `joined_at` says
          when; a later state change must not hand the budget back;
        * `pending` — the request was SENT and the chat's admins decide: the
          action already happened, and waiting for an approval that may never
          come used to hide twenty requests behind a budget meant for twenty;
        * an invite link whose join turned into a request (`pending_invites`),
          which has no chat id yet and therefore no membership row.

        `joined_at` and `pending_since` are stamped in the MSK clock
        (`service.engine.join_stamp`, `upsert_membership`) so their date
        substring is comparable with `quota.day_key()`; `pending_invites` is
        stored in UTC and is shifted here.
        """
        cur = await self._db.execute(
            "SELECT "
            " (SELECT COUNT(*) FROM memberships "
            "   WHERE reader = ? "
            "     AND ((join_state IN ('joined', 'verify', 'left') "
            "           AND joined_at IS NOT NULL "
            "           AND substr(joined_at, 1, 10) = ?) "
            "       OR (join_state = 'pending' AND pending_since IS NOT NULL "
            "           AND substr(pending_since, 1, 10) = ?))) "
            " + (SELECT COUNT(*) FROM pending_invites "
            "     WHERE reader = ? "
            "       AND substr(datetime(created_at, '+3 hours'), 1, 10) = ?) "
            " AS n",
            (reader, day, day, reader, day))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    # ── filters (per user, per chat) ──────────────────────────────────────
    async def add_filter(self, owner_id: int, chat_id: int, kind: str,
                         value: str) -> bool:
        """'excluded' | 'priority', scoped to one chat. False if already listed."""
        cur = await self._db.execute(
            "INSERT OR IGNORE INTO filters (owner_id, chat_id, kind, value) "
            "VALUES (?, ?, ?, ?)",
            (int(owner_id), int(chat_id), kind, value))
        await self._db.commit()
        return cur.rowcount > 0

    async def remove_filter(self, owner_id: int, chat_id: int, kind: str,
                            value: str) -> bool:
        cur = await self._db.execute(
            "DELETE FROM filters WHERE owner_id = ? AND chat_id = ? "
            "AND kind = ? AND value = ?",
            (int(owner_id), int(chat_id), kind, value))
        await self._db.commit()
        return cur.rowcount > 0

    async def list_filters(self, owner_id: int, chat_id: int, kind: str) -> list:
        cur = await self._db.execute(
            "SELECT value FROM filters WHERE owner_id = ? AND chat_id = ? "
            "AND kind = ? ORDER BY value",
            (int(owner_id), int(chat_id), kind))
        return [row["value"] for row in await cur.fetchall()]

