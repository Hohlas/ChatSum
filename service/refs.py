"""Parsing and normalization of chat references (pure, no IO).

Two kinds of reference are recognized:
    - public chats by username: @name, name, t.me/name, https://t.me/name
    - private chats by invite link: t.me/+hash, t.me/joinchat/hash

`parse_chat_ref` returns a `ChatRef(kind, value)`; `normalize_chat_ref`
keeps the old username-only contract (invite links -> None) for callers that
must not follow invites.
"""

from __future__ import annotations

import re
from collections import namedtuple
from typing import Optional

# kind: 'username' (value = bare lower-case name) | 'invite' (value = hash)
ChatRef = namedtuple("ChatRef", "kind value")

# Telegram usernames: 5..32 chars, start with a letter, letters/digits/underscore.
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")

_HOST_PREFIXES = ("https://", "http://")
_PATH_PREFIXES = ("t.me/", "www.t.me/", "telegram.me/", "www.telegram.me/")


def normalize_chat_ref(text: Optional[str]) -> Optional[str]:
    """Normalizes a chat reference to a bare lower-case username, or None.

    None means: not a public @username reference (junk, invite link, path).
    """
    if not text:
        return None
    value = text.strip()
    if not value:
        return None

    lowered = value.lower()
    for prefix in _HOST_PREFIXES:
        if lowered.startswith(prefix):
            value = value[len(prefix):]
            break

    lowered = value.lower()
    for prefix in _PATH_PREFIXES:
        if lowered.startswith(prefix):
            value = value[len(prefix):]
            break

    value = value.strip().strip("/")
    if value.startswith("@"):
        value = value[1:]
    value = value.strip()
    if not value:
        return None

    # Invite links and any multi-segment path are out of scope in stage 1.
    if value.startswith("+") or "/" in value:
        return None
    if value.lower().startswith("joinchat"):
        return None

    if not USERNAME_RE.match(value):
        return None
    return value.lower()


# A private invite link inside free text. Public `t.me/name` and `@username`
# are deliberately excluded: they occur in ordinary speech and must not add a
# chat on their own.
INVITE_IN_TEXT_RE = re.compile(
    r"(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/)"
    r"(?:\+|joinchat/)[A-Za-z0-9_-]{4,}",
    re.IGNORECASE,
)


def find_invite_link(text: Optional[str]) -> Optional[str]:
    """The first private invite link inside free text, or None.

    Only `t.me/+hash` and `t.me/joinchat/hash` count, possibly inside a longer
    message. A public `t.me/name` or an `@username` is not an invite and is
    ignored, so a mention or a forwarded public link never connects a chat.
    """
    if not text:
        return None
    match = INVITE_IN_TEXT_RE.search(text)
    return match.group(0) if match else None


# Any t.me / telegram.me address, usable as a chat reference or not. A message
# that carries one and still cannot be read as a reference (a link to a single
# message, `t.me/c/…/…`) deserves an answer rather than silence.
CHAT_ADDRESS_IN_TEXT_RE = re.compile(
    r"(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/)", re.IGNORECASE)


def looks_like_chat_link(text: Optional[str]) -> bool:
    """True when the text carries a t.me address, usable or not."""
    return bool(text and CHAT_ADDRESS_IN_TEXT_RE.search(text))


def parse_chat_ref(text: Optional[str]) -> Optional[ChatRef]:
    """Classify a chat reference into a username or an invite hash.

    Returns ChatRef('username', name) | ChatRef('invite', hash), or None for
    junk / unknown paths. `name` is lower-cased; `hash` is kept verbatim.
    """
    if not text:
        return None
    value = text.strip()
    if not value:
        return None

    lowered = value.lower()
    for prefix in _HOST_PREFIXES:
        if lowered.startswith(prefix):
            value = value[len(prefix):]
            break

    lowered = value.lower()
    for prefix in _PATH_PREFIXES:
        if lowered.startswith(prefix):
            value = value[len(prefix):]
            break

    value = value.strip().strip("/")
    if not value:
        return None

    if value.lower().startswith("joinchat/"):
        invite_hash = value[len("joinchat/"):].strip("/")
        return ChatRef("invite", invite_hash) if invite_hash else None
    if value.startswith("+"):
        invite_hash = value[1:].strip("/")
        return ChatRef("invite", invite_hash) if invite_hash else None
    if "/" in value:
        return None
    if value.startswith("@"):
        value = value[1:]
    value = value.strip()
    if not USERNAME_RE.match(value):
        return None
    return ChatRef("username", value.lower())
