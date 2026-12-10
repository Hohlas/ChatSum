"""Access checks and screen plumbing (from `service.ui`, step 5).

Registration and the quota verdict, the two guards used outside the runner
(`register_and_check`, `may_spend`), and the screen helpers every handler goes
through: edit-in-place with a fallback, the callback acknowledgement, the
resolve/join failure wording and the chat-link detector. Re-exported by
`service.ui`, so callers are unchanged.
"""

from __future__ import annotations

from typing import Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from service import alerts, engine, guest_talk, quota, refs
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_admin import _user_tag
from service.ui_const import DEFAULT_PERIOD


async def _last_period(db, user_id: int) -> str:
    """The ready-to-run period: the user's last custom one, else DEFAULT_PERIOD."""
    return (await db.get_last_period(user_id)) or DEFAULT_PERIOD


async def register_and_check(alert_service, db, cfg, user):
    """Registers the user and answers whether he may open the bot at all.

    Returns `(row, is_admin, may_enter, reason)`; `reason` is the quota verdict
    from `quota.access_verdict`: `''` (budget available), `no_quota` (budget
    empty) or `blocked`. `may_enter` is False only for a blocked plan.

    An empty budget must not close the door: the screen that lets a guest pay
    («📊 Лимиты» → «⭐ Пополнить лимит») lives behind it, and refusing at the
    entrance left such a guest with no way out. Spending is gated where it
    happens instead: a summary and a publication inside `service/runner.py`,
    joining a chat by `may_spend` below.

    The single registration path: a new row (first `/start`, first button press
    on an old message, or a first payment) is journaled as `register` once; the
    award of the signup budget happens on INSERT only (`db.upsert_user`).
    """
    is_admin = cfg.is_admin(user.id)
    created = await db.upsert_user(user.id, user.username, is_admin=is_admin,
                                   signup_messages=cfg.signup_messages,
                                   display_name=guest_talk.full_name(user))
    row = await db.get_user(user.id)
    if created and row is not None:
        ev(f"registered user_id={user.id} budget={row['msg_limit']}")
        await _rec(db, user.id, "register",
                   f"plan={row['plan']} budget={row['msg_limit']}")
        # A new row is a rare, one-off event, so its own dedup key means the
        # cooldown never merges two different users (each id alerts once).
        await alert_service.notify(
            "signup", user_id=user.id, user_label=_user_tag(user),
            dedup_key=f"signup:{user.id}",
            fields={"budget": row["msg_limit"]},
            diagnostics=(f"user_id: {user.id}\n"
                         f"username: {user.username or '-'}\n"
                         f"plan: {row['plan']}\n"
                         f"budget: {row['msg_limit']}"))
    access = quota.access_verdict(row, is_admin)
    return row, is_admin, access.reason != "blocked", access.reason


async def may_spend(alert_service, db, cfg, user) -> tuple:
    """`(row, is_admin, allowed, reason)`: may this user make the reader spend?

    Guarded here: `True` only while the message budget lasts. Used where the
    reader account is spent *outside* the runner — joining a chat, which is
    capped per day (`max_joins_per_day`) to protect the reader account. A
    summary and a publication need no gate here: the runner checks the quota
    itself, and that is the one place the scheduler also passes through.
    """
    row, is_admin, _may_enter, reason = await register_and_check(alert_service, db, cfg, user)
    return row, is_admin, reason == "", reason


def _no_access_text() -> str:
    return t("limit.no_access")


async def _screen_to(target, text: str, kb=None, **kwargs) -> None:
    """Shows a screen to a callback (edited in place) or to a message (new).

    A CallbackQuery carries the message whose button was pressed, so the screen
    replaces it right under the user's finger (`_show_screen`); a Message comes
    from a typed step and has no button to replace, so the screen is simply
    sent.
    """
    if isinstance(target, CallbackQuery):
        await _show_screen(target, text, kb, **kwargs)
    else:
        await target.answer(text, reply_markup=kb, **kwargs)


async def _ack(target, text: str = None, **kwargs) -> None:
    """Answer a callback (or send a short reply), tolerating a stale query.

    Telegram rejects answerCallbackQuery once the query has waited too long
    (a network hiccup leaves a backlog of stale callbacks). That must not abort
    the handler, so TelegramBadRequest is swallowed.
    """
    try:
        answer = target.answer
        await answer(text, **kwargs)
    except TelegramBadRequest:
        pass


def _resolve_error(exc) -> str:
    """Причина, по которой чат не открылся, словами пользователя.

    Ядро отдаёт КОД (`engine.ChatResolveError.code`), а перевод берётся из
    каталога: тексты Telegram («Username not occupied», «Could not find the
    input entity») на русском экране читались бы как чужая речь. Неизвестный
    код — общая формулировка; подробность остаётся в журнале.
    """
    key = f"resolve.{getattr(exc, 'code', 'failed')}"
    text = t(key)
    return text if text != key else t("resolve.failed")


# Всё, чем `engine.ensure_membership` / `engine.join_by_invite` объясняют
# неудачный вход: строки написаны для журнала (и для разбирательства), а на
# экране им соответствуют формулировки из каталога — иначе «no chat in invite
# response» уходит пользователю как есть. Новый код без перевода получит общую
# фразу, а сам код останется в журнале (см. `_add_chat`), поэтому ни один
# разбор не останется без следов.
JOIN_FAILURE_KEYS = {
    "daily join cap reached": "joinreason.cap",
    engine.ACCOUNT_RESTRICTED: "joinreason.account_restricted",
    "too many channels": "joinreason.too_many",
    "chat is private / banned": "joinreason.closed",
    "already a participant": "joinreason.already",
}


def _join_error(detail) -> str:
    """Неудачный вход словами пользователя (см. JOIN_FAILURE_KEYS)."""
    code = (detail or "").strip()
    if code.startswith("flood wait"):
        return t("joinreason.flood")
    key = JOIN_FAILURE_KEYS.get(code)
    return t(key) if key else t("joinreason.unknown")


def _ref_in_text(text: str) -> Optional[str]:
    """Ссылка на чат внутри обычного сообщения — то, что предлагаем подключить.

    Ссылка-приглашение (`t.me/+...`) годится в любом месте текста: так их и
    пересылают. Публичная ссылка или `@username` — только если ИМИ является всё
    сообщение: имя внутри обычной речи не должно поднимать кнопку подключения.
    """
    target = refs.find_invite_link(text)
    if target is not None:
        return target
    if refs.parse_chat_ref(text) is not None:
        return text
    return None


async def _show_screen(cb, text: str, kb=None, toast: str = None, **kwargs) -> None:
    """Shows a screen by EDITING the message whose button was pressed.

    Why: the bot cannot scroll the user's window (Bot API has no method for it),
    and the official clients keep the history position on purpose while the user
    reads upwards. A screen sent as a new message therefore appears in the part
    of the chat the user cannot see. Editing the message that carried the button
    puts the new screen exactly where the user is looking.

    Why with a fallback: an edit is impossible when Telegram refuses it (the
    message is a photo, was deleted, or is already the same screen —
    "message is not modified"), and the screen must open anyway.

    This also answers the press (`toast` is optional), because Telegram shows
    only the FIRST answer to a callback: a handler that acknowledges early can
    never show a notification later. So handlers do not call `_ack` themselves
    before reaching here — one press, one answer, whether it is the screen or a
    refusal.

    A step that waits for TYPED input goes through here too when the prompt has
    something to READ: the campaign setting editor replaces the card it came
    from (measured 17.11 — a prompt sent as a new message appears at the bottom
    of the chat, far from the button the owner had scrolled to, and the Bot API
    cannot scroll a client). The ANSWER to the typed value is still a new
    message: by then the owner is at the input field.
    """
    try:
        await cb.message.edit_text(text, reply_markup=kb, **kwargs)
    except TelegramBadRequest as exc:
        if "not modified" in str(exc):
            # The same screen pressed twice: the message already shows it.
            await _ack(cb, toast)
            return
        await cb.message.answer(text, reply_markup=kb, **kwargs)
    await _ack(cb, toast)


async def _reply_no_access(message: Message) -> None:
    await message.answer(_no_access_text())
