"""A summary asked for by MENTIONING the bot in someone else's chat.

Telegram's Guest Mode (Bot API 10.0, May 2026) turns a mention of a bot into a
separate `guest_message` update: it carries the chat, the forum topic and the
person who wrote it, and lets the bot answer ONCE in that chat
(`answerGuestQuery`) — although the bot is not a member there. A slash command
cannot be used for this: commands are delivered to members only, and this bot is
deliberately not added to the chats it summarizes (the owner of a chat decides
who joins it).

So the grammar here is a mention plus a shortspoken period:

    саммари @ChatSummariBot 200      the newest 200 messages
    200 @ChatSummariBot              the same, shorter: period before the mention
    2d @ChatSummariBot               the last two days
    200+ @ChatSummariBot             …and publish the digest back into the chat
    саммари @ChatSummariBot sum200   the same; `sum` is optional and ignored

The mention must NOT be the first word: a message that starts with a bot's
@username is taken by Telegram as an INLINE query (the panel of ready digests),
and an inline query never reaches this module.

Pure: no Telegram, no database. The caller turns `code` into the same parsed
period the buttons use (`main.parse_chat_command_args("sum " + code)`).
"""

from __future__ import annotations

import re
from typing import Optional

# A topic read looks at the newest 500 messages (main.TOPIC_READ_LIMIT), so a
# bigger count is a mistake rather than ambition.
MAX_MESSAGES = 500
MAX_DAYS = 30
MAX_HOURS = 720

_DAYS = re.compile(r"^(\d{1,2})d$")
_HOURS = re.compile(r"^(\d{1,3})h$")
_COUNT = re.compile(r"^(\d{1,4})$")


def _read_code(tokens, position):
    """`{'code', 'publish'}` from the token at `position` (with `sum` skipped)."""
    if position is None or position < 0 or position >= len(tokens):
        return None
    token = tokens[position].lower()
    if token == "sum":
        position += 1
        if position >= len(tokens):
            return None
        token = tokens[position].lower()
    elif token.startswith("sum") and len(token) > 3:
        token = token[3:]
    publish = token.endswith("+")
    if publish:
        token = token[:-1]
    if not token:
        return None
    match = _DAYS.match(token)
    if match:
        days = int(match.group(1))
        return ({"code": f"{days}d", "publish": publish}
                if 1 <= days <= MAX_DAYS else None)
    match = _HOURS.match(token)
    if match:
        hours = int(match.group(1))
        return ({"code": f"{hours}h", "publish": publish}
                if 1 <= hours <= MAX_HOURS else None)
    match = _COUNT.match(token)
    if match:
        count = int(match.group(1))
        return ({"code": str(count), "publish": publish}
                if 1 <= count <= MAX_MESSAGES else None)
    return None


def parse_query(text: str, bot_username: str = "") -> Optional[dict]:
    """`{'code': '200', 'publish': bool}` from a mention's text, else None.

    The mention may sit ANYWHERE in the message and is found by our own
    @username: Telegram opens inline mode when a message STARTS with a bot's
    username, so the working mention is not the first word. The period is read
    from the token right AFTER the mention and, failing that, from the token
    right BEFORE it — so both `саммари @ChatSummariBot 20` and the shorter
    `20 @ChatSummariBot` mean the same. A reply to the bot's own message carries
    no mention at all: then the first token that is not somebody's @username.

    An unknown word is None — a request we do not understand is answered with
    the grammar, never guessed, because a wrong guess spends the caller's
    messages.
    """
    tokens = str(text or "").split()
    if not tokens:
        return None
    index = None
    username = "@" + str(bot_username or "").strip().lstrip("@").lower()
    if len(username) > 1:
        for position, token in enumerate(tokens):
            if token.lower() == username:
                index = position
                break
    if index is not None:
        return (_read_code(tokens, index + 1)
                or _read_code(tokens, index - 1))
    for position, token in enumerate(tokens):
        if not token.startswith("@"):
            return _read_code(tokens, position)
    return None
