"""The owner's window into the talks with guests.

Why: a guest talks to the bot in his own DM, and the owner answers for that
dialog without ever seeing it. Two things were missing — what the bot told a
guest on its own (a join approved, a wait given up, a dead invite), and what
the guest wrote back. Worse, a notice Telegram refused to deliver (the guest
blocked the bot or deleted the account) left one log line nobody reads, while
the guest was promised an answer that would never come.

So: every background notice is mirrored into the «Переписка» topic, every
message a guest sends to the bot is mirrored there too, and a notice that could
not be delivered is reported in «Гости» together with its text — the owner can
pass it on by hand.

What is NOT mirrored: the bot's ordinary screens and the summaries. Those are
the guest's own work — menus, his digest — not correspondence about a
connection, and a digest is a long document with files attached.
"""

from __future__ import annotations

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from service import i18n, ops
from service.htmlsafe import escape_html
from service.log import ev

# The ops topic that keeps the correspondence (see `service/ops.py::OPS_TOPICS`).
TOPIC = "dialog"


def full_name(user) -> str:
    """`first_name` + `last_name` of a Telegram user, or "" when both are empty.

    One place for every caller that stores or shows a guest's human name.
    """
    first = (getattr(user, "first_name", None) or "").strip()
    last = (getattr(user, "last_name", None) or "").strip()
    return " ".join(part for part in (first, last) if part)


def identity(user) -> str:
    """How to name a user we hold the Telegram object for.

    `@username` first — it is the one handle that opens his profile — else the
    name Telegram shows, else «id N». A guest with no @username used to be
    «id 2000000012» in every notice; the owner asked for the name instead
    (07.12.2026).
    """
    username = (getattr(user, "username", None) or "").strip().lstrip("@")
    if username:
        return f"@{username}"
    name = full_name(user)
    if name:
        return name
    return i18n.text("ru", "admin.guests_who_id", id=getattr(user, "id", "?"))


async def identity_for(db, user_id) -> str:
    """`identity` from the base: a background notice has no Telegram object.

    Reads the stored `@username`, then the stored `display_name`
    (`users.display_name`, written on every registration): the id stays the last
    resort, for a row we have never seen.
    """
    try:
        row = await db.get_user(int(user_id))
    except Exception:
        row = None
    username = ((row["username"] if row is not None else None) or "").strip()
    if username:
        return f"@{username}"
    keys = row.keys() if row is not None and hasattr(row, "keys") else ()
    name = ((row["display_name"] if "display_name" in keys else None)
            or "").strip()
    if name:
        return name
    return i18n.text("ru", "admin.guests_who_id", id=user_id)


async def _mirror(ops_channel, line: str) -> bool:
    """One line into the correspondence topic; failure is logged, not raised."""
    try:
        return await ops_channel.send(TOPIC, line, parse_mode="HTML")
    except Exception as exc:
        ev(f"guest talk: mirror failed ({type(exc).__name__})")
        return False


def _why(exc: Exception) -> str:
    """Why Telegram refused a message to a guest, in the owner's words."""
    if isinstance(exc, TelegramForbiddenError):
        return "гость заблокировал бота или удалил аккаунт"
    if isinstance(exc, TelegramBadRequest):
        return "Telegram не нашёл этот чат"
    return f"Telegram отказал ({type(exc).__name__})"


async def to_guest(ops_channel, cfg, db, bot, guest_id: int, text: str,
                   markup=None) -> bool:
    """A background notice to a guest: sent, copied to the owner, loss reported.

    Returns True when Telegram took the message. A refusal is not silent: the
    log keeps the line it always had, and «Гости» gets the reason AND the text,
    so the owner can deliver it by hand — the guest was promised an answer.

    The owner himself is a user of the same bot: his messages are not mirrored
    (the «Гости» copy is already his), but the delivery check is the same.
    """
    if bot is None:
        return False
    try:
        await bot.send_message(int(guest_id), text, reply_markup=markup)
    except Exception as exc:
        ev(f"notice failed user_id={guest_id} ({type(exc).__name__})")
        await _undelivered(ops_channel, cfg, db, bot, int(guest_id), text, exc)
        return False
    if not cfg.is_admin(int(guest_id)):
        await _mirror(ops_channel, f"→ {await identity_for(db, guest_id)}\n{text}")
    return True


async def _undelivered(ops_channel, cfg, db, bot, guest_id: int, text: str,
                       exc: Exception) -> None:
    """«Could not write to the guest»: the reason and the undelivered text."""
    name = escape_html(await identity_for(db, guest_id))
    try:
        await ops_channel.notify_guests(
            bot, cfg,
            f"✉️ <b>Не удалось написать гостю</b> {name}: {_why(exc)}.\n"
            f"<b>Текст, который он должен был получить:</b>\n{text}")
    except Exception as error:
        ev(f"guest talk: undelivered notice failed ({type(error).__name__})")


# How a guest's NON-text message is named in the correspondence. The owner
# cannot see the attachment itself, and the old catch-all «[сообщение]» named
# nothing — a sticker, a location or a file all looked the same (07.12.2026).
# The keys are aiogram's `Message.content_type` values; the fallback inspects
# the object itself for a stand-in without `content_type`.
_BODY_KINDS = {
    "photo": "фото",
    "document": "файл",
    "video": "видео",
    "voice": "голосовое",
    "video_note": "видеокружок",
    "audio": "аудио",
    "sticker": "стикер",
    "animation": "гифка",
    "location": "геолокация",
    "venue": "место",
    "contact": "контакт",
    "poll": "опрос",
    "dice": "кубик",
    "game": "игра",
    "invoice": "счёт",
    "story": "история",
    "paid_media": "платный контент",
    "web_app_data": "данные мини-приложения",
}
_ATTACHMENT_ORDER = tuple(_BODY_KINDS)


def _attachment(message) -> str:
    """The first attachment found on a message (stand-ins, odd types)."""
    for name in _ATTACHMENT_ORDER:
        if getattr(message, name, None) is not None:
            return name
    return ""


def _body(message) -> str:
    """What the guest sent, as one line: the text, or the kind of attachment.

    A bare «[сообщение]» told the owner nothing and left a hole in the log
    (07.12.2026), so every common attachment gets its own word, and an unknown
    one falls back to the content type Telegram itself reports.
    """
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    if text:
        return escape_html(text)
    kind = getattr(message, "content_type", None)
    if not kind or kind in ("text", "caption"):
        kind = _attachment(message)
    label = _BODY_KINDS.get(kind)
    if label:
        return f"[{label}]"
    return f"[{escape_html(str(kind))}]" if kind else "[сообщение]"


async def incoming(ops_channel, cfg, message) -> bool:
    """Copy one message a guest sent to the bot into the correspondence topic."""
    user = getattr(message, "from_user", None)
    chat = getattr(message, "chat", None)
    if user is None or chat is None:
        return False
    if getattr(user, "is_bot", False):
        return False
    if getattr(chat, "type", "") != "private":
        return False  # a chat's own messages are not a guest's DM
    if cfg.is_admin(int(user.id)):
        return False
    return await _mirror(ops_channel, f"← {identity(user)}\n"
                         f"{_body(message)}")


def middleware(ops_channel, cfg):
    """A dispatcher middleware: mirrors first, then lets the handlers work.

    A mirror failure must never cost the guest his answer — the whole point of
    the topic is to watch the dialog, not to gate it.
    """
    async def mirror(handler, event, data):
        try:
            await incoming(ops_channel, cfg, event)
        except Exception as exc:
            ev(f"guest talk: mirror failed ({type(exc).__name__})")
        return await handler(event, data)

    return mirror
