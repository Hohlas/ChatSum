"""Small helpers shared by the DB facade and its query mixins."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


# One explicit busy-timeout policy for every writer sharing bot_service.db
# (background RAG queue + UI handlers + backup/CLI tools). SQLite's implicit
# default is 5000 ms; 10000 ms gives the low-priority queue more headroom.
SQLITE_BUSY_TIMEOUT_MS = 10000
SQLITE_BUSY_TIMEOUT_SEC = SQLITE_BUSY_TIMEOUT_MS / 1000.0


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# How a finished summary is delivered to its owner (UI «Формат отчёта»):
#   telegraph — a telegra.ph page + a link in the chat;
#   rich      — the text itself in the chat, long parts collapsed (default;
#               plain text is the fallback if the Bot API refuses the rich
#               message — see main._emit_rich);
#   html      — the rendered HTML report as a document;
#   md        — the markdown report as a document.
DELIVERY_FORMATS = ("telegraph", "rich", "html", "md")
DEFAULT_DELIVERY = "rich"

# Criteria the admin user list can be ordered by (UI «🔀 Сортировка»). The value
# is a SQL fragment, so only these keys may ever reach the query — the panel
# passes the key, never raw SQL.
USER_ORDERS = {
    "activity": "COALESCE(last_seen, '') DESC, u.tg_user_id DESC",
    "messages": "COALESCE(u.msg_used, 0) DESC, COALESCE(last_seen, '') DESC",
    "stars": "stars_paid DESC, COALESCE(last_seen, '') DESC",
    "summaries": "summaries_total DESC, COALESCE(last_seen, '') DESC",
    "alpha": "LOWER(COALESCE(u.username, '')) ASC, u.tg_user_id ASC",
}
DEFAULT_USER_ORDER = "activity"

# Optional user-list filters (`service/ui.py` «🎚 Отбор»). Key = a single char
# carried in callback data, value = a SQL condition over the aliased row `u`.
# Only these keys ever reach the query, and every checked code must hold at
# once — a filter narrows the list.
USER_FILTERS = {
    "p": ("(SELECT COALESCE(SUM(CASE WHEN status = 'paid' THEN stars END),0) "
          "FROM payments WHERE tg_user_id = u.tg_user_id) > 0"),
    "r": ("EXISTS(SELECT 1 FROM payments WHERE tg_user_id = u.tg_user_id "
          "AND status = 'refunded')"),
    "s": ("(SELECT COALESCE(SUM(summaries),0) FROM usage "
          "WHERE tg_user_id = u.tg_user_id) > 0"),
    "b": "u.plan = 'blocked'",
    "i": "NOT EXISTS(SELECT 1 FROM events WHERE tg_user_id = u.tg_user_id)",
}


def _user_filter_sql(filters: str) -> str:
    """The AND-condition for the checked filter codes ('' for none/unknown).

    Unknown characters are dropped, so a stale button cannot break a screen.
    """
    codes = [c for c in dict.fromkeys(str(filters or "")) if c in USER_FILTERS]
    if not codes:
        return ""
    return "".join(" AND " + USER_FILTERS[c] for c in codes)




def _msknow_iso() -> str:
    """MSK wall-clock stamp for a column compared by calendar date.

    `memberships.pending_since` is counted against `quota.day_key()` (MSK), so
    storing UTC shifted a request made after 21:00 UTC into the previous day and
    let the daily join cap forget it. `joined_at` already uses this clock.
    """
    return datetime.now(timezone(timedelta(hours=3))).replace(
        microsecond=0).isoformat()


# Upper bound of one journal `detail`. Error texts are stored verbatim (see
# service/runner.py and service/errors.py), but a single pathological blob must
# not bloat the row (and the CSV backup).
EVENT_DETAIL_MAX = 4000
