"""Runtime switches (`settings`) (mixin for `service.db.Database`).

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


class SettingsQueries:
    # ── runtime switches (`settings`) ─────────────────────────────────────

    async def get_setting(self, key: str,
                          default: Optional[str] = None) -> Optional[str]:
        """A switch's value, or `default` when it was never written."""
        cur = await self._db.execute("SELECT value FROM settings WHERE key = ?",
                                     (key,))
        row = await cur.fetchone()
        return row["value"] if row is not None else default

    async def set_setting(self, key: str, value: str) -> None:
        await self._db.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, _utcnow_iso()))
        await self._db.commit()

    async def delete_setting(self, key: str) -> None:
        """Forgets a runtime switch: the file's value applies again.

        A reset is a deletion, not an empty string: «never written» and «written
        empty» would otherwise be two states the reader has to tell apart.
        """
        await self._db.execute("DELETE FROM settings WHERE key = ?", (key,))
        await self._db.commit()
