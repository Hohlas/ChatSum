"""Schedule-screen helpers (from `service.ui`, step 5).

Weekday labels/tokens, the threshold wording, the schedule row label and the
schedule list of one chat. Re-imported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from service.i18n import t
from service.scheduler import parse_days
from service.uiformat import (_row_field, _chat_title, _chat_title_html,
                              _short_label, period_label, question_button)


def days_label(raw) -> str:
    """'1,3' -> 'Пн, Ср'; an empty or full selection -> «каждый день»."""
    days = parse_days(raw)
    if not days or len(days) == 7:
        return t("sched.every_day")
    return ", ".join(t(f"day.{d}") for d in days)


def condition_label(need) -> str:
    """The «few new messages» condition in words, for screens and labels."""
    value = int(need or 0)
    return t("sched.cond_value", count=value) if value > 0 else t("sched.cond_none")


# ISO weekdays, as the toggle screen shows them: two rows, Monday first.
WEEKDAY_ROWS = ((1, 2, 3, 4), (5, 6, 7))


def _days_all() -> list:
    return [1, 2, 3, 4, 5, 6, 7]


def _days_from_state(data: dict) -> list:
    """Marked weekdays from the FSM data; nothing stored means EVERY day.

    The default must be «all»: a daily digest is the normal case, and the add
    form has to be one press of «ОК» away from it. The two empty cases are kept
    apart on purpose — no value at all is «all», while an explicitly empty list
    is «nothing marked» (the state right after «Инвертировать» of a full week),
    and the OK button refuses it.
    """
    value = data.get("sched_days")
    if value is None:
        return _days_all()
    if isinstance(value, str):
        days = parse_days(value) or _days_all()
    else:
        days = [int(d) for d in value if str(d).isdigit()]
    return [d for d in _days_all() if d in set(days)]


def _days_toggle(days, number: int) -> list:
    """Flips one weekday in the selection, Monday first."""
    chosen = set(days or [])
    if number in chosen:
        chosen.discard(number)
    else:
        chosen.add(number)
    return [d for d in _days_all() if d in chosen]


def _days_invert(days) -> list:
    chosen = set(days or [])
    return [d for d in _days_all() if d not in chosen]


def days_token(days) -> str:
    """[1, 3, 5] -> '1,3,5'; a full week (or nothing) -> '' = every day."""
    chosen = sorted(set(days or []))
    if not chosen or len(chosen) == 7:
        return ""
    return ",".join(str(d) for d in chosen)


def _schedule_row_label(row, can_publish: bool = False) -> str:
    """Button label of one schedule row: publish mark, time, chat, period.

    `can_publish` is passed by the caller and means «this owner may publish from
    the service account at all» — that is the owner of the service only. The 📣
    itself comes from the CHAT's own switch (`publish_source`, which every
    schedule query joins in): a row whose chat is not published into carries no
    mark, and a guest's row never carries one even when a stale switch is still
    set in the DB — the mark must not promise a copy the run will not make
    (owner's rule, 22.11.2026).

    The weekdays and the condition are added only when they are NOT the default
    (every day, no condition): a normal row keeps the short label it always had.
    """
    mark = "📣 " if can_publish and _row_field(row, "publish_source") else ""
    # The red cross of 26.11.2026: the account is out of the chat, so this row
    # can never produce a summary. Better on the row than a failure at its hour.
    if _row_field(row, "join_state") in ("left", "failed"):
        mark = "❌ " + mark
    parts = [str(row["hhmm"] or "") or t("sched.by_threshold"),
             _chat_title(row), period_label(row["period"])]
    days = _row_field(row, "days")
    if days and len(parse_days(days)) < 7:
        parts.append(days_label(days))
    need = _row_field(row, "min_messages")
    if need:
        parts.append(f"≥{int(need)}")
    return mark + " · ".join(str(part) for part in parts)


async def _chat_schedules_view(db, chat_row, is_admin: bool = False) -> tuple:
    """«Расписание» from a chat's settings menu: the same menu, one chat wide.

    Returns (text, keyboard): the chat's own rows open the usual edit menu
    (`sch:edit:`), «➕ Добавить» goes straight to the time step for this chat
    (no general chat picker), «⬅️ Назад» returns to the chat's settings menu.
    """
    rows = await db.list_schedules_for_chat(chat_row["owner_id"],
                                            chat_row["chat_id"],
                                            reader=_row_field(chat_row, "reader", ""))
    kb_rows = [[InlineKeyboardButton(
        text=_schedule_row_label(r, can_publish=is_admin),
        callback_data=f"sch:edit:{r['id']}")]
        for r in rows]
    kb_rows.append([InlineKeyboardButton(
        text=t("common.add"), callback_data=f"sch:chat:{chat_row['id']}")])
    kb_rows.append([question_button("schedule", f"chatsch:{chat_row['id']}"),
                    InlineKeyboardButton(
        text=t("common.back"), callback_data=f"sumset:{chat_row['id']}")])
    header = t("sched.chat_header", title=_chat_title_html(chat_row))
    text = header if rows else header + "\n" + t("common.empty")
    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)
