"""Invite codes (mixin for `service.db.Database`).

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


class InvitesQueries:
    # ── invites ────────────────────────────────────────────────────────────
    async def create_invite(self, code: str, created_by: int, max_uses: int = 1,
                            expires_at: Optional[str] = None,
                            now: Optional[str] = None) -> None:
        await self._db.execute(
            """
            INSERT INTO invites (code, created_by, max_uses, uses, expires_at, created_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(code) DO NOTHING
            """,
            (code, int(created_by), int(max_uses), expires_at, now or _utcnow_iso()),
        )
        await self._db.commit()

    async def get_invite(self, code: str) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM invites WHERE code = ?", (code,))
        return await cur.fetchone()

    async def list_invites(self, created_by: Optional[int] = None) -> list:
        if created_by is None:
            cur = await self._db.execute(
                "SELECT * FROM invites ORDER BY created_at DESC")
        else:
            cur = await self._db.execute(
                "SELECT * FROM invites WHERE created_by = ? ORDER BY created_at DESC",
                (int(created_by),))
        return await cur.fetchall()

    async def redeem_invite(self, code: str,
                            now: Optional[str] = None) -> bool:
        """Atomically consume one use. False if unknown, exhausted or expired."""
        now = now or _utcnow_iso()
        cur = await self._db.execute(
            "SELECT max_uses, uses, expires_at FROM invites WHERE code = ?", (code,))
        row = await cur.fetchone()
        if row is None:
            return False
        if row["uses"] >= row["max_uses"]:
            return False
        if row["expires_at"] and row["expires_at"] <= now:
            return False
        await self._db.execute(
            "UPDATE invites SET uses = uses + 1 WHERE code = ? AND uses < max_uses",
            (code,))
        await self._db.commit()
        return True

