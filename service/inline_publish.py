"""Hand-off table for the reserve publication route: the bot's inline result.

Why it exists: a reader account cannot compose a rich message itself — Telegram
gives that editor to Premium accounts. It CAN deliver one that OUR bot composed:
an inline result goes out as the account's own message, with a small «via @bot»
mark and no «Forwarded from» header (`docs/AlgDescription.md`, «В чат от себя»).

Both ends live in one process (`bot_service.py`): the runner stores the exact
text it would have posted, the bot's inline handler (`service/ui.py`,
`on_inline_query`) serves that text back to the one account that asked for it,
and the runner sends the result into the chat (`engine.send_inline`).

Why a table and not a stored snapshot: the text is composed for THIS post — the
greeting by the chat's own clock, the owner's line typed for this publication —
and it must not outlive the attempt or survive a restart. A token is random
(urlsafe, 128 bits), single-use and short-lived: the text is never served to
another user, and a query from anyone else gets nothing at all.

The route is OFF by default (`BOT_PUBLISH_INLINE`); it is a reserve, not the
normal path.
"""

from __future__ import annotations

import secrets
import time
from typing import Optional

# The query string the publishing account sends to the bot. The prefix makes it
# impossible to confuse with a share query (a chat name typed by a guest).
QUERY_PREFIX = "pub~"

# How long a prepared text may wait for the account's query. A publication makes
# the round trip in a second or two; the margin is for a loaded bot.
TTL_SEC = 120.0

# At most this many texts are waiting at once (one publication per chat, but
# several chats may publish in parallel). A burst above it drops the oldest.
MAX_PENDING = 8


class InlineCache:
    """The hand-off table; one instance is built by the entry point.

    Both ends share it (see the module docstring): the runner stores the text
    it would have posted, the bot's inline handler serves it back. It is passed
    in, never kept in a module-level dict, so a caller holds the one object it
    depends on.
    """

    def __init__(self) -> None:
        # token -> (deadline, telegram user id of the publishing account, html,
        # title)
        self._pending: dict = {}

    def _sweep(self, now: float) -> None:
        """Forgets expired texts: a publication that never came must not linger."""
        for token, (deadline, *_rest) in list(self._pending.items()):
            if deadline <= now:
                self._pending.pop(token, None)

    def prepare(self, user_id: int, html: str, title: str = "") -> str:
        """Stores one publication text and returns the token that serves it."""
        now = time.monotonic()
        self._sweep(now)
        while len(self._pending) >= MAX_PENDING:
            self._pending.pop(next(iter(self._pending)), None)
        token = QUERY_PREFIX + secrets.token_urlsafe(16)
        self._pending[token] = (now + TTL_SEC, int(user_id or 0), html or "",
                                str(title or ""))
        return token

    def peek(self, token: str, user_id: int) -> Optional[dict]:
        """`{"html", "title"}` for the account that prepared it, else None.

        Read-only on purpose: the bot may answer the same query twice (a client
        retry), and a second answer of the same text is harmless, while a consumed
        token would leave the first answer as the only chance.
        """
        entry = self._pending.get(token)
        if not entry:
            return None
        deadline, owner, html, title = entry
        if deadline <= time.monotonic():
            self._pending.pop(token, None)
            return None
        if owner and int(user_id or 0) != owner:
            # Not the account the text was prepared for: no text, no trace.
            return None
        return {"html": html, "title": title}

    def drop(self, token: str) -> None:
        """Forgets a token: called by the runner once the attempt is over."""
        if token:
            self._pending.pop(token, None)

    def pending_count(self) -> int:
        """How many texts wait right now (log line / tests)."""
        return len(self._pending)
