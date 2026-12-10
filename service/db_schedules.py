"""Schedules (mixin for `service.db.Database`).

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


class ScheduleQueries:
    # ── schedules (per user, per chat, MSK) ───────────────────────────────
    async def add_schedule(self, owner_id: int, chat_id: int, hhmm: str,
                           period: str, username: Optional[str] = None,
                           title: Optional[str] = None,
                           days: Optional[str] = None,
                           min_messages: Optional[int] = None) -> int:
        """Returns the new row id, or 0 if an identical row already exists.

        `days` is the ISO weekday list ('1,3,5'); None or '' means every day.
        `min_messages` is the «few new messages» condition; None or 0 means
        none. Both live outside the UNIQUE key, so two rows for one chat differ
        by time or period only — a second row for the same time and period is
        refused as «such a row already exists».
        """
        cur = await self._db.execute(
            "INSERT OR IGNORE INTO schedules "
            "(owner_id, chat_id, username, title, hhmm, period, days, "
            " min_messages) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(owner_id), int(chat_id), username, title, hhmm, period,
             days or None, int(min_messages) if min_messages else None))
        await self._db.commit()
        return int(cur.lastrowid) if cur.rowcount else 0

    async def delete_schedule(self, row_id: int, owner_id: int) -> bool:
        cur = await self._db.execute(
            "DELETE FROM schedules WHERE id = ? AND owner_id = ?",
            (int(row_id), int(owner_id)))
        await self._db.commit()
        return cur.rowcount > 0

    async def get_schedule(self, row_id: int,
                           owner_id: int) -> Optional[aiosqlite.Row]:
        """One schedule row, plus the chat's row id and publish switch.

        The owner_id makes it an ownership check; `chat_row_id` is the `chats`
        row id the edit screen needs for the shared custom-period control.
        """
        cur = await self._db.execute(
            """
            SELECT s.*, c.id AS chat_row_id,
                   COALESCE(c.publish_source, 0) AS publish_source
            FROM schedules s
            LEFT JOIN chats c
              ON c.owner_id = s.owner_id AND c.chat_id = s.chat_id
            WHERE s.id = ? AND s.owner_id = ?
            """,
            (int(row_id), int(owner_id)))
        return await cur.fetchone()

    async def update_schedule(self, row_id: int, owner_id: int,
                              hhmm: Optional[str] = None,
                              period: Optional[str] = None,
                              days: Optional[str] = None,
                              min_messages: Optional[int] = None) -> bool:
        """Changes the time, the limit, the weekdays and/or the condition.

        None means «leave as it is». Empty `days` ('') and `min_messages=0` are
        real changes: they clear the field (every day / no condition). The
        difference matters — the add form passes None to skip a field, while
        «Пропустить» on the condition screen has to write 0.

        False when the row is not the owner's or the change would collide with
        another row (UNIQUE(owner_id, chat_id, hhmm, period)).
        """
        sets, params = [], []
        if hhmm is not None:
            sets.append("hhmm = ?")
            params.append(hhmm)
        if period is not None:
            sets.append("period = ?")
            params.append(period)
        if days is not None:
            sets.append("days = ?")
            params.append(days or None)
        if min_messages is not None:
            sets.append("min_messages = ?")
            params.append(int(min_messages) or None)
        if not sets:
            return False
        params.extend([int(row_id), int(owner_id)])
        try:
            cur = await self._db.execute(
                "UPDATE schedules SET " + ", ".join(sets)
                + " WHERE id = ? AND owner_id = ?", tuple(params))
        except aiosqlite.IntegrityError:
            await self._db.rollback()
            return False
        await self._db.commit()
        return cur.rowcount > 0

    async def list_schedules(self, owner_id: int,
                             reader: str = "") -> list:
        """Schedule rows plus the chat's publish switch and membership state.

        `join_state` is what lets the screen mark a row whose chat the account
        is no longer in (the ❌ of 26.11.2026): a schedule that can never
        produce a summary must say so before it quietly fails at its hour.
        `reader` is the owner's own account; a row written before the pool has
        no pin and means exactly that account.
        """
        cur = await self._db.execute(
            """
            SELECT s.*, COALESCE(c.publish_source, 0) AS publish_source,
                   m.join_state AS join_state
            FROM schedules s
            LEFT JOIN chats c
              ON c.owner_id = s.owner_id AND c.chat_id = s.chat_id
            LEFT JOIN memberships m
              ON m.chat_id = s.chat_id
             AND m.reader = COALESCE(NULLIF(c.reader, ''), ?)
            WHERE s.owner_id = ?
            ORDER BY s.hhmm, s.chat_id
            """,
            (reader, int(owner_id)))
        return await cur.fetchall()

    async def list_schedules_for_chat(self, owner_id: int, chat_id: int,
                                      reader: str = "") -> list:
        """One chat's schedule rows, plus that chat's publish switch.

        The same shape as `list_schedules`, narrowed to a single chat: the
        chat card's «Расписание» screen shows the global list filtered.
        """
        cur = await self._db.execute(
            """
            SELECT s.*, COALESCE(c.publish_source, 0) AS publish_source,
                   m.join_state AS join_state
            FROM schedules s
            LEFT JOIN chats c
              ON c.owner_id = s.owner_id AND c.chat_id = s.chat_id
            LEFT JOIN memberships m
              ON m.chat_id = s.chat_id
             AND m.reader = COALESCE(NULLIF(c.reader, ''), ?)
            WHERE s.owner_id = ? AND s.chat_id = ?
            ORDER BY s.hhmm
            """,
            (reader, int(owner_id), int(chat_id)))
        return await cur.fetchall()

    async def list_enabled_schedules(self) -> list:
        cur = await self._db.execute(
            "SELECT * FROM schedules WHERE enabled = 1 ORDER BY hhmm")
        return await cur.fetchall()

    async def list_threshold_schedules(self, limit: int = 5) -> list:
        """Schedules that live by the message threshold alone, oldest check first.

        «No time set» is a real mode now (`schedules.hhmm = ''`): such a row is
        not fired by a clock but by the count of new messages, and the counting
        pass (`scheduler.count_check`) is what makes the queue. Ordering by
        `last_count_at` is what keeps every row from starving when there are
        more rows than one pass can check: the cap bounds the pass, not the day.
        """
        cur = await self._db.execute(
            "SELECT * FROM schedules WHERE enabled = 1 "
            "AND COALESCE(min_messages, 0) > 0 AND COALESCE(hhmm, '') = '' "
            "ORDER BY COALESCE(last_count_at, '') ASC, id ASC LIMIT ?",
            (int(limit),))
        return list(await cur.fetchall())

    async def mark_schedule_counted(self, row_id: int,
                                    at: Optional[str] = None) -> None:
        """Stamps the counting pass on a row: the queue is ordered by this."""
        await self._db.execute(
            "UPDATE schedules SET last_count_at = ? WHERE id = ?",
            (at or _utcnow_iso(), int(row_id)))
        await self._db.commit()

    async def last_publication_ts(self, owner_id: int,
                                  chat_id: int) -> Optional[str]:
        """When a digest last REALLY went into this chat (any origin).

        The anchor of «N new messages» and of «since the last publication»:
        what the chat saw, not what the bot happened to summarize. Reads the
        publication journal, so a campaign post, a scheduled one and an inline
        share all count; a failed attempt does not.
        """
        cur = await self._db.execute(
            "SELECT MAX(ts) AS ts FROM publications "
            "WHERE owner_id = ? AND chat_id = ? AND ok = 1",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return (row["ts"] if row and row["ts"] else None)

