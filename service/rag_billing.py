"""Billing helpers for archive questions (pure decisions + one DB charge).

Archive questions spend the same message balance as summaries. The amount is
the number of unique evidence messages that reached the answer-model request
(after retrieval, dedupe and context capping), not the smaller cited list.
Only a delivered, cited answer is charged.
"""

from __future__ import annotations

from dataclasses import dataclass

from service import quota
from service.log import ev


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reason: str                    # '' | 'no_quota' | 'blocked'
    required: int
    remaining: int | None          # None = unlimited/admin


def billable_messages(sources) -> int:
    """Count unique evidence messages in the model request."""
    seen = set()
    for source in sources or ():
        chat_id = getattr(source, "chat_id", None)
        message_id = getattr(source, "message_id", None)
        if chat_id is None or message_id is None:
            row = getattr(source, "row", None)
            if row is not None:
                try:
                    chat_id = row["chat_id"]
                except Exception:
                    chat_id = getattr(row, "chat_id", None)
                try:
                    message_id = row["message_id"]
                except Exception:
                    message_id = getattr(row, "message_id", None)
        key = (int(chat_id) if chat_id is not None else 0,
               int(message_id) if message_id is not None else 0)
        if key == (0, 0):
            continue
        seen.add(key)
    return len(seen)


async def check_quota(db, cfg, owner_id: int, required: int) -> QuotaDecision:
    """Pre-answer quota check preserving access_verdict's reason."""
    required = max(0, int(required or 0))
    row = await db.get_user(int(owner_id))
    is_admin = bool(cfg.is_admin(int(owner_id)))
    access = quota.access_verdict(row, is_admin)
    remaining = access.messages_left
    if not access.allowed:
        return QuotaDecision(False, access.reason or "no_quota",
                             required, remaining)
    if remaining is None:
        return QuotaDecision(True, "", required, None)
    if int(remaining) < required:
        return QuotaDecision(False, "no_quota", required, int(remaining))
    return QuotaDecision(True, "", required, int(remaining))


async def charge_answered(db, owner_id: int, outcome) -> bool:
    """Charge one answered outcome; returns True only when the write succeeded."""
    if getattr(outcome, "status", "") != "answered":
        return False
    charged = billable_messages(getattr(outcome, "sources", None))
    if charged <= 0:
        return True
    try:
        await db.add_messages_used(int(owner_id), charged)
        return True
    except Exception as exc:                  # noqa: BLE001
        ev(f"rag billing failed owner={int(owner_id)} "
           f"error={type(exc).__name__}")
        return False
