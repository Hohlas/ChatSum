"""Small display formatters shared by the UI modules.

`_fmt_ts` turns a stored ISO stamp into the MSK «дд.мм чч:мм» a screen shows.
Kept here so `service.ui` and `service.ui_inline` share one definition.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from service import i18n
from aiogram.types import InlineKeyboardButton

from service.htmlsafe import escape_html
from service.i18n import current_lang, t
from service.scheduler import SINCE_PERIOD

MSK = timezone(timedelta(hours=3))


def _fmt_ts(iso: str) -> str:
    """'2026-11-09T10:29:34+00:00' -> '09.11 13:29' (MSK, display only)."""
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return str(iso)[:16]
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M")


def period_label(code: str) -> str:
    """How a stored period reads on a screen: «since» is not a core period."""
    if str(code or "").strip().lower() == SINCE_PERIOD:
        return t("sched.period_since")
    return last_period_label(code)


def last_period_label(code: str) -> str:
    """The «run the last period again» button's text, without the icon.

    A bare count means «the last N messages» — that is what the button does,
    and saying it removes the «what is this 200?» hesitation on the first run.
    A time span and a message range already read as a span («3-5 часов»,
    «300-400 сообщений»), so they are shown as they are.
    """
    if str(code or "").isdigit():
        return t("period.last_count", period=period_human(code))
    return period_human(code)


def _plural(n: int, one: str, few: str, many: str) -> str:
    value = abs(int(n)) % 100
    if 11 <= value <= 14:
        return many
    value %= 10
    if value == 1:
        return one
    if 2 <= value <= 4:
        return few
    return many


def _plural_en(n: int, one: str, other: str) -> str:
    """English plural rule: the singular form only for exactly one."""
    return one if abs(int(n)) == 1 else other


def _count_word(base: str, n: int) -> str:
    """The right word form for `n`; wordings live under `base_*` in the catalog."""
    if current_lang() == "ru":
        return _plural(n, t(base + "_one"), t(base + "_few"), t(base + "_many"))
    return _plural_en(n, t(base + "_one"), t(base + "_many"))


def period_human(code) -> str:
    """Canonical core period code -> short human label ('3h' -> '3 часа')."""
    if not code:
        return t("period.none")
    text = str(code)
    match = re.fullmatch(r"(\d+)\s*-\s*(\d+)([hd]?)", text)
    if match:
        start, end, unit = int(match.group(1)), int(match.group(2)), match.group(3)
        if unit == "h":
            return f"{start}-{end} {_count_word('period.hour', end)}"
        if unit == "d":
            return f"{start}-{end} {_count_word('period.day', end)}"
        return f"{start}-{end} {t('period.msg_many')}"
    match = re.fullmatch(r"(\d+)([hd])", text)
    if match:
        number, unit = int(match.group(1)), match.group(2)
        if unit == "h":
            return f"{number} {_count_word('period.hour', number)}"
        return f"{number} {_count_word('period.day', number)}"
    match = re.fullmatch(r"(\d+)", text)
    if match:
        number = int(match.group(1))
        return f"{number} {_count_word('period.msg', number)}"
    return text


# ── access ─────────────────────────────────────────────────────────────────


def _row_field(row, name: str, default=None):
    """A row value from either an sqlite Row or a plain dict.

    Schedule rows reach the UI in both shapes (the DB hands out `Row`, tests and
    the campaign build dicts), and `Row` has no `.get`.
    """
    try:
        return row[name]
    except (IndexError, KeyError):
        return default


def _chat_title(row) -> str:
    """Display name for a chats/membership row: title, else @username, else id."""
    keys = row.keys() if hasattr(row, "keys") else ()
    title = row["title"] if "title" in keys else None
    if title:
        return title
    username = row["username"] if "username" in keys else None
    if username:
        return "@" + username
    chat_id = row["chat_id"] if "chat_id" in keys else None
    return (t("common.chat_fallback", chat_id=chat_id) if chat_id is not None
            else t("common.chat_fallback_plain"))


def _chat_title_html(row) -> str:
    """`_chat_title` for a message BODY: a chat title is set by its owners.

    Telegram parses message bodies as HTML (see `service/htmlsafe.py`), so a
    title like «Чат <Мемы>» must not reach the template raw. Button labels and
    log lines keep the plain `_chat_title`: keyboards are not parsed.
    """
    return escape_html(_chat_title(row))


def _short_label(title: str, limit: int = 40) -> str:
    """A title as a one-line button label, cut where the width runs out."""
    text = " ".join(str(title or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def question_button(section: str, back: str) -> InlineKeyboardButton:
    """The «❔» button: opens `section` of the help, returning to `back`.

    `back` is a callback the bot already understands (e.g. `chat:7`), so the
    section's «Назад» simply re-runs that screen — no extra return plumbing.
    """
    return InlineKeyboardButton(text="❔",
                                callback_data=f"help:sec:{section}:{back}")
