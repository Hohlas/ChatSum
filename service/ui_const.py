"""Shared UI constants (from `service.ui`, step 5).

Values used by more than one UI module: the fixed periods and custom units,
the delivery choices, help sections and the reply-keyboard switch. Re-exported
by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations


MENU_AS_REPLY_KEYBOARD = False

FIXED_PERIODS = ("12h", "1d")

CUSTOM_UNITS = [("h", "custom.unit_h"), ("d", "custom.unit_d"),
                ("count", "custom.unit_count")]

DELIVERY_CHOICES = [
    ("rich", "format.rich_label", "format.rich_hint"),
    ("telegraph", "format.telegraph_label", "format.telegraph_hint"),
    ("html", "format.html_label", "format.html_hint"),
    ("md", "format.md_label", "format.md_hint"),
]

HELP_SECTIONS = ("addchat", "chatmenu", "topic", "format", "schedule", "priority",
                 "limits", "share", "mention", "rag", "contact")

HISTORY_PAGE = 6
RECENT_LIMIT = 10

# Admin-panel list sizes and the grant amounts (from `service.ui`, step 5).
ADMIN_PAGE_USERS = 8
ADMIN_PAGE_EVENTS = 12

# How many trail lines the user card shows (newest screens are appended after;
# the counter line says how many were left out).
ADMIN_NAV_ROWS = 10

# Message-quota grant amounts offered by the admin panel (multiples of the
# default messages-per-publication so publications stay whole).
GRANT_CHOICES = (100, 200, 500, 1000)

# The ceiling of a typed grant («✏️ Своя сумма»). Not a product limit — a typo
# guard: 100 000 messages is already a year of a busy chat, and a stray extra
# zero must be refused rather than credited.
GRANT_CUSTOM_MAX = 100000

# Longest Telegram flood pause a startup is allowed to sit through for the
# profile (see `ui_profile.setup_profile`). Telegram answers a profile change
# with pauses measured in hours (29.11.2026: 72348 s), and in the old start
# order that sleep held the whole service before polling — the bot answered
# nothing at all. A pause longer than this is logged and left for the next
# start instead.
PROFILE_MAX_WAIT = 300.0

# The period a chat offers as ready to run (the «▶️» button): the user's own
# last custom period, and DEFAULT_PERIOD while there is none. A chat that was
# just added must not open with an empty slot — one tap gives a summary, and 200
# messages is a size that shows what the service does. The number is a starting
# value only: it is never stored, so the user's own choice always wins.
DEFAULT_PERIOD = "200"
