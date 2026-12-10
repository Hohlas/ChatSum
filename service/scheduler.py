"""Per-user schedules: one CronTrigger per DB row, one scheduler per process.

Every schedule row is (owner, chat, HH:MM MSK, limit). At fire time the job
routes through the owner's reader account and model slot, delivers to the
owner's DM and counts against the owner's daily quota — all via
service.runner.run_for_owner, the same path as interactive summaries.

Failure handling: log + one DM notice; no tight retry
loop. Each row fires once a day by the clock; if the process is down at fire
time the slot is silently missed (misfire grace of one minute; the same
weakness the old userbot had, documented by decision).
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Optional

import main
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from service import runner
from service.log import ev

# UTC+3, no DST since 2014 — the same clock as main.MSK.
SCHEDULE_TZ = "Europe/Moscow"

# The `schedules.period` value meaning «the window from the last publication»,
# not a fixed one. Resolved at fire time (`_since_window`) to `Nh` — or to a
# plain message count when nothing was ever published. The digest covers what
# the chat has not seen yet; its only bound is the message ceiling, so content
# is never dropped for being old (owner's decision, 01.12.2026: the 7-day cap
# silently cut the oldest days of a long silence).
SINCE_PERIOD = "since"

# The first digest of a chat with no anchor yet (nothing was ever published or
# summarized): the newest messages only, the size of one ordinary digest.
SINCE_FIRST_MESSAGES = 250

# A fire that finds the owner's previous run still going waits for the slot
# instead of being dropped (two schedules in the same minute). The wait is
# stepped and bounded: a run stuck for longer than the limit is an anomaly, and
# the fire is then journaled as skipped.
SCHEDULE_WAIT_STEP = 5.0        # seconds between checks
SCHEDULE_WAIT_LIMIT = 1800.0    # half an hour — longer than a normal run

def parse_hhmm(raw: str) -> Optional[str]:
    """'9:7', '9.07', '07-15', '7 15', '0715' -> 'HH:MM'; junk -> None. Pure.

    Separators are whatever people actually type between the hours and the
    minutes: a colon, a dot, a dash, a comma, a slash, a backslash, «ч»/«h» or
    a space (owner's request, 25.11.2026). A bare three- or four-digit «715» /
    «0715» is read as HHMM too — that is how a numeric keypad answers a time
    prompt. Two digits alone stay ambiguous and are refused.
    """
    text = str(raw or "").strip().lower()
    if not text:
        return None
    if text.isdigit() and len(text) in (3, 4):
        hour, minute = int(text[:-2]), int(text[-2:])
    else:
        parts = [part for part in
                 re.split(r"[\s.,;:/\\|\-чh]+", text) if part]
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            return None
        hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


# The unit is optional on BOTH sides of a range, because the core accepts all
# of these: `600-800` (messages), `1-3`, `1h-3h`, `2d-3d`. The trailing `[hd]`
# used to be required, which quietly rejected the message ranges this UI itself
# offers (`build_custom_period(..., 'count')` and the «▶️ последнее» button):
# the row was stored, and `schedule _fire` then skipped it forever with only a
# log line. A bare `\d+` still passes on its own, so `50`, `3h`, `1d` are
# unaffected.
_SCHEDULE_LIMIT_TOKEN_RE = re.compile(
    r"^(?:\d+|\d+\.?\d*h|\d+d|\d+\.?\d*h?-\d+\.?\d*h|\d+-\d+h|\d+[hd]?-\d+[hd]?)$",
    re.IGNORECASE)


def parse_limit(raw: str):
    """Slot limit ('10' | '1d' | '1d+' | '3h' | '2d-3d' | '600-800') -> period dict.

    Uses the core's sum parser, but the token itself must match the core's
    period grammar — the parser otherwise turns junk into a silent 24h
    default, and a stored schedule row must never lie. The '+'-suffix
    (post back to the source chat) is accepted but post_to_source stays False
    in the service. None = not a valid limit.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    clean, _plus, _minus = main._parse_suffixes(text)
    if not _SCHEDULE_LIMIT_TOKEN_RE.match(clean):
        return None
    parsed = main.parse_chat_command_args("sum " + clean)
    if parsed is None:
        return None
    return parsed


# ISO weekday numbers as stored in `schedules.days` (1 = Monday … 7 = Sunday)
# and the names the cron trigger expects.
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def parse_days(raw) -> list:
    """'1,3,5' -> [1, 3, 5]; junk dropped, duplicates removed, sorted.

    ISO numbering (1 = Monday … 7 = Sunday). An empty or unreadable value is an
    empty list, which means EVERY day: the add screen never stores an empty
    selection, so the value can only come from a hand-edited DB or an older
    row — and «fires daily» is the safer reading than «never fires».
    """
    days: set = set()
    for token in str(raw or "").replace(" ", "").split(","):
        if not token.isdigit():
            continue
        number = int(token)
        if 1 <= number <= 7:
            days.add(number)
    return sorted(days)


def days_cron(raw) -> Optional[str]:
    """'1,3' -> 'mon,wed'; None (no day filter) for a full or empty selection.

    Names, not numbers: APScheduler numbers weekdays from Monday while Vixie
    cron numbers them from Sunday, and that difference silently moves a digest
    to the wrong day.
    """
    days = parse_days(raw)
    if not days or len(days) == len(WEEKDAY_NAMES):
        return None
    return ",".join(WEEKDAY_NAMES[number - 1] for number in days)


class ScheduleRunner:
    """Owns the APScheduler instance and the schedule tables."""

    def __init__(self, core, ops_channel, cfg, db, bot, readers,
                 publish_cache, alert_service, runner_state, inline_cache):
        self.core = core
        self.ops_channel = ops_channel
        self.cfg = cfg
        self.db = db
        self.bot = bot
        self.readers = readers
        # The publication-health cache is created by the entry point and shared
        # with the interactive path: one «reset» must clear one cache.
        self.publish_cache = publish_cache
        # The inline hand-off table is the process-wide one: the runner stores
        # the text it would post, the bot's inline handler serves it back.
        self.inline_cache = inline_cache
        # The alert service is the process-wide one: the anti-noise state must
        # be shared with the interactive path, not rebuilt per fire.
        self.alert_service = alert_service
        # The runner state is the process-wide one too: the scheduler waits on
        # `active_summaries`, the same slots the interactive run claims.
        self.runner_state = runner_state
        # One lock per owner: two fires of the same owner queue behind each
        # other, so the second one does not slip into the moment the first
        # releases the slot. It lives on this object (one per process) rather
        # than in a module-level dict.
        self._owner_locks: dict = {}
        self.scheduler = AsyncIOScheduler(timezone=SCHEDULE_TZ)
        self._started = False

    def _owner_lock(self, owner_id: int) -> asyncio.Lock:
        lock = self._owner_locks.get(owner_id)
        if lock is None:
            lock = self._owner_locks[owner_id] = asyncio.Lock()
        return lock

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def start(self) -> None:
        self.scheduler.start()
        self._started = True
        await self.reload()
        enabled = len(await self.db.list_enabled_schedules())
        ev(f"scheduler started, schedules={enabled} tz={SCHEDULE_TZ}")

    async def stop(self) -> None:
        """Stops the scheduler.

        APScheduler 3.11 defers the real shutdown to the event loop
        (`run_in_event_loop` -> `call_soon_threadsafe`), so `running` stays
        True right after `shutdown()`; yield a few loop turns so the call
        actually happens before the process goes away.
        """
        if not self._started:
            return
        self._started = False
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            return
        for _ in range(10):
            if not self.scheduler.running:
                return
            try:
                await asyncio.sleep(0)
            except BaseException:
                # Shutdown is already requested; if the loop is being torn
                # down (Ctrl-C / cancellation) there is nothing else to do.
                return

    # ── jobs ──────────────────────────────────────────────────────────────
    async def reload(self) -> None:
        """Re-register all jobs from the DB (called after add/remove)."""
        rows = await self.db.list_enabled_schedules()
        wanted = {f"sched:{row['id']}" for row in rows}
        for job in list(self.scheduler.get_jobs()):
            if job.id.startswith("sched:") and job.id not in wanted:
                job.remove()
        for row in rows:
            hhmm = str(row["hhmm"] or "").strip()
            if len(hhmm) < 5:
                # No time: the row lives by its message threshold, and the
                # counting pass (`count_check`) is what fires it.
                continue
            hour, minute = int(hhmm[:2]), int(hhmm[3:5])
            self.scheduler.add_job(
                self._fire, CronTrigger(hour=hour, minute=minute,
                                        day_of_week=days_cron(row["days"]),
                                        timezone=SCHEDULE_TZ),
                args=[dict(row)], id=f"sched:{row['id']}",
                replace_existing=True,
                # Misfire grace from the config (BOT_SCHEDULE_MISFIRE_GRACE_SEC):
                # a run a restart missed is carried out when the service is back
                # within the grace, instead of being dropped. Was hardcoded to
                # 60s, which a restart (shutdown drain up to
                # BOT_SHUTDOWN_GRACE_SEC + start-up) routinely exceeds.
                misfire_grace_time=self.cfg.schedule_misfire_grace_sec)
        ev(f"scheduler reload: {len(rows)} row(s)")

    async def _fire(self, row: dict, condition_checked: bool = False) -> None:
        owner_id = int(row["owner_id"])
        chat_id = int(row["chat_id"])
        max_messages = None
        period_text = str(row["period"] or "").strip()
        if period_text.lower() == SINCE_PERIOD:
            period_text, max_messages = await self._since_window(owner_id,
                                                                 chat_id)
        try:
            parsed = parse_limit(period_text)
        except Exception as exc:
            ev(f"schedule parse failed row={row['id']} "
               f"period={period_text!r} ({type(exc).__name__})")
            parsed = None
        if parsed is None:
            ev(f"schedule skip row={row['id']} period={period_text!r}")
            return
        # «Не делать саммари, если с прошлой публикации меньше N сообщений»:
        # checked before the owner's slot is taken — a quiet chat must not make
        # a busy owner wait for a run that will not happen. The counting pass
        # has already made this decision for a threshold-only row: a second
        # history read there would be a request with no new information.
        if not condition_checked and not await self._enough_new(row):
            return
        # Two schedules of one owner can fire in the same minute, and the
        # per-user guard in `runner` refuses the second run while the first is
        # going. For a scheduled run that would mean a summary that silently
        # never happened: scheduled refusals are not announced to the owner
        # (`runner._tell_user` keeps them quiet) — the journal would be the only
        # trace. So the scheduler waits its turn: the owner's chats are
        # summarised one after another, just later. The per-owner lock also
        # settles the race between two fires that wake up at the same moment.
        async with self._owner_lock(owner_id):
            if not await self._wait_for_owner(owner_id, row):
                return
            ev(f"schedule fire row={row['id']} user={owner_id} chat_id={chat_id} "
               f"hhmm={row['hhmm']} period={row['period']}")
            # A forum chat is summarized from its own topic, exactly as a manual
            # run does: the topic lives on the chats row, so a scheduled digest
            # and a pressed button read the same thread (22.11.2026).
            topic_id, topic_title = await self.db.get_chat_topic(owner_id, chat_id)
            await runner.run_for_owner(self.core, self.ops_channel,
                                       self.alert_service, self.runner_state, self.cfg,
                                       self.db, self.bot, self.readers, owner_id,
                                       chat_id, parsed,
                                       origin="schedule",
                                       forum_topic_id=topic_id,
                                       forum_topic_title=topic_title,
                                       max_messages=max_messages,
                                       publish_cache=self.publish_cache,
                                       inline_cache=self.inline_cache)

    async def _enough_new(self, row: dict) -> bool:
        """The row's own «few new messages» condition, decided for free.

        The bar (`min_messages`) is measured since the chat's last digest —
        `summaries.created_at`, whatever made it: this schedule, the «Саммари»
        button or the campaign. That is what the chat itself last saw, so «с
        прошлой публикации» is read literally.

        One history read and no tokens: `count_new` looks at the newest `need`
        messages, which is enough to answer «fewer than need?» — if all of them
        are newer, the bar is met; if the count comes back short, it is not.

        «Unknown» lets the run go. No previous digest (nothing to measure
        against), no reader for the owner, a failed read, or a nonsense value in
        the column all mean «cannot tell» — and a bar we cannot measure must
        never silence a schedule.
        """
        need = int(row.get("min_messages") or 0)
        if need <= 0:
            return True
        owner_id = int(row["owner_id"])
        chat_id = int(row["chat_id"])
        # Imported here, not at module level: service.outreach itself takes
        # `parse_limit` from this module, so a top-level import would be a
        # cycle. Nothing else in the scheduler needs the campaign.
        from service import engine, outreach
        reader = (self.readers or {}).get(engine.reader_key(self.cfg, owner_id))
        if reader is None:
            return True
        anchor = await self._anchor(owner_id, chat_id)
        if anchor is None:
            ev(f"schedule condition row={row['id']} chat_id={chat_id} "
               f"no previous digest — non-stop")
            return True
        recent = await outreach.count_new(reader, chat_id, need, anchor,
                                         topic_id=(await self.db.get_chat_topic(
                                             owner_id, chat_id))[0])
        if recent is None or recent >= need:
            return True
        ev(f"schedule skipped row={row['id']} user={owner_id} chat_id={chat_id} "
           f"reason=few_new new={recent} need={need}")
        try:
            await self.db.log_event(
                owner_id, "schedule_skipped",
                f"chat_id={chat_id} new={recent} need={need}")
        except Exception as exc:  # the journal must not stop the scheduler
            ev(f"schedule journal failed row={row['id']}: {type(exc).__name__}")
        return False


    async def _anchor(self, owner_id: int, chat_id: int):
        """What the chat last SAW: the last publication, else the last digest.

        Not simply the newest summary: a digest read by the owner alone never
        reached the chat, and counting from it made «since the last
        publication» skip exactly the material the chat had missed. Found live
        on 25.11.2026: two manual summaries shifted the anchor of «Startech
        Сообщество» and swallowed four days of the campaign's own rule.
        """
        stamp = await self.db.last_publication_ts(owner_id, chat_id)
        if stamp:
            return stamp
        last = await self.db.get_latest_summary(owner_id, chat_id)
        return last["created_at"] if last is not None else None

    async def _since_window(self, owner_id: int, chat_id: int) -> tuple:
        """`(period, max_messages)` of the «since the last publication» window.

        The window is not a stored value: it is resolved HERE, at fire time, as
        the time since the chat last SAW a digest — however long that was. It is
        not capped by days (owner's decision, 01.12.2026): a chat that saw
        nothing for ten days still has all ten days to cover, and a day-based
        ceiling silently dropped the oldest of them. The only bound is the
        message ceiling, because the size of the window is chosen by the chat,
        not by the owner.

        With no anchor at all (nothing was ever published or summarized) there
        is no start to measure hours from, so the period is a plain count: the
        newest `SINCE_FIRST_MESSAGES` messages.
        """
        from datetime import datetime, timezone

        ceiling = int(getattr(self.cfg, "schedule_since_max_messages", 250) or 0)
        anchor = await self._anchor(owner_id, chat_id)
        if not anchor:
            return str(SINCE_FIRST_MESSAGES), None
        try:
            moment = datetime.fromisoformat(str(anchor))
        except (TypeError, ValueError):
            return str(SINCE_FIRST_MESSAGES), None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        hours = (datetime.now(timezone.utc) - moment).total_seconds() / 3600.0
        return f"{max(1, int(round(hours)))}h", (ceiling or None)

    def _day_allowed(self, row) -> bool:
        """May a threshold-only row fire today? Its weekdays still rule."""
        days = parse_days(row.get("days") if isinstance(row, dict)
                          else row["days"])
        if not days:
            return True
        from datetime import datetime

        from main import MSK

        return datetime.now(MSK).isoweekday() in days

    async def count_check(self) -> dict:
        """One pass of the frequent check: «no time, by threshold» rows.

        This is what makes a schedule without a time work: the row is fired by
        the count of new messages, not by a clock. One pass takes at most
        `BOT_SCHEDULE_CHECK_PER_PASS` rows, the least recently checked first, so
        a hundred users with ten schedules each cannot turn into a burst of
        history reads: the pass bounds the load, and a row waits its turn
        instead of everybody checking everybody every minute.

        A row whose day is not marked in its weekdays is stamped and skipped:
        without the stamp it would sit at the head of the queue for ever.
        """
        cap = max(1, int(getattr(self.cfg, "schedule_count_per_pass", 5) or 1))
        rows = await self.db.list_threshold_schedules(limit=cap)
        fired = checked = 0
        for row in rows:
            await self.db.mark_schedule_counted(int(row["id"]))
            if not self._day_allowed(row):
                continue
            owner_id = int(row["owner_id"])
            chat_id = int(row["chat_id"])
            need = int(row["min_messages"] or 0)
            if need <= 0:
                continue
            from service import engine, outreach
            reader = (self.readers or {}).get(
                engine.reader_key(self.cfg, owner_id))
            if reader is None:
                continue
            anchor = await self._anchor(owner_id, chat_id)
            recent = await outreach.count_new(
                reader, chat_id, need, anchor,
                topic_id=(await self.db.get_chat_topic(owner_id, chat_id))[0])
            checked += 1
            if recent is not None and recent < need:
                continue
            # The count is the trigger; the run is not awaited so one long
            # summary does not stall the pass for the next rows. Its failures
            # are caught in `_fire_safe`: an unhandled task exception would be
            # reported only as «Task exception was never retrieved».
            asyncio.create_task(self._fire_safe(dict(row)))
            fired += 1
        return {"checked": checked, "fired": fired}

    async def _fire_safe(self, row: dict) -> None:
        """`_fire` for the counting pass: a failure must not vanish."""
        try:
            await self._fire(row, condition_checked=True)
        except Exception as exc:                    # noqa: BLE001
            ev(f"schedule threshold fire failed row={row.get('id')}: "
               f"{type(exc).__name__}")

    async def _wait_for_owner(self, owner_id: int, row: dict) -> bool:
        """Waits until the owner has no summary running (see `_fire`).

        Bounded by `SCHEDULE_WAIT_LIMIT`: a run that got stuck for longer is an
        anomaly, and a schedule task must not live forever (it is also not the
        shutdown drain's business — this task is not `self.runner_state.in_flight` work).
        A skipped fire is journaled; the owner is not messaged about scheduled
        runs, by the same rule as their other refusals.
        """
        if owner_id not in self.runner_state.active_summaries:
            return True
        started = time.monotonic()
        ev(f"schedule queued row={row['id']} user={owner_id} reason=owner_busy")
        while owner_id in self.runner_state.active_summaries:
            if time.monotonic() - started > SCHEDULE_WAIT_LIMIT:
                ev(f"schedule skipped row={row['id']} user={owner_id} "
                   f"reason=owner_busy_too_long")
                return False
            await asyncio.sleep(SCHEDULE_WAIT_STEP)
        return True
