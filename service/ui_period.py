"""Custom-period and message-threshold helpers (from `service.ui`, step 5).

Parsing of the hand-typed «Задать» value and of the «few new messages»
condition. `build_custom_period` still verifies the produced code against the
analysis core (`main.parse_chat_command_args`), which owns the syntax.
Re-exported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import re
from typing import Optional

import main


# Typed value of «Задать»: digits, or digits-dash-digits, with an optional
# word/letter suffix that must match the pressed unit.
_CUSTOM_VALUE_RE = re.compile(r"^\s*(\d+)\s*(?:[-–—]\s*(\d+))?\s*([^\d\s]*)\s*$")
_UNIT_SUFFIXES = {
    "h": ("", "h", "ч", "час", "часа", "часов"),
    "d": ("", "d", "д", "день", "дня", "дней"),
    "count": ("",),
}
_ANY_UNIT_SUFFIXES = frozenset(
    suffix for suffixes in _UNIT_SUFFIXES.values() for suffix in suffixes)


# The «few new messages» condition: how many messages must have accumulated
# since the chat's last digest. The upper bound is not decoration — deciding
# «fewer than N?» costs one history read of up to N messages on EVERY fire, so
# a hand-typed 100000 would buy a heavy request once a day for nothing.
MIN_MESSAGES_MAX = 10000


def parse_min_messages(raw) -> Optional[int]:
    """'10' -> 10; junk, zero and negatives -> None. Pure.

    The condition answers «did the chat say at least this much since the last
    digest», so 0 is not «no condition» here: that is «Пропустить», which
    writes no value at all.
    """
    text = str(raw or "").strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if 1 <= value <= MIN_MESSAGES_MAX else None


def custom_value_shape(text: str) -> bool:
    """True when the text can serve as a custom period value ('30', '3-5').

    Unit-agnostic check for the message step: the unit is not known yet (the
    value may also arrive before the button is pressed), so any accepted
    suffix is allowed here and matched strictly by `build_custom_period`.
    """
    match = _CUSTOM_VALUE_RE.match(text or "")
    if match is None:
        return False
    if (match.group(3) or "").lower() not in _ANY_UNIT_SUFFIXES:
        return False
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else None
    return start > 0 and (end is None or end > start)


def build_custom_period(text: str, unit: str) -> str:
    """Typed value + pressed unit -> core period code, or None if unusable.

    '3' + h -> '3h'; '3-5' + h -> '3-5h'; '2' + d -> '2d'; '50' + count ->
    '50'; '600-800' + count -> '600-800'. The result is verified against the
    core parser (main.parse_chat_command_args), which owns the syntax, so the
    UI cannot invent a code the analysis core would silently ignore.
    """
    if unit not in _UNIT_SUFFIXES:
        return None
    match = _CUSTOM_VALUE_RE.match(text or "")
    if match is None:
        return None
    if (match.group(3) or "").lower() not in _UNIT_SUFFIXES[unit]:
        return None
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else None
    if start <= 0 or (end is not None and end <= start):
        return None
    if unit == "count":
        code = str(start) if end is None else f"{start}-{end}"
    else:
        code = f"{start}{unit}" if end is None else f"{start}-{end}{unit}"
    parsed = main.parse_chat_command_args("sum " + code)
    if not parsed:
        return None
    if end is None:
        expected = {"h": parsed.get("hours") == start,
                    "d": parsed.get("days") == start,
                    "count": parsed.get("limit") == start}[unit]
    elif unit == "count":
        expected = parsed.get("range_start") == start and parsed.get("range_end") == end
    else:
        expected = (parsed.get("time_range_start") is not None
                    and parsed.get("time_range_end") is not None)
    return code if expected else None
