"""Request/period helpers (from `service.runner`).

How a `parsed` request is shaped and named: the cache key of a read, whether a
request is a message COUNT, and the short code of a period («2d», «12h»).
Re-imported by `service.runner`, so callers are unchanged.
"""

from __future__ import annotations

from datetime import timedelta

import main


def _request_shape(parsed: dict):
    """('count', M) | ('period', seconds) | None — what a request needs.

    None when a subset rule cannot bound it (a count range, a time range): those
    always read the chat fresh.
    """
    if not parsed:
        return None
    if parsed.get("limit") is not None:
        return ("count", int(parsed["limit"]))
    if parsed.get("range_start") or parsed.get("time_range_start"):
        return None
    hours = int(parsed.get("hours") or 0)
    days = int(parsed.get("days") or 0)
    if not hours and not days:
        return None
    return ("period", days * 86400 + hours * 3600)


def count_request(parsed: dict) -> bool:
    """True when a UI request's size is known BEFORE the read.

    A typed count («100») and a count range («300-400») both reach the send
    screen, which asks «урезано, продолжить?» there; `parsed.get('limit')` alone
    misses the range (it lands in `range_start`/`range_end`), so the hold would
    ask the very question the screen already asked. Time periods are not a
    count request: their size is unknown until the read.
    """
    if not parsed:
        return False
    if parsed.get("limit") is not None:
        return True
    return bool(parsed.get("range_start") and parsed.get("range_end"))


def period_code(parsed: dict) -> str:
    """Canonical core period code for logs and the summary history.

    '12h' | '3-5h' | '2d' | '50' | '600-800' — a string that round-trips
    through main.parse_chat_command_args('sum ' + code).
    """
    if not parsed:
        return "?"
    if parsed.get("time_range_start") and parsed.get("time_range_end"):
        return (f"{_delta_code(parsed['time_range_start'])}-"
                f"{_delta_code(parsed['time_range_end'])}")
    if parsed.get("range_start"):
        return f"{parsed['range_start']}-{parsed['range_end']}"
    if parsed.get("days"):
        return f"{parsed['days']}d"
    if parsed.get("hours"):
        return f"{'%g' % parsed['hours']}h"
    if parsed.get("limit"):
        return str(parsed["limit"])
    return "?"


def _delta_code(delta) -> str:
    """timedelta -> '3h' / '2d' (whole days win over hours)."""
    seconds = int(delta.total_seconds())
    if seconds and seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    return f"{max(1, seconds // 3600)}h"
