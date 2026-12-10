"""Share bonuses (advertising refunds) (mixin for `service.db.Database`).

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


class ShareQueries:
    # ── share bonuses (advertising: a digest posted from the user's account) ─
    async def add_share_bonus(self, tg_user_id: int, summary_id: int,
                              source: str, amount: int,
                              chat_id: Optional[int] = None,
                              detail: Optional[str] = None,
                              now: Optional[str] = None,
                              msg_id: Optional[int] = None,
                              refunded: Optional[int] = None,
                              state: str = "pending",
                              recheck_at: Optional[str] = None) -> bool:
        """Credits one share; False when this summary was already credited.

        The UNIQUE (user, summary) index is the guard: a user may post the same
        digest into ten chats, but the reward is for the first share.

        `msg_id` + `chat_id` are the message that proved the share, `refunded`
        is what the budget really gave back (<= `amount`). `state='pending'`
        with `recheck_at` means the refund is voided if that message is gone
        at that moment (see `service/ui.py::recheck_shares`); `state='kept'`
        pays without a re-check (the feature is off).
        """
        cur = await self._db.execute(
            "INSERT OR IGNORE INTO share_bonus "
            "(ts, tg_user_id, summary_id, chat_id, source, amount, detail, "
            " msg_id, refunded, state, recheck_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now or _utcnow_iso(), int(tg_user_id), int(summary_id),
             int(chat_id) if chat_id is not None else None, source,
             int(amount), detail,
             int(msg_id) if msg_id else None,
             int(refunded) if refunded is not None else None,
             state, recheck_at))
        await self._db.commit()
        return bool(cur.rowcount)

    async def share_bonus_paid(self, tg_user_id: int, summary_id: int) -> bool:
        """True when this summary was already refunded (one refund per summary)."""
        cur = await self._db.execute(
            "SELECT 1 FROM share_bonus WHERE tg_user_id = ? AND summary_id = ? "
            "LIMIT 1", (int(tg_user_id), int(summary_id)))
        return await cur.fetchone() is not None

    async def count_share_bonus(self, tg_user_id: int, day: str) -> int:
        """Refunds of one user on one day (the daily cap)."""
        cur = await self._db.execute(
            "SELECT COUNT(*) AS n FROM share_bonus "
            "WHERE tg_user_id = ? AND substr(ts, 1, 10) = ?",
            (int(tg_user_id), day))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def get_share_bonus(self, tg_user_id: int,
                              summary_id: int) -> Optional[aiosqlite.Row]:
        """One credit as stored (the proof message, the re-check, the state)."""
        cur = await self._db.execute(
            "SELECT * FROM share_bonus WHERE tg_user_id = ? AND summary_id = ?",
            (int(tg_user_id), int(summary_id)))
        return await cur.fetchone()

    async def get_share_bonus_id(self, tg_user_id: int,
                                 summary_id: int) -> int:
        """The row id of one credit (0 when there is none)."""
        cur = await self._db.execute(
            "SELECT id FROM share_bonus WHERE tg_user_id = ? AND summary_id = ?",
            (int(tg_user_id), int(summary_id)))
        row = await cur.fetchone()
        return int(row["id"]) if row else 0

    async def set_share_refunded(self, tg_user_id: int, summary_id: int,
                                 refunded: int) -> None:
        """Records what the budget really returned for one credit.

        `refund_messages` never returns more than the user had spent, so the
        nominal half of the charge and the real refund can differ; the delayed
        revocation must take back the real number.
        """
        await self._db.execute(
            "UPDATE share_bonus SET refunded = ? "
            "WHERE tg_user_id = ? AND summary_id = ?",
            (int(refunded), int(tg_user_id), int(summary_id)))
        await self._db.commit()

    async def due_share_rechecks(self, now: str, limit: int = 50) -> list:
        """Refunds whose delayed check is due, oldest first.

        One row per refund that is still 'pending' and whose `recheck_at` has
        come. The batch cap keeps one pass bounded: refunds are at most a few
        a day per user, so a pass normally has nothing to do.
        """
        cur = await self._db.execute(
            "SELECT * FROM share_bonus WHERE state = 'pending' "
            "AND recheck_at IS NOT NULL AND recheck_at <= ? "
            "ORDER BY recheck_at LIMIT ?", (now, int(limit)))
        return list(await cur.fetchall())

    async def settle_share_bonus(self, row_id: int, state: str,
                                 checked_at: Optional[str] = None,
                                 msg_id: Optional[int] = None,
                                 recheck_at: Optional[str] = None,
                                 detail: Optional[str] = None) -> None:
        """Closes the delayed check of one refund: 'kept' or 'revoked'.

        `msg_id` replaces the stored proof when the re-check found another copy
        (the old one was deleted and the digest posted again), `recheck_at`
        moves the next attempt when the chat could not be read.
        """
        sets, params = ["state = ?"], [state]
        if checked_at is not None:
            sets.append("checked_at = ?")
            params.append(checked_at)
        if msg_id is not None:
            sets.append("msg_id = ?")
            params.append(int(msg_id))
        if recheck_at is not None:
            sets.append("recheck_at = ?")
            params.append(recheck_at)
        if detail is not None:
            sets.append("detail = ?")
            params.append(detail)
        params.append(int(row_id))
        await self._db.execute(
            "UPDATE share_bonus SET " + ", ".join(sets) + " WHERE id = ?",
            tuple(params))
        await self._db.commit()

    async def revoke_refund(self, tg_user_id: int, amount: int) -> int:
        """Takes a REFUND back: the spending counter grows again.

        The mirror of `refund_messages` (and not to be confused with
        `revoke_messages`, which lowers the GRANTED budget on a Stars refund).
        No clamp on the upper side on purpose: the user may have already spent
        what was returned, and then he is in debt — `quota.access_verdict` sees
        `msg_used > msg_limit` as «nothing left» and refuses new runs until the
        budget is topped up. Hiding that would let the same money be spent
        twice.
        """
        value = int(amount)
        if value <= 0:
            return 0
        cur = await self._db.execute(
            "UPDATE users SET msg_used = msg_used + ? WHERE tg_user_id = ?",
            (value, int(tg_user_id)))
        await self._db.commit()
        return value if cur.rowcount else 0

    async def share_bonus_of(self, tg_user_id: int) -> dict:
        """Refunds of one user: how many shares and how much came back.

        Only 'kept' rows count: a refused share paid nothing, and a claim still
        waiting for its hold period has not paid yet (the refund now arrives a
        day after the press, `service/ui.py::recheck_shares`).
        """
        cur = await self._db.execute(
            "SELECT COUNT(*) AS shares, "
            "COALESCE(SUM(COALESCE(refunded, amount)), 0) AS messages "
            "FROM share_bonus WHERE tg_user_id = ? AND state = 'kept'",
            (int(tg_user_id),))
        row = await cur.fetchone()
        return {"shares": int(row["shares"] or 0),
                "messages": int(row["messages"] or 0)}

    async def share_bonus_total(self, day: Optional[str] = None) -> dict:
        """Refunds PAID out: all time, or one day.

        Claims still waiting for their hold period and refused ones are left
        out: neither has returned a message yet.
        """
        clause, params = " WHERE state = 'kept'", []
        if day is not None:
            clause += " AND substr(ts, 1, 10) = ?"
            params.append(day)
        cur = await self._db.execute(
            "SELECT COUNT(*) AS shares, "
            "COALESCE(SUM(COALESCE(refunded, amount)), 0) AS messages, "
            "COUNT(DISTINCT tg_user_id) AS users FROM share_bonus" + clause,
            tuple(params))
        row = await cur.fetchone()
        return {key: int(row[key] or 0)
                for key in ("shares", "messages", "users")}

