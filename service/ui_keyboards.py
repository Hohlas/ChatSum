"""Keyboards of the bot UI (from `service.ui`, step 5).

Menus, help, the persistent reply row, the chat/schedule/period pickers, the
settings/top-up boards. Re-imported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import re

from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, KeyboardButtonRequestChat,
                           ReplyKeyboardMarkup,
                           ReplyKeyboardRemove)

from service import i18n, payments, runner, ui_const
from service.i18n import t
from service.ui_const import (CUSTOM_UNITS, DELIVERY_CHOICES, FIXED_PERIODS,
                              HELP_SECTIONS)
from service.uiformat import last_period_label, question_button


def main_menu_kb(is_admin: bool, novice: bool = False,
                 rag: bool = False) -> InlineKeyboardMarkup:
    # Сетка 2 + 2 + 1: строки по две кнопки — меню компактнее, «📚 Чаты»
    # остаётся последней и отдельной, то есть во всю ширину у нижнего края —
    # ближе всего к большому пальцу. Важно: в Telegram кнопки одной строки
    # делят ширину поровну, поэтому две в строке — это ровно половина
    # ширины, а не «шире»; шире одиночной кнопки быть не может.
    #
    # Новичку (ни одного саммари) «Лимиты» и «Расписание» не показываем: у него
    # ещё нет ни трат, ни чата, а два экрана без действия уводят от первого
    # результата. Они возвращаются сами после первого отчёта — это же условие
    # `menu_minimal` (первый отчёт или просмотренный образец).
    rows = [
        [InlineKeyboardButton(text=t("menu.settings"), callback_data="menu:settings"),
         InlineKeyboardButton(text=t("menu.help"), callback_data="menu:help")],
    ]
    if not novice:
        rows.append([
            InlineKeyboardButton(text=t("menu.limit"), callback_data="menu:limit"),
            InlineKeyboardButton(text=t("menu.schedules"),
                                 callback_data="menu:schedules")])
    if novice:
        # The value before the work: the sample is the only way to see what a
        # summary looks like before a chat is connected. One tap, and the
        # second door into the full menu opens (`menu_minimal`).
        rows.append([InlineKeyboardButton(text=t("sample.button"),
                                          callback_data="sample")])
    if is_admin:
        # «📊 Панель» — единственное отличие админского меню от гостевого;
        # приглашения живут внутри панели (кнопка «🎟 Приглашения»). Стоит
        # выше «Чатов», чтобы частая кнопка осталась внизу.
        rows.append([InlineKeyboardButton(text=t("menu.admin"), callback_data="adm:main")])
    if not novice:
        # The newest summaries live one tap away; only a user who has one can
        # need the screen (a novice is «no finished summary yet»).
        rows.append([InlineKeyboardButton(text=t("menu.recent"),
                                          callback_data="menu:recent")])
    # The archive question entry lives in the per-chat menu, not here: a
    # question is about one chat, so the chat chooses the scope.
    rows.append([InlineKeyboardButton(text=t("menu.chats"), callback_data="menu:chats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def help_kb() -> InlineKeyboardMarkup:
    """The help table of contents: one button per section, plus the menu."""
    rows = [[InlineKeyboardButton(text=t(f"help.section.{code}"),
                                  callback_data=f"help:sec:{code}")]
            for code in HELP_SECTIONS]
    rows.append([InlineKeyboardButton(text=t("common.back_menu"),
                                      callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def help_section_kb(back: str = None) -> InlineKeyboardMarkup:
    """«⬅️ Назад» under a section: to the screen `back`, or to the contents."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t("common.back"),
                             callback_data=back or "menu:help")]])


def _support_link(contact: str):
    """`(url, name)` of the developer's personal chat, or None.

    The contact is a setting (`BOT_SUPPORT_CONTACT`): «@name», a bare name, or a
    t.me link. A phone number or an e-mail is not a chat link — the caller keeps
    the plain-text line for those, because a wrong `url` button is worse than a
    readable contact. `url` buttons take http(s) only, so `tg://` is not passed
    through either.
    """
    value = (contact or "").strip()
    if not value:
        return None
    if value.lower().startswith(("http://", "https://")):
        return value, None
    lowered = value.lower()
    for prefix in ("t.me/", "telegram.me/", "www.t.me/"):
        if lowered.startswith(prefix):
            name = value[len(prefix):].strip("/")
            return (f"https://t.me/{name}", "@" + name) if name else None
    name = value[1:] if value.startswith("@") else value
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", name):
        return f"https://t.me/{name}", "@" + name
    return None


def _support_button(contact: str):
    """The «write to the developer» button, or None when the contact is no chat."""
    link = _support_link(contact)
    if link is None:
        return None
    url, name = link
    text = (t("help.contact_button", contact=name) if name
            else t("help.contact_button_generic"))
    return InlineKeyboardButton(text=text, url=url)


def _contact_kb(contact: str, back: str = None) -> InlineKeyboardMarkup:
    """«💬 Написать @name» + «⬅️ Назад» under the contact help section."""
    rows = []
    button = _support_button(contact)
    if button is not None:
        rows.append([button])
    rows.append([InlineKeyboardButton(text=t("common.back"),
                                      callback_data=back or "menu:help")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ── inline share: «📤 Отправить саммари в чат» ──────────────────────────────────────
# The chosen result is delivered by Telegram as the USER's own message (with a
# «via @bot» mark), so a guest can put his digest into a chat from his own
# account: no session of his is held by the service and no account of ours
# posts anything (docs/AlgDescription.md, «В чат от себя»).


def menu_reply_kb() -> ReplyKeyboardMarkup:
    """The persistent input-row keyboard: text entry always keeps «Меню»."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t("menu.button"))]],
        resize_keyboard=True,
        is_persistent=True,
    )


def _menu_keyboard():
    """Reply markup that keeps the menu reachable (see MENU_AS_REPLY_KEYBOARD)."""
    return (menu_reply_kb() if ui_const.MENU_AS_REPLY_KEYBOARD
            else ReplyKeyboardRemove())


def chat_picker_kb(channels: bool = True) -> ReplyKeyboardMarkup:
    """Picking a chat replaces the menu keyboard, so this one carries «Меню»
    too and stays persistent (it cannot be collapsed by accident).

    Both requests take every chat the person is in: the `chat_has_username`
    filter (a public address only) is gone (11.12.2026). It was there to keep a
    pick from promising a connect that cannot be made — the Bot API hands over
    just a number, and the reader account can open a number only if it already
    knows the chat (24.11.2026). But an empty list promises even less: a person
    with ordinary private groups had nothing to choose. A private pick is not a
    dead end either — the handler answers with «send its invite link» and the
    recipe (`add.id_unresolved`), which is exactly the fix needed, and it still
    connects right away when the chat IS open to us: a public name, an entity
    the reader already knows, or one another reader account reads.

    The title is requested too (`request_title`): a private chat is named in
    the answer and in the panel's guest list by it, while the numeric id alone
    is unreadable for the owner.

    `channels=False` hides «📢 Подключить канал»: a novice is looking for one
    chat to try the service on, and two almost identical grey keys are a choice
    with no difference for him.
    """
    rows = [[KeyboardButton(text=t("add.picker_group"),
                            request_chat=KeyboardButtonRequestChat(
                                request_id=1, chat_is_channel=False,
                                request_username=True, request_title=True))]]
    if channels:
        rows.append([KeyboardButton(text=t("add.picker_channel"),
                                    request_chat=KeyboardButtonRequestChat(
                                        request_id=2, chat_is_channel=True,
                                        request_username=True, request_title=True))])
    else:
        # A novice gets one more key here: «👀 Образец саммари 👀». It is the
        # one way to see the product before a chat is connected, and it sits on
        # the screen that asks for the first chat — the moment of doubt. The
        # extra eyes are the owner's wording: a grey reply key needs to be seen
        # without reading the surrounding text.
        rows.append([KeyboardButton(text=t("sample.picker"))])
    rows.append(
        # «Отмена» is matched by typed text, so the handler accepts every
        # shipped wording (`CANCEL_WORDS`) while the keyboard draws the
        # active one (same as the reply «📋 Меню»). The label carries ❌ for
        # the same reason the other two carry 👥 / 📢: this keyboard is a
        # REPLY one (the chat picker needs `request_chat`, which inline
        # buttons do not support), and the client paints reply keys grey —
        # without an emoji they read as dead next to the blue inline ones.
        [KeyboardButton(text=t("common.cancel_button"))]
        + ([KeyboardButton(text=t("menu.button"))]
           if ui_const.MENU_AS_REPLY_KEYBOARD else []))
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
    )


def summary_period_kb(chat_row_id: int, last_code: str = None,
                      novice: bool = False,
                      rag: bool = False) -> InlineKeyboardMarkup:
    """The chat's send screen: the period choices, and (later) history/settings.

    This is the first screen a chat tap leads to: the summary is what the user
    came for, so the period buttons sit closest to the thumb, right above
    «К списку чатов». «История» and «Настройки саммари» stand above them — but
    not for a novice: he has neither history nor settings worth a detour, and
    they come back by themselves once the first summary exists (`is_novice`).
    There is no one-shot publish toggle any more: publishing is the
    «Опубликовать» button under a ready summary (`runner.summary_nav_kb`), and
    the persistent switch in the schedule's edit menu governs scheduled runs
    only.
    """
    rows = []
    if not novice:
        rows.append([InlineKeyboardButton(text=t("card.history"),
                                          callback_data=f"hist:{chat_row_id}:0")])
        rows.append([InlineKeyboardButton(text=t("card.settings"),
                                          callback_data=f"sumset:{chat_row_id}")])
        if rag:
            rows.append([InlineKeyboardButton(
                text=t("menu.rag"),
                callback_data=f"rag:askchat:{chat_row_id}")])
    rows.append([InlineKeyboardButton(text=t(f"period.{code}"),
                                      callback_data=f"sum:{chat_row_id}:{code}")
                 for code in FIXED_PERIODS])
    row = []
    if last_code:
        row.append(InlineKeyboardButton(text="▶️ " + last_period_label(last_code),
                                        callback_data=f"sum:{chat_row_id}:last"))
    row.append(InlineKeyboardButton(text=t("period.custom"),
                                    callback_data=f"sum:{chat_row_id}:custom"))
    rows.append(row)
    rows.append([question_button("chatmenu", f"chat:{chat_row_id}"),
                 InlineKeyboardButton(text=t("card.back_chats"),
                                      callback_data="menu:chats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_kb() -> InlineKeyboardMarkup:
    """«Настройки»: только то, что общее для всех чатов владельца.

    «Формат саммари» и язык — сквозные. Списки отправителей («Приоритет
    сообщений») стали початовыми и живут в «Настройках саммари» чата;
    публикация в исходном чате — в меню расписания (она тоже своя у каждого
    чата).
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("settings.format"), callback_data="set:format")],
        [InlineKeyboardButton(text=t("settings.language"),
                              callback_data="menu:lang")],
        [InlineKeyboardButton(text=t("common.back_menu"), callback_data="menu:main")],
    ])


def language_kb(current: str) -> InlineKeyboardMarkup:
    """The interface-language picker: endonyms, current one ticked."""
    rows = [[InlineKeyboardButton(
        text=("✅ " if code == current else "") + i18n.LANG_LABELS[code],
        callback_data=f"set:lang:{code}")] for code in i18n.LANGS]
    rows.append([InlineKeyboardButton(text=t("common.back_settings"),
                                      callback_data="menu:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def priority_kb(chat_row_id: int) -> InlineKeyboardMarkup:
    """«Приоритет сообщений» одного чата: две списковые кнопки друг над другом.

    Каждая ведёт в свой список отправителей (исключённые / приоритетные) этого
    чата; «Назад» возвращает в «Настройки саммари» чата, откуда экран и открывают.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("priority.excluded"),
                              callback_data=f"flt:list:excluded:{chat_row_id}")],
        [InlineKeyboardButton(text=t("priority.priority"),
                              callback_data=f"flt:list:priority:{chat_row_id}")],
        [question_button("priority", f"chatprio:{chat_row_id}"),
         InlineKeyboardButton(text=t("common.back"),
                              callback_data=f"sumset:{chat_row_id}")],
    ])


def delivery_kb(current: str, back: str = "menu:settings") -> InlineKeyboardMarkup:
    """The four report formats; the current one is ticked.

    The report format is one per owner (not per chat), so the very same screen
    is opened from «Настройки» and from a chat card. `back` is where «⬅️ Назад»
    leads; every choice carries it too, so the screen keeps returning the user
    where they came from. The default («Настройки») keeps the bare
    `set:fmt:{code}` callback that the settings flow has always used.
    """
    suffix = "" if back == "menu:settings" else f":{back}"
    rows = [[InlineKeyboardButton(
        text=("✅ " if code == current else "") + f"{t(label)} — {t(hint)}",
        callback_data=f"set:fmt:{code}{suffix}")] for code, label, hint in DELIVERY_CHOICES]
    back_key = "common.back_settings" if back == "menu:settings" else "common.back"
    # The «Назад» of the «❔» returns to this very screen: `set:format` (from
    # «Настройки») or `set:format:<back>` (from a chat's settings).
    origin = "set:format" + ("" if back == "menu:settings" else f":{back}")
    rows.append([question_button("format", origin),
                 InlineKeyboardButton(text=t(back_key), callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def topup_kb(packages, enabled: bool = True) -> InlineKeyboardMarkup:
    """«Пополнить лимит»: one button per Stars package (messages <- Stars).

    Under the packages — a door to where Stars are bought (`payments.
    STARS_SHOP_URL`). The bot issues a Stars invoice and nothing else: it never
    takes a card, so a guest who has never met Stars needs to be told where the
    balance comes from. Not shown when selling is off — then there is nothing
    to buy, and the screen says so.
    """
    rows = [[InlineKeyboardButton(
        text=t("limit.package", messages=p.messages, stars=p.stars),
        callback_data=f"pay:buy:{p.messages}")] for p in packages]
    if not enabled or not packages:
        rows = [[InlineKeyboardButton(text=t("limit.topup_off"),
                                      callback_data="menu:limit")]]
    else:
        rows.append([InlineKeyboardButton(text=t("limit.stars_shop"),
                                          url=payments.STARS_SHOP_URL)])
    rows.append([InlineKeyboardButton(text=t("common.back"), callback_data="menu:limit")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pay_confirm_kb(messages: int, stars: int) -> InlineKeyboardMarkup:
    """Confirm the terms before the invoice: the actual purchase consent.

    The buyer must confirm agreement with the terms before paying (Bot Platform
    Developer Terms §6.2) — this screen is that confirmation.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        # The price shown on the button rides in the callback data, so the
        # invoice cannot charge a different amount than the buyer confirmed
        # (the catalog may change while the screen sits in the chat).
        [InlineKeyboardButton(text=t("pay.confirm", stars=stars),
                              callback_data=f"pay:go:{messages}:{stars}")],
        [InlineKeyboardButton(text=t("pay.terms_button"), callback_data="pay:terms")],
        [InlineKeyboardButton(text=t("common.back"), callback_data="lim:topup")],
    ])


def custom_period_kb(chat_row_id: int, back: str = None) -> InlineKeyboardMarkup:
    """Units for the typed value: «3» + Час = 3 hours, «3-5» + Час = 3-5 hours.

    `back` overrides the «⬅️ Назад» target: the schedule flow returns to its own
    limit step instead of the chat card.
    """
    rows = [[InlineKeyboardButton(text=t(label), callback_data=f"cper:{chat_row_id}:{unit}")
             for unit, label in CUSTOM_UNITS]]
    rows.append([InlineKeyboardButton(
        text=t("common.back"), callback_data=back or f"chat:{chat_row_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
