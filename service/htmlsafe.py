"""HTML safety for messages the bots send.

The UI bot sends with `parse_mode=HTML` (`DefaultBotProperties` in
`bot_service.py`), so two things must hold:

1. Foreign data (a chat title, a user's display name, a filter value typed by
   hand) is escaped before it goes into a template — see `escape_html`.
2. If the markup is still broken, the message is re-sent without it — see
   `SafeBot`.

Why this matters: a message Telegram cannot parse is NOT delivered
"unformatted", it is not delivered at all. A quota-exhausted guest once got no
reply whatsoever, and the only trace was one line in the log
("can't parse entities: Unsupported start tag"), so the bot looked dead.

Escaped text goes into message BODIES only. Button labels are not parsed by
Telegram (no `parse_mode` for keyboards), so escaping there would show
`&lt;` literally: pass raw text to `InlineKeyboardButton`/`KeyboardButton`.
"""

from __future__ import annotations

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import TelegramMethod

from service.log import ev


def escape_html(value) -> str:
    """Foreign data -> text that cannot be mistaken for markup.

    Escapes exactly the three characters Telegram's parser reacts to inside a
    message body (& < >). Quotes are left alone: they matter in attributes, and
    no template here builds an attribute from foreign data.
    """
    return (str(value).replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def plain_copy(method: TelegramMethod, exc: Exception) -> TelegramMethod | None:
    """The same call with the markup switched off, or None if that is not it.

    None means "let the error through": either the refusal is not about markup,
    or the method carries no `parse_mode` to drop. The check is deliberately
    narrow — a broad retry would resend messages Telegram rejected for a real
    reason (a banned bot, a bad chat id).
    """
    if "can't parse entities" not in str(exc):
        return None
    fields = getattr(method, "model_fields", None) or {}
    if "parse_mode" not in fields or getattr(method, "parse_mode", None) is None:
        return None
    return method.model_copy(update={"parse_mode": None})


class SafeBot(Bot):
    """`Bot` that re-sends a message without markup instead of losing it.

    Delivery beats formatting: a raw `<b>` on the screen is a cosmetic defect,
    while a rejected message means the user sees nothing at all. The fallback
    is journaled (the method name only — never the text: `service/log.py` keeps
    message text out of the log) so the wording behind it can be fixed.
    """

    async def __call__(self, method, request_timeout=None):
        try:
            return await super().__call__(method, request_timeout)
        except TelegramBadRequest as exc:
            plain = plain_copy(method, exc)
            if plain is None:
                raise
            ev(f"html fallback: {type(method).__name__} re-sent without markup")
            return await super().__call__(plain, request_timeout)