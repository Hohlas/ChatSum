"""Past summaries (mixin for `service.db.Database`).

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


class SummaryQueries:
    # ── past summaries (per owner, per chat) ──────────────────────────────
    async def add_summary(self, owner_id: int, chat_id: int,
                          period: Optional[str] = None,
                          links: Optional[str] = None,
                          file_path: Optional[str] = None,
                          pub_payload: Optional[str] = None,
                          messages: Optional[int] = None,
                          now: Optional[str] = None) -> int:
        """Records one finished summary for the UI history; returns its id.

        `pub_payload` is the JSON the share buttons reproduce (see
        `service/runner.py`); NULL when there is nothing to send. `messages` is
        what the run charged the owner — the share refund returns half of it.
        """
        cur = await self._db.execute(
            "INSERT INTO summaries (owner_id, chat_id, created_at, period, links, "
            "file_path, pub_payload, messages) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(owner_id), int(chat_id), now or _utcnow_iso(), period, links,
             file_path, pub_payload, messages))
        await self._db.execute(
            "UPDATE users SET has_summary = 1 WHERE tg_user_id = ?",
            (int(owner_id),))
        await self._db.commit()
        return int(cur.lastrowid)

    async def list_summaries(self, owner_id: int, chat_id: int,
                             limit: int = 10, offset: int = 0) -> list:
        """The owner's summaries of one chat, newest first."""
        cur = await self._db.execute(
            "SELECT * FROM summaries WHERE owner_id = ? AND chat_id = ? "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (int(owner_id), int(chat_id), int(limit), int(offset)))
        return await cur.fetchall()

    async def count_summaries(self, owner_id: int, chat_id: int) -> int:
        cur = await self._db.execute(
            "SELECT COUNT(*) AS n FROM summaries WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def count_summaries_all(self, owner_id: int) -> int:
        """How many finished summaries this owner has, across all chats.

        History/statistics only. The onboarding decision (novice/menu_minimal
        and the runner's first-summary cap) uses `has_finished_summary()`, the
        single `users.has_summary` signal; `msg_used` also grows on archive
        questions and must not be used for that decision.
        """
        cur = await self._db.execute(
            "SELECT COUNT(*) AS n FROM summaries WHERE owner_id = ?",
            (int(owner_id),))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def has_finished_summary(self, owner_id: int) -> bool:
        """The owner's single «has seen a finished summary» signal.

        Reads `users.has_summary`, maintained by `add_summary`, `delete_chat`
        and backup restore. Both the UI (`service/ui_profile.py`) and the
        runner (`service/runner.py`) use this field, never `msg_used` or a
        live count of summary rows.
        """
        cur = await self._db.execute(
            "SELECT has_summary FROM users WHERE tg_user_id = ?",
            (int(owner_id),))
        row = await cur.fetchone()
        return bool(int(row["has_summary"] or 0)) if row is not None else False

    async def get_summary(self, summary_id: int,
                          owner_id: int) -> Optional[aiosqlite.Row]:
        """One history row; the owner_id makes it an ownership check."""
        cur = await self._db.execute(
            "SELECT * FROM summaries WHERE id = ? AND owner_id = ?",
            (int(summary_id), int(owner_id)))
        return await cur.fetchone()

    async def get_latest_summary(self, owner_id: int,
                                 chat_id: int) -> Optional[aiosqlite.Row]:
        """The newest finished summary of this chat — what «Опубликовать»
        posts into the source chat. The button rides the summary message, so
        the newest row is the run the owner just saw."""
        cur = await self._db.execute(
            "SELECT * FROM summaries WHERE owner_id = ? AND chat_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (int(owner_id), int(chat_id)))
        return await cur.fetchone()

    async def recent_summaries(self, owner_id: int,
                               limit: int = 10) -> list:
        """The owner's newest summaries across all chats («Последние саммари»).

        Newest first, with the `chats` row id and the display title the screen's
        buttons need. Campaign chats are left out: their digests live in the
        ops group, not in the owner's DM, and `list_chats` hides them for the
        same reason. The title comes from whichever reader membership knows it;
        the public name and finally the id are the fallback.
        """
        cur = await self._db.execute(
            """
            SELECT s.id AS summary_id, s.chat_id AS chat_id,
                   s.created_at AS created_at, c.id AS row_id,
                   COALESCE(
                     (SELECT m.title FROM memberships m
                       WHERE m.chat_id = c.chat_id
                         AND m.title IS NOT NULL AND m.title <> ''
                       ORDER BY m.joined_at DESC LIMIT 1),
                     NULLIF(c.username, ''),
                     CAST(s.chat_id AS TEXT)
                   ) AS title
            FROM summaries s
            JOIN chats c
              ON c.owner_id = s.owner_id AND c.chat_id = s.chat_id
            WHERE s.owner_id = ? AND c.campaign IS NULL
            ORDER BY s.id DESC
            LIMIT ?
            """,
            (int(owner_id), int(limit)))
        return await cur.fetchall()

    async def get_inline_summary(self, summary_id: int, owner_id: int,
                                 reader: str):
        """One specific summary in the shape the inline picker expects.

        The history share button sends the chosen record, not the chat's newest
        one; same projected columns as `list_inline_summaries`.
        """
        cur = await self._db.execute(
            """
            SELECT s.id, s.chat_id, s.created_at, s.period, s.pub_payload,
                   m.title AS title, m.username AS member_username,
                   c.username AS chat_username
            FROM summaries s
            LEFT JOIN chats c
              ON c.owner_id = s.owner_id AND c.chat_id = s.chat_id
            LEFT JOIN memberships m
              ON m.chat_id = s.chat_id AND m.reader = ?
            WHERE s.owner_id = ? AND s.id = ? AND s.pub_payload IS NOT NULL
            LIMIT 1
            """,
            (reader, int(owner_id), int(summary_id)))
        return await cur.fetchone()

    async def list_inline_summaries(self, owner_id: int, reader: str,
                                    limit: int = 20) -> list:
        """The owner's newest summary of each chat, for the inline mode.

        One row per chat (the newest with a stored publication snapshot), with
        the chat's display name from the requester's reader membership. Rows
        without a snapshot cannot be sent by the user (`pub_payload` is what
        «поделиться» reproduces) and are left out here, not in the handler.
        """
        cur = await self._db.execute(
            """
            SELECT s.id, s.chat_id, s.created_at, s.period, s.pub_payload,
                   m.title AS title, m.username AS member_username,
                   c.username AS chat_username
            FROM summaries s
            LEFT JOIN chats c
              ON c.owner_id = s.owner_id AND c.chat_id = s.chat_id
            LEFT JOIN memberships m
              ON m.chat_id = s.chat_id AND m.reader = ?
            WHERE s.owner_id = ? AND s.pub_payload IS NOT NULL
              AND s.id = (SELECT MAX(s2.id) FROM summaries s2
                           WHERE s2.owner_id = s.owner_id
                             AND s2.chat_id = s.chat_id)
            ORDER BY s.id DESC
            LIMIT ?
            """,
            (reader, int(owner_id), int(limit)))
        return await cur.fetchall()

