"""Outreach campaign clock, runtime settings and per-process state."""

from __future__ import annotations

import random
import re
from collections import namedtuple
from datetime import datetime, timedelta
from typing import Dict, Optional

import main
from service.log import ev as _log_ev


def facade_attr(name, default):
    """Resolve a public seam on the `service.outreach` facade at call time."""
    import sys
    facade = sys.modules.get("service.outreach")
    if facade is None:
        return default
    return getattr(facade, name, default)


def ev(*args, **kwargs):
    return facade_attr("ev", _log_ev)(*args, **kwargs)


# ── the join queue ───────────────────────────────────────────────────────────

def now_stamp() -> str:
    """The clock every campaign comparison uses: MSK, seconds, no timezone.

    `next_run_at` is compared as text (`next_run_at <= ?`), so every stamp must
    have this exact shape. MSK is the clock of the daily join cap too
    (`quota.day_key`), which keeps one day from straddling two dates.
    """
    return datetime.now(main.MSK).replace(microsecond=0).isoformat()


def due_stamp(hours: float, base: Optional[datetime] = None) -> str:
    """A stamp `hours` ahead of `base` (now by default)."""
    moment = base or datetime.now(main.MSK)
    return (moment + timedelta(hours=float(hours))).replace(
        microsecond=0).isoformat()


def hours_since(stamp: Optional[str]) -> Optional[float]:
    """Hours between `stamp` (MSK, from `now_stamp`) and now, or None."""
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=main.MSK)
    return (datetime.now(main.MSK) - moment).total_seconds() / 3600.0



# The campaign's minimum for a post. One number serves both ends — how big a
# post may be and how much must accumulate before one is worth making: a digest
# goes out only when the window is FULL, i.e. the newest W messages are all
# newer than the previous post (`count_new` asks exactly that question), because
# a 10-message digest of a quiet chat shows nothing while a finished digest is
# what the whole campaign exists to demonstrate. (Before 21.11.2026 the bar was
# HALF the ceiling; the code below has compared against the full window since
# the window became one number — `outreach dispatch skipped … new=93 need=200`
# is that comparison in the log.)
#
# The number comes from the panel («Потолок сообщений (вся кампания)», a hard
# campaign-wide limit) and, while it is not set, from the chat's own `max_messages`
# in the panel — see `window_size`. With the owner's 200 that means: a post
# summarises 200 messages, and a post happens only once 200 new messages have
# arrived since the previous one. Below the bar the round is postponed to the
# next cadence slot and nothing is spent (no tokens: the check is one read). A
# chat busier than the window posts the newest 200 and drops the older new ones
# — they are what the next post's window will not reach back to.
#
# The owner's rule (20.11.2026): «реже, но содержательнее». A third produced
# 83-message digests that read like a chat log; a full window makes the post a
# summary of a real conversation. The cost is a longer wait in quiet chats.
#
# Only a COUNT window gets this rule. A time window cannot grow on its own: a
# chat with 10 messages a day would miss a daily bar of 200 for ever, so a time
# window keeps the plain cadence (docs/chat_select.md).
# The window of one campaign post, used when neither the panel nor the plan
# names a number (owner's rule, 21.11.2026).
DEFAULT_WINDOW = 200

# Telegram names its own pause; both wordings occur (`resolve_username` passes
# Telethon's text, `ensure_membership` builds «flood wait 30s» itself).
_FLOOD_RE = re.compile(r"(?:wait of|flood wait)[^\d]{0,10}(\d+)", re.IGNORECASE)


def flood_seconds(text) -> int:
    """Seconds Telegram asked to wait, or 0 when it did not say."""
    match = _FLOOD_RE.search(str(text or ""))
    return int(match.group(1)) if match else 0


def first_post_pause(outreach_state, cfg) -> float:
    """Hours to wait after a chat is confirmed writable before its first post.

    Not zero on purpose. Posting a digest seconds after joining is a spam
    signal by itself, and a window (2-6 h by default) also gives the summary
    something to read. Both ends may be overridden from the panel.
    """
    low = _seconds(outreach_state, cfg, FIRST_POST_MIN_KEY, "outreach_first_post_min_sec")
    high = _seconds(outreach_state, cfg, FIRST_POST_MAX_KEY, "outreach_first_post_max_sec")
    seconds = low if high <= low else random.uniform(low, high)
    return seconds / 3600.0


# The campaign's RUNTIME switch, flipped from the admin panel («⏸ Рассылка»).
# `BOT_OUTREACH_ENABLED` says whether the feature is installed at all; this says
# whether it is working RIGHT NOW — and it lives in the DB, because the moment a
# campaign has to be stopped is exactly the moment there is no time to edit a
# tracked file and restart the service.
PAUSE_KEY = "outreach_paused"


async def paused(db) -> bool:
    """True when the campaign is switched off from the panel."""
    value = str(await db.get_setting(PAUSE_KEY, "0") or "0").strip().lower()
    return value in ("1", "true", "yes", "on")


async def set_paused(db, value: bool) -> None:
    await db.set_setting(PAUSE_KEY, "1" if value else "0")


# ── settings the operator may change WITHOUT a restart ──────────────────────
# The panel screen «Настройки рассылок» (service/ui.py) writes them to the
# `settings` table, and the campaign re-reads that table on every pass
# (`load_runtime`), so a change applies to the next join or post: no file edit,
# no `systemctl restart`. The files stay the DEFAULTS — BOT_CONFIG.txt for the
# intervals, the plan file for a chat's own `max_messages` — and one tap in the
# panel («вернуть из файла») drops the override.
#
# One entry per setting: the DB key, the Config field holding the file default
# (None = no such field: the plan file carries that value per chat), the unit
# the panel formats (`seconds` / `messages`), and the bounds a value must
# satisfy. The panel renders this tuple, so a new setting needs no screen of its
# own — only two wording entries (`admin.os_<key>_name` / `_help`).
# `edge` says which half of a pair the setting is: the screen puts it into the
# VALUE («от 1 мин» / «до 10 мин») instead of into the name, so the rows stay
# short enough for a Telegram button.
RuntimeSetting = namedtuple("RuntimeSetting",
                            "key attr kind minimum maximum edge")

JOIN_MIN_KEY = "outreach_join_min_sec"
JOIN_MAX_KEY = "outreach_join_max_sec"
FIRST_POST_MIN_KEY = "outreach_first_post_min_sec"
FIRST_POST_MAX_KEY = "outreach_first_post_max_sec"
PLAN_CAP_KEY = "outreach_plan_max_messages"

_DAY_SEC = 24 * 3600
SETTINGS = (
    RuntimeSetting(JOIN_MIN_KEY, "outreach_join_min_sec", "seconds", 0,
                   _DAY_SEC, "min"),
    RuntimeSetting(JOIN_MAX_KEY, "outreach_join_max_sec", "seconds", 0,
                   _DAY_SEC, "max"),
    RuntimeSetting(FIRST_POST_MIN_KEY, "outreach_first_post_min_sec", "seconds",
                   0, 7 * _DAY_SEC, "min"),
    RuntimeSetting(FIRST_POST_MAX_KEY, "outreach_first_post_max_sec", "seconds",
                   0, 7 * _DAY_SEC, "max"),
    RuntimeSetting(PLAN_CAP_KEY, None, "messages", 0, 5000, ""),
)
SETTINGS_BY_KEY = {setting.key: setting for setting in SETTINGS}

# Pairs where one end must not pass the other: a range whose minimum is above
# its maximum is not a range, and `join_pause`/`first_post_pause` would silently
# fall back to the lower end.
SETTING_PAIRS = ((JOIN_MIN_KEY, JOIN_MAX_KEY),
                 (FIRST_POST_MIN_KEY, FIRST_POST_MAX_KEY))

# The overrides in force, parsed. Empty until the first `load_runtime`, so a
# caller that runs before the loop (a test, a tool) simply uses the config.
class CampaignState:
    """Per-process campaign state: runtime overrides, pacing, caches.

    One instance is built by the entry point and handed in explicitly: it
    carries the live pace (`next_join`, `last_leave`, `last_notice`) that must
    survive between ticks, so a fresh object per call would reset the brakes.
    """

    def __init__(self) -> None:
        self.runtime: Dict[str, int] = {}
        self.rescan_fails: Dict[int, int] = {}
        self.last_leave: Dict[str, float] = {}
        self.last_notice: float = 0.0
        self.next_join: Dict[str, float] = {}
        self.last_report_sig: dict = {}
        self.last_manual_sig: dict = {}


# The units a TYPED value may carry, longest first so «мин» wins over «м».
_INPUT_UNITS = (("сек", 1), ("мин", 60), ("час", 3600),
                ("с", 1), ("м", 60), ("ч", 3600))
_INPUT_RE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*([а-яё]*)$")


def parse_setting(setting: RuntimeSetting, raw) -> Optional[int]:
    """A stored value as a whole number inside the setting's bounds, or None.

    None means «not set»: an empty cell (a reset), junk, or a number outside the
    bounds — a bad row in the DB must never change the campaign's behaviour.
    Float text is accepted (`"1.5"` is a typo for minutes, not a crash) and
    rounded down to whole units, because the campaign works in whole seconds.
    """
    if raw is None:
        return None
    text = str(raw).strip().replace(",", ".")
    if not text:
        return None
    try:
        value = int(float(text))
    except (TypeError, ValueError):
        return None
    if value < setting.minimum or value > setting.maximum:
        return None
    return value


def parse_setting_input(setting: RuntimeSetting, raw) -> Optional[int]:
    """A value TYPED by hand: a number with an optional unit.

    `parse_setting` reads what the DATABASE holds and stays strict. This reads
    what a human types, and the two differ in the unit: the screen shows
    «5 мин» and the stored number is seconds, so a bare 5 — meaning minutes to
    whoever read the row above — used to become 5 seconds and trip the
    min/max check. A bare number is STILL seconds (silently reading 90 as 90
    minutes would be a far worse mistake than an error), and the suffix removes
    the doubt: «5 мин», «2 ч», «90 с».
    """
    if raw is None:
        return None
    text = str(raw).strip().lower().rstrip(".!;").replace(",", ".")
    if not text:
        return None
    if setting.kind != "seconds":
        return parse_setting(setting, text)
    match = _INPUT_RE.match(text)
    if not match:
        return None
    factor = 1
    suffix = match.group(2)
    if suffix:
        factor = next((mult for unit, mult in _INPUT_UNITS
                       if suffix.startswith(unit)), None)
        if factor is None:
            return None
    return parse_setting(setting, int(float(match.group(1)) * factor))


async def load_runtime(outreach_state, db) -> int:
    """Re-reads the panel's overrides; returns how many are in force.

    Called once per campaign pass, so a saved value applies to the next tick.
    Never raises: an unreadable row keeps the previous overrides, which is
    strictly better than a campaign that stops over a settings glitch.
    """
    fresh: Dict[str, int] = {}
    for setting in SETTINGS:
        try:
            raw = await db.get_setting(setting.key)
        except Exception as exc:
            ev(f"outreach runtime read failed key={setting.key}: "
               f"{type(exc).__name__}")
            return len(outreach_state.runtime)
        value = parse_setting(setting, raw)
        if value is not None:
            fresh[setting.key] = value
    outreach_state.runtime.clear()
    outreach_state.runtime.update(fresh)
    return len(fresh)


def runtime_setting(outreach_state, key: str) -> Optional[int]:
    """The override in force for `key`, or None when the file's value is used."""
    return outreach_state.runtime.get(key)


def _seconds(outreach_state, cfg, key: str, attr: str) -> float:
    """Seconds in force for a duration setting: the override, else the config."""
    value = outreach_state.runtime.get(key)
    if value is None:
        value = getattr(cfg, attr, 0)
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def plan_cap_default(outreach_state) -> Optional[int]:
    """The panel's campaign-wide ceiling, or None when it is not set."""
    return outreach_state.runtime.get(PLAN_CAP_KEY)


def window_size(outreach_state, target) -> int:
    """The window of ONE campaign post — and the bar for making it.

    One number, three jobs (owner's rule, 21.11.2026): the size of a digest, the
    amount that must accumulate since the previous post, and the size of the
    FIRST digest. The old 7-day showcase window was wrong in both directions —
    a quiet chat showed 30 messages, a loud one thousands.

    The panel's value governs the whole campaign («the file cannot raise it»); a
    chat's `max_messages` in the plan is the fallback while the panel is empty;
    nothing anywhere means `DEFAULT_WINDOW`. A negative or zero plan value is
    read as «unset», never as «no window»: a post must have a size.
    """
    ceiling = outreach_state.runtime.get(PLAN_CAP_KEY)
    if ceiling:
        return int(ceiling)
    try:
        planned = int(target["max_messages"] or 0)
    except (TypeError, ValueError):
        planned = 0
    return planned if planned > 0 else DEFAULT_WINDOW


def check_hours(cfg) -> float:
    """How often a due target is looked at (BOT_OUTREACH_CHECK_SEC, 2 h).

    The counter read is one request and no tokens, so a chat is checked often
    enough to post soon after its window fills; the plan's `interval_hours`
    stays the MINIMUM gap between two posts, which is what keeps a chat from
    being posted into on every check.
    """
    return max(0.1, float(getattr(cfg, "outreach_check_sec", 7200) or 7200)
               / 3600.0)
