"""Telegram Stars payments and the ledger (mixin for `service.db.Database`).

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


class PaymentsQueries:
    # ── payments (Telegram Stars top-ups) ─────────────────────────────────
    async def apply_payment(self, tg_user_id: int, messages: int, stars: int,
                            telegram_payment_charge_id: str,
                            provider_payment_charge_id: Optional[str] = None,
                            payload: Optional[str] = None,
                            now: Optional[str] = None,
                            grant: bool = True) -> bool:
        """Records one successful Stars payment and credits it atomically.

        The charge id is UNIQUE, so a redelivered `successful_payment` (or a
        replay after a restart) returns False and credits nothing. The insert
        and the budget update share one transaction: a crash between them would
        otherwise leave a paid user with nothing while the local row already
        blocks the duplicate as a replay (see `service/stars.py` for the ledger
        pass that repairs what still slips through).

        `grant=False` records the charge without touching the budget — used for
        a blocked plan, where the purchase must stay visible and refundable but
        the service must not be sold.
        """
        try:
            cur = await self._db.execute(
                """
                INSERT OR IGNORE INTO payments
                    (tg_user_id, messages, stars, payload,
                     telegram_payment_charge_id, provider_payment_charge_id,
                     status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'paid', ?)
                """,
                (int(tg_user_id), int(messages), int(stars), payload,
                 telegram_payment_charge_id, provider_payment_charge_id,
                 now or _utcnow_iso()))
            fresh = cur.rowcount > 0
            if fresh and grant:
                await self._db.execute(
                    """
                    UPDATE users
                       SET msg_limit = msg_limit + ?,
                           plan = CASE WHEN plan IN ('blocked', 'active')
                                       THEN plan ELSE 'quota' END
                     WHERE tg_user_id = ?
                    """,
                    (int(messages), int(tg_user_id)))
            await self._db.commit()
            return fresh
        except BaseException:
            await self._db.rollback()
            raise

    async def get_payment_by_charge(self, charge_id: str
                                    ) -> Optional[aiosqlite.Row]:
        """The local row of a Telegram charge id (ledger reconciliation)."""
        cur = await self._db.execute(
            "SELECT * FROM payments WHERE telegram_payment_charge_id = ?",
            (str(charge_id),))
        return await cur.fetchone()

    async def get_payment(self, payment_id: int) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM payments WHERE id = ?", (int(payment_id),))
        return await cur.fetchone()

    async def list_payments(self, tg_user_id: int, limit: int = 20,
                            offset: int = 0) -> list:
        """The user's purchases, newest first (UI history / refund menu)."""
        cur = await self._db.execute(
            "SELECT * FROM payments WHERE tg_user_id = ? "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (int(tg_user_id), int(limit), int(offset)))
        return await cur.fetchall()

    async def count_payments(self, tg_user_id: Optional[int] = None) -> int:
        if tg_user_id is None:
            cur = await self._db.execute("SELECT COUNT(*) AS n FROM payments")
        else:
            cur = await self._db.execute(
                "SELECT COUNT(*) AS n FROM payments WHERE tg_user_id = ?",
                (int(tg_user_id),))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def mark_payment_refunded(self, payment_id: int,
                                    now: Optional[str] = None) -> bool:
        """Marks a paid purchase refunded; False if it is unknown or already so."""
        cur = await self._db.execute(
            "UPDATE payments SET status = 'refunded', refunded_at = ? "
            "WHERE id = ? AND status = 'paid'",
            (now or _utcnow_iso(), int(payment_id)))
        await self._db.commit()
        return cur.rowcount > 0

    async def sum_stars(self, tg_user_id: Optional[int] = None) -> dict:
        """(paid_stars, refunded_stars) — for the admin panel / CSV."""
        where, params = (" WHERE tg_user_id = ?", (int(tg_user_id),)) \
            if tg_user_id is not None else ("", ())
        cur = await self._db.execute(
            "SELECT COALESCE(SUM(CASE WHEN status = 'paid' THEN stars END),0) AS paid, "
            "COALESCE(SUM(CASE WHEN status = 'refunded' THEN stars END),0) AS refunded "
            "FROM payments" + where, params)
        row = await cur.fetchone()
        return dict(row) if row else {"paid": 0, "refunded": 0}

