"""Texts and keyboards of the run screens (from `service.runner`).

Refusals, the «лимит» top-up button, the unblock button and the navigation tail
under a digest. Re-imported by `service.runner`, so callers are unchanged.
"""

from __future__ import annotations

from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev


async def summary_nav_kb(db, owner_id: int, chat_id: int,
                         share: Optional[str] = None,
                         admin: bool = False,
                         refund_percent: int = 0,
                         first: bool = False,
                         rag: bool = False) -> InlineKeyboardMarkup:
    """Кнопки под готовым саммари: отправить, вернуть или опубликовать.

    «Назад» ведёт в карточку того же чата (её открывает штатный callback
    `chat:<id>`); если строки чата в списке владельца уже нет, откатываемся
    в список чатов. Сбой чтения строки саммари не роняет: кнопки всё равно
    должны прийти, поэтому ошибка гасится.

    Две роли — две нижние кнопки, и это не дублирование:

    * `share` — имя чата для кнопки «📤 Отправить саммари в чат»: клиент спрашивает, в
      какой чат отправить, и выбранное саммари Telegram доставляет от имени
      пользователя. None (у бота выключен инлайн-режим) — кнопки нет: нажатие
      на неё у бота без инлайна не делает ничего;
    * `admin` — владелец сервиса: его копию постит аккаунт-читатель, поэтому
      ему нужна кнопка «📣 Опубликовать» (`pubask:` — тот же путь, что у
      планового прогона с галкой, с приветствием и всеми проверками). Возврат
      за отправку ему не нужен: лимита сообщений у него нет;
    * гость — только «📤 Отправить саммари в чат»: инлайн-отправку Telegram
      подтверждает сам (`chosen_inline_result`), и возврат оформляется без
      кнопки проверки. Ручная пересылка и её кнопка убраны из потока
      (владелец, 02.12.2026): обработчик `sharecheck:` остаётся для старых
      клавиатур, но нового входа у него нет. Кнопка стоит под КАЖДЫМ саммари.

    `refund_percent` (обычно `BOT_SHARE_BONUS_PERCENT`) попадает в подпись
    кнопки; 0 — возврата нет, и кнопки отправки у гостя тоже нет.

    `first` — под ПЕРВЫМ готовым саммари гостя: над возвратом появляется
    «⏰ Добавить в расписание». Регулярное использование — главное обещание
    сервиса, а после первого дайджеста гость иначе не видит пути к нему
    (владелец, 01.12.2026). Кнопка ведёт в тот же мастер расписания, что и
    меню, с уже выбранным чатом — один шаг вместо «меню → Расписание → чат».
    """
    try:
        row_id = await db.get_chat_row_id(owner_id, chat_id)
    except Exception as exc:
        ev(f"summary keyboard chat lookup failed: {type(exc).__name__}")
        row_id = None
    back = f"chat:{row_id}" if row_id is not None else "menu:chats"
    percent = max(0, min(100, int(refund_percent or 0)))
    rows = []
    if rag and row_id is not None:
        rows.append([InlineKeyboardButton(
            text=t("menu.rag"), callback_data=f"rag:askchat:{int(row_id)}")])
    if first and row_id is not None:
        rows.append([InlineKeyboardButton(
            text=t("run.schedule"), callback_data=f"sch:chat:{int(row_id)}")])
    if share is not None and (admin or percent > 0):
        rows.append([InlineKeyboardButton(
            text=t("run.share"),
            callback_data=f"shareask:{int(chat_id)}")])
    if admin:
        rows.append([InlineKeyboardButton(
            text=t("run.publish"),
            callback_data=f"pubask:{int(chat_id)}")])
    rows.append([InlineKeyboardButton(text=t("run.back"), callback_data=back),
                 InlineKeyboardButton(text=t("run.menu"),
                                      callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# anyone else instead of quietly posting from a shared account.


# One press at a time (PUBLISH_IN_FLIGHT) and one copy per summary
# (PUBLISH_RECENT): both are about the same complaint — a slow publication with
# a pressable button under it turned into a handful of identical copies.


# The chat (or the account) is not able to publish right now — a state set by
# an earlier failure, see service/publish.py. Distinct from `failed`: nothing
# was even attempted, so there is no new error to report.


# The post is made almost entirely of the parts that are identical in EVERY chat
# (the «Темы по популярности…» header, the bot signature, and — until
# 18.11.2026 — the statistics block). Lols.bot measured exactly this on our
# reader account: `uniqueness 5.9%`, and it is what a filing system reads as a
# template mailing rather than a digest (docs/chat_select.md).


# Floor for the published text, in bytes of what actually goes into the chat.
# The number is about the SHARE of the shared tail, not about content: the tail
# (header plus signature) is ~250–300 bytes of rich HTML, so 2048 keeps it under
# ~15% of a post, while an empty report («Нет содержательных тем», 89 bytes of
# body) is ~400 bytes in total and is refused. A normal digest is 30–70 KB, so
# the gate never touches one — it exists to stop a post that IS the tail, which
# is what anti-spam reads as a template mailing (docs/chat_select.md).
# Agreed with the owner on 18.11.2026; one number, one line to change.


# Ceiling for the owner's own header text (`publish_to_source(note=…)`). The
# rich copy has room, but the fallback routes carry the header in a caption,
# where Telegram's limit is 1024 characters for the WHOLE caption; 500 keeps
# the note plus «📄 Сводка «…»» inside it. Longer input is cut, not refused:
# the post must not be lost over a long greeting.
NOTE_MAX_CHARS = 500


def _quota_topup_kb(cfg, missing: int = None) -> Optional[InlineKeyboardMarkup]:
    """The «⭐ Пополнить лимит» button for a quota note.

    Only when the seller actually takes Stars: with `BOT_PAYMENTS_ENABLED=0`
    there is nothing to buy, so the note carries no button at all. `missing`
    (how many messages the user's request falls short of) rides the label when
    the caller knows it — the answer to «how much do I need».
    """
    if not cfg.payments_enabled:
        return None
    label = (t("limit.topup_missing", missing=int(missing))
             if missing is not None and int(missing) > 0 else t("limit.topup"))
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=label, callback_data="lim:topup")]])


def _access_denied_text(reason: str) -> str:
    if reason == "blocked":
        return t("common.blocked")
    return t("run.no_messages")


def not_in_chat_text(state: str, chat_name: str) -> str:
    """Why the reader cannot read the chat.

    'pending' is not the same as 'not in the chat': the reader account has sent
    a join request and the chat's admins have not approved it yet. Only they
    can change it, and Telegram grants no history to a non-member. The wording
    stays deliberately short — what the guest sees — while the button carries
    the instruction (`connect_help_kb`); the background watcher
    (`service/membership.py`) tells him either the approval or the end of the
    wait.
    """
    if state == "left":
        return t("run.reader_left", chat=escape_html(chat_name))
    if state != "pending":
        return t("run.reader_not_in_chat")
    return t("run.reader_pending", chat=escape_html(chat_name))


def _not_in_chat_key(state: str) -> str:
    """The wording key behind `not_in_chat_text`, for a caller that builds the
    message itself (a scheduled notice repeats the same reason in the owner's
    language, see `_tell_scheduled`)."""
    if state == "left":
        return "run.reader_left"
    return "run.reader_pending" if state == "pending" else "run.reader_not_in_chat"


def _block_reason_key(why: str) -> str:
    """The `run.block.*` sentence for a pre-flight refusal (`_publish_preflight`).

    The reason string is a machine code (`state_removing`, `account_paused:…`);
    the owner reads a sentence. Unknown codes fall back to a neutral one — a
    wrong guess about WHY is worse than «publication is blocked».
    """
    if why.startswith("account_paused"):
        return "run.block.account"
    if why in ("removed", "state_removing"):
        return "run.block.removed"
    if why.startswith("state_"):
        return "run.block.chat"
    if why.startswith("preflight_"):
        return "run.block.rights"
    return "run.block.other"


def _unblock_kb(chat_id: int) -> InlineKeyboardMarkup:
    """«🔓 Снять блокировку» under a skipped scheduled run."""
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=t("run.unblock"), callback_data=f"pubunblock:{int(chat_id)}")]])


def connect_help_kb(back: str = "menu:chats",
                    chats: bool = True) -> InlineKeyboardMarkup:
    """«📚 Мои чаты» + «📖 Инструкция» under a message about connecting a chat.

    Lives here rather than in `ui`: the run path builds the same button, and
    `ui` imports `runner`, never the other way round. `back` is a callback the
    bot already understands, so the help section's «Назад» re-opens that screen.

    `chats=False` drops the list button: a chat being joined through an invite
    link has no id until the request is approved, so it is NOT in the list yet
    and the button would promise something the list cannot show (10.12.2026).
    The instruction comes first, the list second (owner's order, 10.12.2026).
    """
    row = []
    row.append(InlineKeyboardButton(text=t("add.help_button"),
                                    callback_data=f"help:sec:addchat:{back}"))
    if chats:
        row.append(InlineKeyboardButton(text=t("menu.chats"),
                                        callback_data="menu:chats"))
    return InlineKeyboardMarkup(inline_keyboard=[row])
