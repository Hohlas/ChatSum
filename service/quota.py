"""Per-user access (message quota) and the MSK day clock for statistics.

`access_verdict` decides whether a user's plan allows a summary at all (a budget
of analysed messages, not days). There is no per-day summary limit: a user who
granted messages may spend them whenever he wants. The MSK day boundary reuses
main.MSK (UTC+3) — the same clock the scheduled mode uses — and is kept only for
per-day statistics. `main` is imported lazily inside `day_key` so this module
can be imported before/independently of the heavy core when needed.
"""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple, Optional


class AccessResult(NamedTuple):
    """Plan -> access for one summary (message quota, not days)."""
    allowed: bool
    reason: str                    # '' | 'blocked' | 'no_quota'
    messages_left: Optional[int]   # remaining messages (None = unlimited/admin)


def access_verdict(row, is_admin: bool) -> AccessResult:
    """Decides whether the user may run a summary now.

    `row` is the users row (tg_user_id/plan/msg_limit/msg_used), or None.
    Admins and the `active` plan are unlimited; `blocked` is refused; the
    `quota` plan is allowed while granted messages remain. Messages are the only
    currency: sending a summary into its own chat is refunded, not charged.
    """
    if is_admin:
        return AccessResult(True, "", None)
    if row is None:
        return AccessResult(False, "no_quota", 0)
    plan = row["plan"]
    if plan == "blocked":
        return AccessResult(False, "blocked", 0)
    if plan == "active":
        return AccessResult(True, "", None)
    limit = int(row["msg_limit"] or 0)
    used = int(row["msg_used"] or 0)
    left = max(0, limit - used)
    return AccessResult(left > 0, "" if left > 0 else "no_quota", left)


def day_key(now: Optional[datetime] = None) -> str:
    """MSK calendar day as YYYY-MM-DD (statistics bucket)."""
    from main import MSK
    moment = datetime.now(MSK) if now is None else now
    return moment.strftime("%Y-%m-%d")


def message_cap(quota_left: Optional[int],
                ceiling: Optional[int]) -> Optional[int]:
    """The cost ceiling of ONE run: the tighter of the quota and the caller's cap.

    Two different questions, and both have to be answered. The owner's quota
    («how much may this user spend in total») is what `quota.access_verdict`
    reports; a campaign's `max_messages` («how big may one post be») comes from
    the plan. For an admin the first is unlimited (`None`), so a campaign post
    was bounded only by its time window: the run of 17.11 fed 2629 messages to
    the model (795k tokens) and spent the provider's whole day — the plan's
    ceiling of 200 was stored in the DB and never read.

    The tighter of the two wins; `None` on both means "no cap" (the UI and
    scheduler callers pass no ceiling and must keep behaving as before).
    """
    values = [int(value) for value in (quota_left, ceiling)
              if value is not None]
    return min(values) if values else None


def first_run_cap(cfg, is_admin: bool,
                  first_summary: bool) -> Optional[int]:
    """The ceiling of a guest's FIRST summary (`BOT_FIRST_SUMMARY_MESSAGES`).

    The send screen offers time periods («12 часов» / «1 день») whose size the
    newcomer cannot judge: on a busy chat one such press used to spend the whole
    signup budget and end in «лимит исчерпан» instead of a second try
    (29.11.2026: 439 messages from «12 часов» against a 300 budget). The first
    digest is a demonstration, so it is cut to this many messages and the
    signup budget covers two of them. Admins have no budget to protect.

    0 switches the cap off. The cap is by design, not a shortage, so the
    truncation alert stays quiet for it (`should_alert_truncation` callers).
    """
    if is_admin or not first_summary:
        return None
    cap = int(getattr(cfg, "first_summary_messages", 0) or 0)
    return cap if cap > 0 else None


def charged_messages(usage) -> int:
    """How many messages this run is billed for: those that reached the report.

    The core reports `messages` — how many messages went to the model — and
    `covered_messages` — how many of them made it into the finished summary. A
    part of a run can be lost (provider refusal, its own deadline, a stop flag),
    and charging for the lost part is unfair: live case 2026-11-16, 908 messages
    in the request, a report over 465, 908 charged. Missing
    `covered_messages` (a single-chunk run, the no-AI path) means the whole
    request either succeeded or failed as a whole — billed by `messages`, as
    before. Pure logic: never raises.
    """
    sent = int(usage.get("messages") or 0)
    covered = usage.get("covered_messages")
    if covered is None:
        return sent
    return max(0, min(sent, int(covered)))
