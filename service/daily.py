"""The campaign's daily report: one message a day into «Рассылка».

What it answers, in the owner's words: how many chats wait to be joined, how
many joins worked and how many were refused, how many digests went out, how
many were deleted by the chats, how many live chats the bot serves — and,
the question behind all of them, whether the pile of chats worth pitching is
empty enough to go looking for new catalogues.

Two decisions shape the code:

* «за день» comes from timestamps, never from counters. `posts_ok` in
  `outreach_targets` is a lifetime total, and a report built on totals would
  print the same number every morning.
* the report covers the days SINCE THE LAST REPORT, not «yesterday». A service
  that was down for two days must not silently lose one day's numbers; the
  heading names the span it covers instead.

Russian on purpose, like every other line of the ops group: its topics are
Russian too (`service/ops.py`), and the owner reads them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from service import ops, pool
from service.log import ev

# The topic the campaign's own messages live in (`service/ops.py`).
TOPIC = "campaign"

# `settings` key holding the last day the report covered (MSK, YYYY-MM-DD).
# Without it a restart would either repeat the report or lose a day.
STAMP_KEY = "outreach.daily_report_day"

# Below this many untried chats the report says it out loud: the campaign is
# about to run out of material, and that is the moment to look for catalogues.
LOW_POOL = 200

# How many days one report may cover after downtime. Two weeks is enough to
# make an outage visible and short enough to stay readable.
SPAN_MAX_DAYS = 14

# Reasons, in the order the owner thinks about them. The keys are matched
# against `outreach_targets.last_join_error` / `publications.error_class`,
# which are machine codes; an unknown code lands in «прочее» instead of
# disappearing.
REFUSAL_BUCKETS = (
    # «gate» first: a chat that would not let a NEWCOMER write names its reason
    # `gate:chat_banned`, and the «banned» marker below would file it as a ban —
    # the one reading that is explicitly wrong (26.11.2026).
    ("не пускают новичков", ("gate",)),
    ("бан", ("banned",)),
    # The ACCOUNT was restricted by Telegram (spam reports, @SpamBot): the chat
    # itself did nothing, so this reason must not hide in «прочее».
    ("ограничен Telegram", ("restricted",)),
    ("не одобрили", ("pending_gave_up", "admin_refused",
                     "chat_refused_elsewhere")),
    ("не нашли", ("entity_unresolved", "no_chat_id", "bad_ref")),
    ("капча", ("verify_timeout",)),
    ("закрыт", ("private", "forbidden", "too_many")),
    ("вышли", ("not_member",)),
    ("удаляют посты", ("publish_removing",)),
    ("запрет постов", ("publish_blocked", "publish_forbidden")),
    # The chat's anti-spam bot muted the account until a date
    # (`service/restriction.py`, detail `post:blocked:muted_until:…`). Its own
    # label, because it is neither a ban by the admins nor a lost chat: the mute
    # ends by itself and the daily look brings the chat back.
    ("заглушили (анти-спам)", ("muted_until", "antispam_stop")),
    # Old rows kept the model's prose as the reason (before 25.11.2026), so the
    # Russian words are matched too: «Доска объявлений…» must not read «прочее».
    ("не подошёл", ("board", "foreign", "language", "topics", "доска",
                    "объявлен", "ваканс")),
)

MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря")


def day_bounds(day: date) -> tuple:
    """`(start, end)` of one MSK day as UTC ISO stamps.

    The DB stores UTC (`_utcnow_iso`), the owner's clock is MSK (UTC+3, no DST
    since 2014 — the same clock the scheduler uses), so one conversion here
    keeps every SQL comparison a plain `>= ? AND < ?`.
    """
    from main import MSK

    start = datetime(day.year, day.month, day.day, tzinfo=MSK)

    def utc(moment: datetime) -> str:
        return (moment.astimezone(timezone.utc)
                .replace(microsecond=0).isoformat())

    return utc(start), utc(start + timedelta(days=1))


def num(value: int) -> str:
    """1234 -> «1 234»: the group separator the owner reads as a space."""
    return f"{int(value):,}".replace(",", " ")


def day_label(day: date) -> str:
    """«23 ноября» — a date the owner can place without arithmetic."""
    return f"{day.day} {MONTHS[day.month - 1]}"


def plural(value: int, one: str, few: str, many: str) -> str:
    """Russian plural: 1 день, 2 дня, 5 дней (11–14 — «дней»)."""
    tail = abs(int(value)) % 100
    if 11 <= tail <= 14:
        return many
    tail %= 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def _bucket(error: str) -> str:
    text = (error or "").lower()
    for label, markers in REFUSAL_BUCKETS:
        if any(marker in text for marker in markers):
            return label
    return "прочее"


def split_verdicts(verdicts: dict) -> tuple:
    """`(join_refusals, post_losses)` — {reason: count} for the two stages.

    A verdict is journaled as `stage:state:error` (`db._log_verdict`). Keeping
    the stages apart matters: a chat we never got into is a lost lead, while a
    chat that served us and deleted the digest is a lost subscriber.
    """
    join_refusals, post_losses = {}, {}
    for detail, count in (verdicts or {}).items():
        parts = str(detail).split(":", 2)
        stage = parts[0] if parts else ""
        error = parts[2] if len(parts) > 2 else (parts[1] if len(parts) > 1 else "")
        bucket = _bucket(error)
        target = post_losses if stage == "post" else join_refusals
        target[bucket] = target.get(bucket, 0) + int(count or 0)
    return join_refusals, post_losses


def reasons_line(counts: dict, limit: int = 4) -> str:
    """«бан 3 · не одобрили 1» — the biggest reasons, not all of them."""
    items = sorted((count, name) for name, count in counts.items() if count)
    items.reverse()
    shown = [f"{name} {num(count)}" for count, name in items[:limit]]
    rest = sum(count for count, _ in items[limit:])
    if rest:
        shown.append(f"прочее {num(rest)}")
    return " · ".join(shown)


def text(stats: dict, start_day: date, end_day: date,
         max_joins_per_day: int = 0) -> str:
    """The report itself. Pure: every number is already in `stats`."""
    if start_day == end_day:
        head = f"📊 <b>Рассылка, итоги за {day_label(end_day)}</b>"
    else:
        head = (f"📊 <b>Рассылка, итоги за {day_label(start_day)} — "
                f"{day_label(end_day)}</b>")
    joined_refusals, _post_losses = split_verdicts(stats.get("verdicts"))
    refused = sum(joined_refusals.values())
    by_state = stats.get("by_state") or {}
    waiting_us = int(by_state.get("new", 0)) + int(by_state.get("failed", 0))
    waiting_admin = int(by_state.get("pending", 0))
    captcha = int(by_state.get("verify", 0))
    gated = int(by_state.get("gate", 0))
    gone = int(by_state.get("left", 0))

    lines = [
        head,
        "",
        "<b>Вступление</b>",
        f"Вступили: {num(stats.get('joined', 0))} · "
        f"не пустили: {num(refused)}",
    ]
    reasons = reasons_line(joined_refusals)
    if reasons:
        lines.append(f"Причины отказов: {reasons}")
    now_line = (f"Сейчас: ждут попытки {num(waiting_us)} · "
                f"ждут одобрения {num(waiting_admin)} · на капче {num(captcha)}")
    if gated:
        now_line += f" · не пускают новичков {num(gated)}"
    if gone:
        now_line += f" · вышли сами {num(gone)}"
    lines += [
        now_line,
        "",
        "<b>Публикации</b>",
        f"Вышло: {num(stats.get('pub_ok', 0))} · "
        f"не прошло: {num(stats.get('pub_fail', 0))}",
        f"Наши сообщения удалили: {num(stats.get('removed', 0))} · "
        f"чатов, которые удаляют всё: {num(stats.get('removing', 0))}",
        f"Живых чатов с саммари: {num(stats.get('live', 0))}",
        "",
        "<b>Запас чатов</b>",
        f"В плане непроверенных: {num(stats.get('untried', 0))}",
    ]
    found = stats.get("pool")
    if found is None:
        lines.append("Найдено, но не пробовали: не удалось посчитать")
    else:
        line = f"Найдено, но не пробовали: {num(found.get('total', 0))}"
        unknown = int(found.get("unknown_language") or 0)
        if unknown:
            line += f" (без языка: {num(unknown)})"
        lines.append(line)
        if max_joins_per_day and int(found.get("total") or 0):
            days = max(1, int(found["total"]) // int(max_joins_per_day))
            lines.append(f"Лимит вступлений в день: {num(max_joins_per_day)} · "
                         f"запаса хватит на {num(days)} "
                         f"{plural(days, 'день', 'дня', 'дней')}")
        if int(found.get("total") or 0) < LOW_POOL:
            lines.append("⚠️ <b>Пора искать новые каталоги: свободных чатов "
                         "почти нет.</b>")
    return "\n".join(lines)


async def report(ops_channel, cfg, db, bot, now: Optional[datetime] = None,
                 force: bool = False) -> bool:
    """Sends the report once a day; True when a message went out.

    Called from the campaign loop (once a minute), so it must be cheap and
    idempotent: the hour gate and the day stamp in `settings` make it a no-op
    on every pass but the first one after `outreach_daily_hour`.
    """
    owner_id = int(getattr(cfg, "outreach_owner_id", 0) or 0)
    if bot is None or not owner_id:
        return False
    from main import MSK

    moment = now or datetime.now(MSK)
    hour = int(getattr(cfg, "outreach_daily_hour", 10) or 0)
    if not force and moment.hour < hour:
        return False
    yesterday = moment.date() - timedelta(days=1)
    last: Optional[date] = None
    raw = await db.get_setting(STAMP_KEY)
    if raw:
        try:
            last = date.fromisoformat(str(raw))
        except ValueError:
            last = None
    if not force and last is not None and last >= yesterday:
        # The report for these days already went out: one message a day, no
        # matter how often the loop wakes up or the service restarts.
        return False
    start_day = (last + timedelta(days=1)) if last is not None else yesterday
    start_day = max(start_day, yesterday - timedelta(days=SPAN_MAX_DAYS - 1))
    if start_day > yesterday:
        return False
    start_iso, _ = day_bounds(start_day)
    _, end_iso = day_bounds(yesterday)
    stats = await db.outreach_daily_counts(start_iso, end_iso, owner_id)
    try:
        stats["pool"] = await pool.count(cfg, db)
    except Exception as exc:                       # noqa: BLE001
        # The supply number is the report's weakest link (a tool file, not the
        # DB): a failure there must not cost the owner the day's facts.
        ev(f"outreach daily pool failed: {type(exc).__name__}")
        stats["pool"] = None
    message = text(stats, start_day, yesterday,
                   max_joins_per_day=int(getattr(cfg, "max_joins_per_day", 0) or 0))
    delivered = await ops_channel.send(TOPIC, message, parse_mode="HTML")
    if not delivered:
        # Same rule as the captcha notice: a group that is missing or broken
        # must not silence the campaign's own summary.
        try:
            await bot.send_message(owner_id, message, parse_mode="HTML")
            delivered = True
        except Exception as exc:                   # noqa: BLE001
            ev(f"outreach daily report failed: {type(exc).__name__}")
    if not delivered:
        return False
    await db.set_setting(STAMP_KEY, yesterday.isoformat())
    await db.log_event(owner_id, "outreach_daily",
                       f"{start_day.isoformat()}..{yesterday.isoformat()}")
    ev(f"outreach daily report days={(yesterday - start_day).days + 1} "
       f"live={stats.get('live', 0)} "
       f"pool={(stats.get('pool') or {}).get('total', '-')}")
    return True
