"""User queries: registration, plans, message budgets (mixin for `service.db.Database`).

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


class UsersQueries:
    # ── users ──────────────────────────────────────────────────────────────
    async def upsert_user(self, tg_user_id: int, username: Optional[str] = None,
                          is_admin: bool = False, now: Optional[str] = None,
                          signup_messages: int = 0,
                          display_name: Optional[str] = None) -> bool:
        """Insert the user, or refresh username / never downgrade is_admin.

        A brand-new user starts on the `quota` plan with `signup_messages`
        messages (the registration budget, 100 by default). The amount is only
        applied on INSERT: an existing row keeps its budget, so re-starting the
        bot never re-grants the signup messages.

        `display_name` is the human name Telegram shows ("Иван Петров"): most
        guests have no @username, and the id alone named them everywhere
        (`service/guest_talk.py::identity_for`). It is refreshed on every call;
        a None (a caller that has no Telegram object at hand) keeps the stored
        one, so a lookup never erases a known name.

        Returns True when the row was created by this call (registration), False
        for an existing user — the caller journals it as a distinct event.
        """
        cursor = await self._db.execute(
            """
            INSERT OR IGNORE INTO users
                (tg_user_id, username, display_name, plan, msg_limit, msg_used,
                 pub_used, is_admin, created_at)
            VALUES (?, ?, ?, 'quota', ?, 0, 0, ?, ?)
            """,
            (int(tg_user_id), username, display_name, int(signup_messages),
             1 if is_admin else 0, now or _utcnow_iso()),
        )
        created = cursor.rowcount > 0
        # A returning user: refresh the name, never downgrade the admin flag.
        await self._db.execute(
            """
            UPDATE users
               SET username = ?,
                   display_name = COALESCE(?, display_name),
                   is_admin = MAX(is_admin, ?)
             WHERE tg_user_id = ?
            """,
            (username, display_name, 1 if is_admin else 0, int(tg_user_id)),
        )
        await self._db.commit()
        return created

    async def get_user(self, tg_user_id: int) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM users WHERE tg_user_id = ?", (int(tg_user_id),))
        return await cur.fetchone()

    async def delete_user(self, tg_user_id: int) -> dict:
        """Removes a user and everything keyed to them, in one transaction.

        «Заблокировать» keeps the record — quotas, chats, history — and only
        closes the door; a test of the first-run flow needs the record gone, so
        a signup starts from zero. The reader accounts' `memberships` are NOT
        touched: a membership belongs to the account, not to the owner, and a
        chat may be served for someone else.

        Returns {'found', '<table>': count, ..., 'files'}: `files` are saved
        report paths no summary row references any more. The caller unlinks
        them — this module knows nothing about the filesystem.
        """
        uid = int(tg_user_id)
        cur = await self._db.execute(
            "SELECT 1 FROM users WHERE tg_user_id = ?", (uid,))
        if await cur.fetchone() is None:
            return {'found': False, 'files': []}
        cur = await self._db.execute(
            "SELECT DISTINCT file_path FROM summaries "
            "WHERE owner_id = ? AND file_path IS NOT NULL", (uid,))
        paths = [row['file_path'] for row in await cur.fetchall()]
        counts = {}
        # Replies hang off publications by id, not by owner: without this the
        # rows would outlive the publication they belong to.
        await self._db.execute(
            "DELETE FROM publication_replies WHERE publication_id IN "
            "(SELECT id FROM publications WHERE owner_id = ?)", (uid,))
        # Fixed table names (no user input), one statement per table.
        for table in ('chats', 'pending_invites', 'filters', 'schedules',
                      'summaries', 'publications', 'publish_state',
                      'guest_joins'):
            cur = await self._db.execute(
                f"DELETE FROM {table} WHERE owner_id = ?", (uid,))
            counts[table] = max(int(cur.rowcount or 0), 0)
        for table in ('prefs', 'usage', 'token_usage', 'share_bonus',
                      'payments', 'ui_nav', 'events'):
            cur = await self._db.execute(
                f"DELETE FROM {table} WHERE tg_user_id = ?", (uid,))
            counts[table] = max(int(cur.rowcount or 0), 0)
        cur = await self._db.execute(
            "DELETE FROM users WHERE tg_user_id = ?", (uid,))
        counts['users'] = max(int(cur.rowcount or 0), 0)
        await self._db.commit()
        files = []
        for path in paths:
            cur = await self._db.execute(
                "SELECT 1 FROM summaries WHERE file_path = ? LIMIT 1", (path,))
            if await cur.fetchone() is None:
                files.append(path)
        return {'found': True, 'files': files, **counts}

    async def set_plan(self, tg_user_id: int, plan: str) -> None:
        await self._db.execute(
            "UPDATE users SET plan = ? WHERE tg_user_id = ?",
            (plan, int(tg_user_id)),
        )
        await self._db.commit()

    async def mark_sample_seen(self, tg_user_id: int) -> None:
        """«Образец саммари» was opened: the full menu is unlocked from now on.

        Idempotent and one-way: a repeat view keeps the flag, and no path clears
        it — a guest who has seen the value should not be sent back to the
        minimal menu by a re-registration.
        """
        await self._db.execute(
            "UPDATE users SET sample_seen = 1 WHERE tg_user_id = ?",
            (int(tg_user_id),),
        )
        await self._db.commit()

    async def grant_messages(self, tg_user_id: int, amount: int) -> None:
        """Adds `amount` messages to the budget (a blocked user stays blocked).

        Granting is additive: a purchase tops up what is left, it does not
        reset `msg_used`. An `active` (unlimited) user stays unlimited.
        """
        await self._db.execute(
            """
            UPDATE users
               SET msg_limit = msg_limit + ?,
                   plan = CASE WHEN plan IN ('blocked', 'active') THEN plan
                               ELSE 'quota' END
             WHERE tg_user_id = ?
            """,
            (int(amount), int(tg_user_id)),
        )
        await self._db.commit()

    async def add_messages_used(self, tg_user_id: int, amount: int) -> None:
        """Charges `amount` analysed messages to the user's budget."""
        await self._db.execute(
            "UPDATE users SET msg_used = msg_used + ? WHERE tg_user_id = ?",
            (int(amount), int(tg_user_id)),
        )
        await self._db.commit()

    async def revoke_messages(self, tg_user_id: int, amount: int) -> None:
        """Takes back granted messages on a refund (never below what was used).

        The client is floored at `msg_used`: already-analysed messages cannot be
        un-spent, so a refund only removes the unused remainder of the grant.
        Telegram discourages selling value that cannot be reclaimed (Bot
        Platform Developer Terms §6.2.1) — a spend-then-refund is the owner's
        risk, mitigated by refunding manually.
        """
        await self._db.execute(
            "UPDATE users SET msg_limit = MAX(msg_used, msg_limit - ?) "
            "WHERE tg_user_id = ?",
            (int(amount), int(tg_user_id)),
        )
        await self._db.commit()

    async def refund_messages(self, tg_user_id: int, amount: int) -> int:
        """Returns spent messages to the budget; returns what was really returned.

        The share reward is a REFUND, not a grant: the run charged
        `msg_used += messages`, and half of it comes back by lowering that
        counter. It never goes below zero, so the returned amount is what the
        profile actually had spent (a caller must not claim more).
        """
        cur = await self._db.execute(
            "SELECT msg_used FROM users WHERE tg_user_id = ?", (int(tg_user_id),))
        row = await cur.fetchone()
        if row is None:
            return 0
        refunded = min(max(0, int(amount)), int(row["msg_used"] or 0))
        if refunded <= 0:
            return 0
        await self._db.execute(
            "UPDATE users SET msg_used = msg_used - ? WHERE tg_user_id = ?",
            (refunded, int(tg_user_id)))
        await self._db.commit()
        return refunded

