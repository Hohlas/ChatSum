"""Journal every unhandled update error (aiogram dispatcher error handler).

Why: without a handler, an exception raised inside a UI handler only reaches the
log file; the user's action disappears from the audit trail. This handler writes
one `error` event with the exception type and message, and keeps the full
traceback in the file log — the journal is for "who did what and what broke",
the file is for the stack.

It must never raise: a broken error handler would replace the original error
with another one and leave the user without an answer.
"""

from __future__ import annotations

import logging

from aiogram import Dispatcher
from aiogram.types import ErrorEvent

from service.db import EVENT_DETAIL_MAX
from service.log import ev

_LOGGER = logging.getLogger("chatsum.handler")

# Update fields that carry the acting user (checked in order).
_USER_FIELDS = ("message", "edited_message", "callback_query",
                "pre_checkout_query", "inline_query", "chosen_inline_result")


def update_user_id(update) -> int:
    """Telegram user id of the update's author, or None (never raises)."""
    for field in _USER_FIELDS:
        obj = getattr(update, field, None)
        if obj is None:
            continue
        user = getattr(obj, "from_user", None)
        if user is not None:
            return getattr(user, "id", None)
    return None


def error_detail(exc: BaseException) -> str:
    """One-line journal text of an exception (bounded, no traceback)."""
    return f"{type(exc).__name__}: {exc}".strip()[:EVENT_DETAIL_MAX]


def install_error_handler(dp: Dispatcher, db) -> None:
    """Registers the journaling error handler on the dispatcher."""

    @dp.errors()
    async def _journal_error(event: ErrorEvent):
        exc = event.exception
        user_id = update_user_id(event.update)
        _LOGGER.error("unhandled update error user_id=%s", user_id,
                      exc_info=exc)
        try:
            await db.log_event(user_id, "error", error_detail(exc))
        except Exception as journal_exc:  # journaling must not mask the error
            ev(f"journal write failed kind=error: {journal_exc}")
        return True  # handled: the logger above already recorded the traceback