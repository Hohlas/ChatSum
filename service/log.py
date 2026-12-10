"""Concise event lines for the bot service runtime.

One short line per user action / lifecycle event on stdout, same style as
the core `main.py` prints. Differs from the day-boundary invariant: log
timestamps are display-only, they do not feed any logic.

Never logs secrets (tokens, session strings), never logs message text —
usernames, chat titles/row ids, period codes and outcomes only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

_MSK = timezone(timedelta(hours=3))  # display-only clock, same as main.MSK


def ev(message: str) -> None:
    """Prints one timestamped event line (flush=True: visible immediately)."""
    timestamp = datetime.now(_MSK).strftime("%H:%M:%S")
    print(f"[{timestamp}] {message}", flush=True)
