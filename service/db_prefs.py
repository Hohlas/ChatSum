"""Per-user UI preferences (mixin for `service.db.Database`).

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


class PrefsQueries:
    # ── per-user UI preferences ───────────────────────────────────────────
    async def get_last_period(self, tg_user_id: int) -> Optional[str]:
        """The period this user chose last, None before the first choice.

        Only what the user chose is stored here: the starting value the UI
        offers instead (`ui.DEFAULT_PERIOD`) is not written to the base, so a
        row always means a real preference.
        """
        cur = await self._db.execute(
            "SELECT last_period FROM prefs WHERE tg_user_id = ?", (int(tg_user_id),))
        row = await cur.fetchone()
        return row["last_period"] if row else None

    async def set_last_period(self, tg_user_id: int,
                              period: Optional[str]) -> None:
        await self._db.execute(
            "INSERT INTO prefs (tg_user_id, last_period, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(tg_user_id) DO UPDATE SET "
            "last_period = excluded.last_period, updated_at = excluded.updated_at",
            (int(tg_user_id), period, _utcnow_iso()))
        await self._db.commit()

    async def get_delivery(self, tg_user_id: int) -> str:
        """The owner's delivery format; DEFAULT_DELIVERY for unknown values."""
        cur = await self._db.execute(
            "SELECT delivery FROM prefs WHERE tg_user_id = ?", (int(tg_user_id),))
        row = await cur.fetchone()
        value = row["delivery"] if row else None
        return value if value in DELIVERY_FORMATS else DEFAULT_DELIVERY

    async def get_language(self, tg_user_id: int) -> Optional[str]:
        """The owner's hand-picked UI language, or None when never chosen.

        None means the middleware falls back to the Telegram `language_code`,
        then to `i18n.DEFAULT_LANG` (English) — see `i18n.resolve_lang`.
        """
        cur = await self._db.execute(
            "SELECT language FROM prefs WHERE tg_user_id = ?", (int(tg_user_id),))
        row = await cur.fetchone()
        return row["language"] if row else None

    async def set_language(self, tg_user_id: int, language: str) -> None:
        await self._db.execute(
            "INSERT INTO prefs (tg_user_id, language, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(tg_user_id) DO UPDATE SET "
            "language = excluded.language, updated_at = excluded.updated_at",
            (int(tg_user_id), language, _utcnow_iso()))
        await self._db.commit()

    async def set_delivery(self, tg_user_id: int, delivery: str) -> None:
        if delivery not in DELIVERY_FORMATS:
            raise ValueError(f"unknown delivery format: {delivery}")
        await self._db.execute(
            "INSERT INTO prefs (tg_user_id, delivery, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(tg_user_id) DO UPDATE SET "
            "delivery = excluded.delivery, updated_at = excluded.updated_at",
            (int(tg_user_id), delivery, _utcnow_iso()))
        await self._db.commit()

    async def pinned_feeds(self) -> list:
        """Legacy rows of the removed pinned feed: user id and message id.

        The feed was a pinned card in the DM; it covered the working area in
        the owner's client and was replaced by the «Последние саммари» screen.
        The startup cleanup deletes these messages once and clears the ids.
        """
        cur = await self._db.execute(
            "SELECT tg_user_id, pinned_msg_id FROM prefs "
            "WHERE pinned_msg_id IS NOT NULL")
        return await cur.fetchall()

    async def clear_pinned_feed(self, tg_user_id: int) -> None:
        await self._db.execute(
            "UPDATE prefs SET pinned_msg_id = NULL, updated_at = ? "
            "WHERE tg_user_id = ?", (_utcnow_iso(), int(tg_user_id)))
        await self._db.commit()

    async def get_chat_publish_source(self, owner_id: int, chat_id: int) -> bool:
        """Per-chat «Публиковать в исходном чате» (chats.publish_source).

        Off by default: publishing into the chat is a visible action, so it is
        only ever done for the chats the owner explicitly marked.
        """
        cur = await self._db.execute(
            "SELECT publish_source FROM chats WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        return bool(row["publish_source"]) if row else False

    async def set_chat_publish_source(self, owner_id: int, chat_id: int,
                                      enabled: bool) -> bool:
        """Flips the per-chat switch; False when the user has no such chat."""
        cur = await self._db.execute(
            "UPDATE chats SET publish_source = ? WHERE owner_id = ? AND chat_id = ?",
            (1 if enabled else 0, int(owner_id), int(chat_id)))
        await self._db.commit()
        return cur.rowcount > 0

