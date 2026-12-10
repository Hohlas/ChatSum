"""A chat's anti-spam bot reporting a MUTE of our account.

Why: a chat's own anti-spam bot answers our digest with a line like

    @campaignreader [2000000001] отправляет спам-сообщение.
    Действие: Ограничен(а) 🔇 до 05.12.2026, 19:58.

That is a restriction: the account cannot write there until the named moment.
Before this module the campaign learned it the hard way — by knocking again and
being refused (2.12.2026, «Тотал Футбол»), which costs a whole summary and is
another signal for Telegram's own anti-spam. The replies watcher
(`outreach.replies_tick`) already reads the comments under every digest, so the
notice is turned into a verdict at once: publication into that chat stops and
the reason stays on the target row as `muted_until:<ISO>`, where the manual list
and both CSV reports read it.

Deliberately narrow. A false «muted» stops a working chat, so a verdict needs
BOTH a restriction word and a date — chatter that merely mentions «ограничение»
is not a notice, and a notice without a date is left to the permission check
that runs before every post.

The date is read as the OWNER's clock (MSK): a bot wrote the notice for a human,
and every label the campaign prints is MSK. A wrong reading costs one attempt:
the permission check is the real authority and still refuses while the mute
holds. A day without a time is read to its END (23:59), because «до 05.12»
means the account is silenced through that day.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

# Numbers as a human writes a date: `05.12.2026`, `5.12.2026`.
_PREFIX_DO = re.compile(r"до\s+(\d{1,2})\.(\d{1,2})\.(\d{4})"
                        r"(?:\D{0,4}(\d{1,2}):(\d{2}))?", re.IGNORECASE)
_PREFIX_UNTIL = re.compile(r"until\s+(\d{1,2})\.(\d{1,2})\.(\d{4})"
                           r"(?:\D{0,4}(\d{1,2}):(\d{2}))?", re.IGNORECASE)

# The words an anti-spam bot uses for «we silenced this account». Kept short on
# purpose: `muted`, `restricted`, `banned` and their Russian counterparts.
MARKERS = ("ограничен", "заглушен", "мут", "restricted", "muted", "banned",
           "ограничение на отправку")

# The status written on the target row (`outreach_targets.last_join_error`).
# A unique prefix: `muted` alone is a substring of `verify_timeout:muted`, and a
# report that counted THOSE as «заглушили» would lie.
PREFIX = "muted_until:"

# The owner's clock: the campaign's own labels are MSK (see `service/quota.py`).
MSK = timezone(timedelta(hours=3))


def reason_for(text: Optional[str]) -> str:
    """The verdict a message deserves, '' when it is not a restriction notice.

    `muted_until:<ISO>` with the moment the restriction ends, or
    `muted_until:unknown` when the notice names a restriction but no readable
    date (still a reason to stop posting there).
    """
    body = " ".join(str(text or "").split())
    low = body.lower()
    if not any(marker in low for marker in MARKERS):
        return ""
    match = _PREFIX_DO.search(body) or _PREFIX_UNTIL.search(body)
    if not match:
        # A restriction word without a date is chatter («в чате ограничение на
        # ссылки»), not a notice about our account.
        return ""
    day, month, year, hour, minute = match.groups()
    if not hour:
        hour, minute = "23", "59"
    try:
        moment = datetime(int(year), int(month), int(day),
                          int(hour), int(minute), tzinfo=MSK)
    except ValueError:
        return PREFIX + "unknown"
    return PREFIX + moment.isoformat()


def human(reason: Optional[str]) -> str:
    """`«до 05.12 19:58 МСК»`, `«срок неизвестен»`, or '' for another reason."""
    raw = str(reason or "")
    if not raw.startswith(PREFIX):
        return ""
    value = raw[len(PREFIX):]
    if value == "unknown":
        return "срок неизвестен"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return "срок неизвестен"
    return "до " + moment.strftime("%d.%m %H:%M") + " МСК"
