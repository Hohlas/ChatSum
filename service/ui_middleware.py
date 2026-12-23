"""Router middleware and the access/support entry points (from `ui.py`, step 5).

Update journaling, the screen trail, the language switch, the access check on a
press and the two small views (publication payload, payment support). Re-exported
by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

from typing import Optional

from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup)

from service import i18n, payments, runner
from service.i18n import t
from service.log import ev
from service.ui_admin import nav_screen
from service.ui_flow import _ack, register_and_check
from service.ui_keyboards import _support_button
from service.uiformat import _fmt_ts


class UpdateLogMiddleware:
    """One log line per incoming update, without values and secrets.

    Commands log the command word only ("text_input"` for plain texts, since
    they may contain a custom period or an invite code — values must not be
    logged per plan §8).
    """

    def __init__(self, ui_state) -> None:
        self._ui_state = ui_state

    async def __call__(self, handler, event, data):
        user_id = getattr(getattr(event, "from_user", None), "id", None)
        if getattr(event, "data", None) is not None:  # CallbackQuery
            ev(f"callback {event.data} user_id={user_id}")
        else:  # Message
            state = data.get("state") if isinstance(data, dict) else None
            state_name = None
            if state is not None:
                try:
                    state_name = await state.get_state()
                except Exception:
                    pass
            text = (getattr(event, "text", None) or "").strip()
            if text.startswith("/"):
                command_word = text.split()[0]
                ev(f"command {command_word} user_id={user_id}"
                   + (f" state={state_name}" if state_name else ""))
            elif getattr(event, "chat_shared", None) is not None:
                ev(f"picker shared user_id={user_id} state={state_name}")
            elif getattr(event, "successful_payment", None) is not None:
                # A service message with the Stars receipt: no text at all, so
                # it must not be logged as a typed input.
                ev(f"payment receipt user_id={user_id}")
            elif text in self._ui_state.reply_screens:
                # A reply-key press is a button, not input: our own wording is
                # safe to name, and the trail code keeps log and panel aligned.
                ev(f"button {self._ui_state.reply_screens[text]} user_id={user_id}"
                   + (f" state={state_name}" if state_name else ""))
            else:
                ev(f"text_input user_id={user_id}"
                   + (f" state={state_name}" if state_name else ""))
        return await handler(event, data)


class NavMiddleware:
    """Records the screen behind every button press for the admin card.

    One row per user and screen with counters (`db.log_nav`), not a press log:
    the diagnostic question — which screens did he open, where did he stop —
    needs the distinct screens, while a full press log would drown the journal
    and the CSV archive. Runs before the handler, so a press that is refused
    (blocked plan, unavailable reader) is recorded too: a refusal is exactly
    what makes a newcomer give up. Reply-keyboard labels count as presses via
    `REPLY_SCREENS` — the client sends them as plain text, and a trail that
    only sees callbacks hid the whole first screen of a newcomer. Never raises
    — a trail failure must not break the user flow.
    """

    def __init__(self, db, ui_state):
        self._db = db
        self._ui_state = ui_state

    async def __call__(self, handler, event, data):
        raw = getattr(event, "data", None)
        user = getattr(event, "from_user", None)
        screen = None
        if raw is not None and user is not None:
            screen = nav_screen(raw)
        elif user is not None:
            # A reply-key press is a screen too: the callback-only trail used
            # to hide «👥 Подключить группу» / «👀 Образец» from the panel.
            screen = self._ui_state.reply_screens.get(
                (getattr(event, "text", None) or "").strip())
        if screen is not None and user is not None:
            try:
                await self._db.log_nav(user.id, screen)
            except Exception as exc:  # diagnostics must not break the flow
                ev(f"screen trail write failed screen={screen}: "
                   f"{type(exc).__name__}")
        return await handler(event, data)


class LanguageMiddleware:
    """Pins the active UI language for the whole update.

    Precedence (`i18n.resolve_lang`): the hand-picked language (`prefs.language`)
    wins over the Telegram `language_code`; an unknown or undetected language
    falls back to English. The token restores the previous value afterwards, so
    nothing leaks between updates.
    """

    def __init__(self, db):
        self._db = db

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        token = None
        if user is not None:
            stored = None
            try:
                stored = await self._db.get_language(user.id)
            except Exception:
                stored = None
            token = i18n.pin_lang(
                i18n.resolve_lang(user.language_code, stored))
        try:
            return await handler(event, data)
        finally:
            if token is not None:
                i18n.unpin_lang(token)


async def check_access(alert_service, db, cfg, cb: CallbackQuery) -> bool:
    """Door check for callbacks that act on data: a blocked plan, nothing else.

    Inline buttons stay clickable in the chat history forever, so every
    data-touching callback re-checks the user. The quota is not part of that
    check: it is enforced where the work happens (a summary and a publication
    inside `service/runner.py`), and an empty budget must still open the
    screens — otherwise the guest cannot reach «Лимиты» to top up.
    """
    _, _, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
    if reason == "blocked":
        ev(f"access denied user_id={cb.from_user.id} reason=blocked")
        await _ack(cb, t("common.blocked"))
        return False
    return True


async def _publish_payload(db, owner_id: int, chat_id: int,
                           summary_id: int = None) -> Optional[dict]:
    """Что «Опубликовать» пошлёт в исходный чат: снимок выбранного саммари.

    Без `summary_id` берётся последнее саммари чата (кнопка под свежим
    саммари), с ним — конкретная запись истории; чужая или из другого чата
    строка не принимается. None означает «публиковать нечем» — строки нет,
    она без payload (саммари до появления кнопки) или payload битый. Один
    ответ на все три случая: кнопка в чате живёт долго, объяснять разницу
    пользователю нечем.
    """
    if summary_id is not None:
        row = await db.get_summary(summary_id, owner_id)
        if row is None or int(row["chat_id"]) != int(chat_id):
            return None
    else:
        row = await db.get_latest_summary(owner_id, chat_id)
    return runner.payload_from_row(row)


async def _paysupport_view(db, cfg, user) -> tuple:
    """`/paysupport`: the buyer's purchases and the way to report a problem.

    Telegram requires a bot selling digital goods to answer `/paysupport` and
    to handle payment issues; the refund itself is issued by the owner (admin
    panel), so this screen explains the route and journals a request.
    """
    rows = await db.list_payments(user.id, limit=5, offset=0)
    # A clickable contact replaces the text line: the same «Связь: …» twice on
    # one screen is noise, and a live link is what a buyer actually needs. A
    # contact that is not a chat (a phone, an e-mail) keeps the text line.
    link = _support_button(cfg.support_contact)
    lines = [payments.support_text("" if link else cfg.support_contact)]
    if rows:
        lines += ["", t("pay.your_purchases")]
        for payment in rows:
            status = (t("pay.status_refunded") if payment["status"] == "refunded"
                      else t("pay.status_paid"))
            lines.append(t("pay.row", ts=_fmt_ts(payment['created_at']),
                           stars=payment['stars'], messages=payment['messages'],
                           status=status))
    else:
        lines += ["", t("pay.no_purchases")]
    kb_rows = [[link]] if link is not None else []
    kb_rows.append([InlineKeyboardButton(text=t("pay.sos_button"),
                                         callback_data="pay:sos")])
    kb_rows.append([InlineKeyboardButton(text=t("common.back_menu"),
                                         callback_data="menu:main")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)
