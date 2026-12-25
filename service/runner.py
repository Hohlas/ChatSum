"""Shared summary execution path (stage 2).

One place owns the whole run flow so both the interactive UI and the
scheduler behave identically: role routing, per-chat filters, quota
accounting, the per-user and global concurrency caps, journal events and the
brief failure notice. Never logs message text; journal lines carry names and
counters only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional

from service.runner_ui import (summary_nav_kb, _quota_topup_kb,  # noqa: F401
                                  _access_denied_text, not_in_chat_text,
                                  _not_in_chat_key, _block_reason_key,
                                  _unblock_kb, connect_help_kb, NOTE_MAX_CHARS)
from service.period import _request_shape, count_request, period_code, _delta_code  # noqa: F401
from service.quota import message_cap, first_run_cap, charged_messages  # noqa: F401
from service.publish_slot import (publish_interval, publish_jitter,  # noqa: F401
                                 _publish_slot)
from service.publish_health import (_in_future, _publish_blocked_reason,  # noqa: F401
                                  _check_previous_post, _private_link, _chat_link,
                                  _apply_publish_failure, _publish_preflight,
                                  _fmt_utc, _subject_label, _diagnostics)
from service.publish_status import (PUBLISHED, PUBLISH_FORBIDDEN,  # noqa: F401
                                PUBLISH_FAILED, PUBLISH_UNAVAILABLE, PUBLISH_EMPTY,
                                PUBLISH_BUSY, PUBLISH_DUPLICATE, PUBLISH_BLOCKED,
                                PUBLISH_PAUSED, PUBLISH_TOO_SHORT,
                                MIN_PUBLISH_TEXT_BYTES)
from service.runner_publish import (PublishAttempt, _source_greeting,  # noqa: F401
                                  _publish_to_source, _message_ids,
                                  _chat_unavailable)
from service.payload import (publication_payload, payload_from_row,  # noqa: F401
                           _payload_publisher, _payload_text_bytes,
                           _payload_fingerprint, _delivered_artifacts)
import main
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup)

from service import (alerts, engine, guest_talk, i18n, ops,
                     publish, quota)
# `publish` is shadowed by the boolean parameter of `_run_for_owner` (does
# this run post into the source chat), so the failure classifier comes
# under its own name.
from service.publish import (CHAT_BANNED, CHAT_FORBIDDEN, CHAT_GONE,
                            classify as classify_error)
from service.db import EVENT_DETAIL_MAX
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.publisher import BotApiPublisher

# Per user at most one summary at a time (in-memory; resets on restart).
# Shared by the UI and the scheduler so a scheduled job cannot start behind
# an interactive one for the same owner.
class RunnerState:
    """Per-process runner state: run slots, queues, publication guards.

    One instance is built by the entry point and handed in explicitly. It
    carries the live run slots (`active_summaries`, `in_flight`, ...) that must
    survive between calls: a fresh object per call would drop the «one run per
    owner» guard and the shutdown drain's target. The drain and the guard read
    the same object, so there is one truth.
    """

    def __init__(self) -> None:
        self.active_summaries: set = set()
        self.busy_told: set = set()
        self.active_runs: dict = {}
        self.queued_runs: dict = {}
        self.in_flight: set = set()
        # Indexing jobs have their own slot space: sharing `in_flight` (owner
        # ids) or `active_summaries` (one-summary-per-owner) would collide with
        # summary accounting. A per-chat slot and a per-reader lock keep one
        # job per archive and one job per reader account without blocking the
        # owner's summaries.
        self.index_in_flight: set = set()
        self.index_reader_locks: dict = {}
        self.publish_in_flight: set = set()
        self.publish_recent: dict = {}
        self.pending_truncation: dict = {}
        self.held_reads: dict = {}
        self.publish_locks: dict = {}
        self.publish_last: dict = {}
        self.schedule_notice_last: dict = {}
        self.semaphore: Optional[asyncio.Semaphore] = None
        self.semaphore_size: int = -1
        # Set by the service entry point when RAG is enabled; successful
        # summaries enqueue an incremental archive refresh here.
        self.rag_queue = None



# Owners already told «a summary is already running» during the current run.
# The dispatcher handles updates as separate tasks, so an impatient guest who
# presses the button five times produces five tasks; one line per press would
# be five identical messages. The slot itself is claimed atomically
# (`ACTIVE_SUMMARIES`), so the presses cannot start a second run.
# What the owner's slot is busy WITH: owner_id -> {chat, chat_id, period,
# origin, started}. A refusal has to name the run, not just say «занято»
# (owner's rule, 24.11.2026): the campaign runs as the same owner, so his manual
# digest regularly lands behind a background one, and «дождитесь результата»
# without saying WHICH result is a riddle.
# Interactive presses waiting for the slot: owner_id -> {(chat_id, period)}.
# The slot serializes runs of ONE owner, so a second press is queued, not
# refused. A repeat press of the very same digest must not queue a second run
# (two runs, two charges): it is answered instead.
# How long an interactive press waits for the run ahead of it. Longer than any
# normal digest, shorter than a person's patience; past it the press is refused
# honestly instead of being left hanging (owner's rule, 24.11.2026).
QUEUE_WAIT_SEC = 600.0
# The origins a person pressed or asked for. A background run (schedule,
# campaign) never queues: it would pile up behind its own kind.
INTERACTIVE_ORIGINS = ("ui", "mention")
# Owners whose `run_for_owner` call has not returned yet — including the
# accounting, the history snapshot and the source-chat publication that follow
# the core run. The shutdown drain waits for THIS set (`wait_for_running`), not
# for `ACTIVE_SUMMARIES`: closing the sessions while the publication is still in
# flight would lose the post the user paid for.
# Publications under way, keyed by `(owner_id, chat_id)`. A publication is not
# a summary run but it is just as slow from the user's side: a rich copy is
# uploaded part by part, so it takes a minute or two, and the confirmation
# window stays open (and pressable) the whole time. Without this guard every
# press posted another full copy into the source chat — the journal kept three
# identical `source published by request` lines within a minute, and the chat
# got six messages.
# Last successful publication per `(owner_id, chat_id)`: (monotonic stamp,
# identity of the published snapshot — see `_payload_fingerprint`). The same
# snapshot going into the same chat twice inside `PUBLISH_DEDUP_SEC` is refused:
# that is the same button pressed again, not a second wish. A new run stores a
# new snapshot, so «опубликовать заново» works — by running the summary once
# more, which is what the refusal tells the owner to do.
PUBLISH_DEDUP_SEC = 600.0

# A period run HELD before the model because the read turned out bigger than
# the quota: owner_id -> {chat_id, period, parsed, resume_key, requested, kept,
# forum ids, started}. The user is asked to continue (on the read already done)
# or to cancel; until he answers, nothing is charged and no tokens are spent.
# In-memory on purpose: a restart loses the question with the run itself.


def pending_truncation(runner_state, owner_id: int):
    """The held run waiting for the user's answer, or None."""
    return runner_state.pending_truncation.get(int(owner_id))


def drop_truncation(runner_state, owner_id: int):
    """Forget the held run's QUESTION, keeping its read for a shorter request.

    The guest who said «no» will most likely ask for a shorter period or fewer
    messages, and that read already covers it: it stays in `HELD_READS` (and in
    the core's cache) until it is reused or goes stale (owner's rule,
    03.12.2026).
    """
    return runner_state.pending_truncation.pop(int(owner_id), None)


# Reads kept for reuse after a held run: (owner_id, chat_id) -> {key, shape,
# size, chat_id, topic, top_id, ts}. One read per chat. `shape`/`size` say what
# the read covers, so a new request may reuse it only when the request is a
# SUBSET of it — a shorter period or fewer messages; anything else reads fresh
# (owner's rule, 03.12.2026). `top_id` is the newest message the read holds: a
# one-message probe (`_read_is_current_safe`) proves the copy is still complete
# instead of trusting a clock.
# The kept read is only useful while the core still holds it: the core's cache
# drops an entry after `RESUME_CACHE_TTL_SEC`, so this is a mirror for memory,
# NOT a freshness rule. Freshness is proven by message id (`_read_is_current`),
# never guessed by a clock.
HELD_READ_TTL_SEC = main.RESUME_CACHE_TTL_SEC


def _reusable_read(runner_state, owner_id: int, chat_id: int, parsed: dict):
    """The kept read that already covers `parsed`, or None.

    The rule is deliberately simple and safe. A count may reuse ANY kept read
    with at least that many messages: its newest M are exactly the last M the
    guest would have got. A period may reuse only a PERIOD read at least as
    long: it is then just cut to the shorter boundary. A longer period, or a
    mixed shape, reads fresh. The TTL check here only mirrors the core's cache so
    a long-gone read is not probed for nothing; it is NOT the freshness test.
    """
    key = (int(owner_id), int(chat_id))
    entry = runner_state.held_reads.get(key)
    if not entry:
        return None
    if time.monotonic() - entry.get("ts", 0) > HELD_READ_TTL_SEC:
        runner_state.held_reads.pop(key, None)
        return None
    want = _request_shape(parsed)
    if want is None:
        return None
    kind, value = want
    if kind == "count":
        return entry if int(entry.get("size") or 0) >= value else None
    if kind == "period":
        got_kind, got_value = entry.get("shape") or (None, None)
        if got_kind == "period" and got_value is not None and got_value >= value:
            return entry
    return None


async def _read_is_current_safe(core, reader, chat_id, entry) -> bool:
    """Is the kept read still complete? One cheap request, decided by id.

    `probe_top <= read_top` means the newest message NOW is one the read already
    had (or the read's top was later deleted): the copy holds everything up to
    the current top, so cutting it to a smaller request is exact. A newer id —
    or an unreadable chat — means «read fresh». Message ids grow within a chat,
    so this proves freshness instead of guessing it from a clock.
    """
    top = entry.get("top_id")
    if top is None or reader is None:
        return False
    try:
        probe = await main.probe_top_id(core, chat_id, client=reader,
                                        forum_topic_id=entry.get("topic"))
    except Exception as exc:
        ev(f"reuse probe failed chat_id={chat_id}: {type(exc).__name__}")
        return False
    return probe is not None and int(probe) <= int(top)

# Global cap of concurrent summaries (BOT_MAX_CONCURRENT_SUMMARIES; the
# shared LLM key and the two readers are the bottleneck). Built lazily from
# the first Config seen in the process.
def _semaphore(runner_state, max_concurrent: int) -> asyncio.Semaphore:
    size = max(1, int(max_concurrent or 1))
    if runner_state.semaphore is None or runner_state.semaphore_size != size:
        runner_state.semaphore = asyncio.Semaphore(size)
        runner_state.semaphore_size = size
    return runner_state.semaphore




def _reader_user_id(cfg, reader_key: str, owner_id: int) -> int:
    """The Telegram id behind a reader key (0 when it cannot be derived).

    The reserve inline route (`service/inline_publish.py`) serves the post's text
    to ONE account: the one that will send it. `engine.reader_key` is the only
    thing the publication knows, so it is turned back into an id here: `admin`
    is the owner himself, `u<id>` carries the id, and a guest slot key is looked
    up among the ids learned at startup (`cfg.guest_account_ids`). An unknown key
    yields 0, and the bot then serves the text to whoever holds the token — still
    a 128-bit secret, only not bound to an account.
    """
    key = str(reader_key or "")
    if key == "admin":
        return int(owner_id or 0)
    if key.startswith("u") and key[1:].isdigit():
        return int(key[1:])
    for tg_id, value in (getattr(cfg, "guest_account_ids", None) or {}).items():
        if value == key:
            return int(tg_id)
    return 0


async def publish_to_source(alert_service, runner_state, cfg, db, readers, owner_id: int, chat_id: int,
                            payload: dict, source: str = "request",
                            delayed: bool = False,
                            note: str = "",
                            greet: bool = True, *,
                            publish_cache, inline_cache) -> str:
    """Публикует готовое саммари в исходный чат с аккаунта, закреплённого за
    ЧАТОМ (`chats.reader` через `engine.reader_for_chat`; строка без привязки
    берёт аккаунт владельца) — не «с аккаунта сервиса» и не с аккаунта
    владельца: у кампании это аккаунт цели, у чатов владельца — его аккаунт.

    Путь владельца сервиса: плановые прогоны его чатов с включённой галкой
    (кампания идёт тем же путём — её владелец админ). Гость сюда не попадает:
    его саммари уходит в чат от его собственного аккаунта, поэтому отказ стоит
    здесь, а не только у вызывающего — один вызов мимо не должен отправить
    копию в чужой чат от общего имени.

    Правила одни: анти-flood пауза на читательском аккаунте, шапка с
    приветствием на языке чата, состояние доставки чата. Сообщений владельцу не
    шлёт: вызывающий сам решает, что сказать (`run.publish_failed` для
    авто-пути) — иначе отказ приходил бы дважды.

    `delayed=True` — это пост ПО ТАЙМЕРУ (расписание): перед отправкой берётся
    случайная пауза до `BOT_PUBLISH_JITTER_SEC` (`publish_jitter`), чтобы пост
    не приходился на одну и ту же секунду каждый день. Нажатие кнопки и
    разовый прогон публикуют сразу. Рассылка сюда не попадает: у неё своя
    случайная пауза на аккаунте (`publish_interval`, 10–30 минут).

    Две защиты от повторов (обе — про медленную публикацию, которую видно как
    «ничего не происходит»): `PUBLISH_IN_FLIGHT` не даёт вести в один чат две
    публикации одновременно, `PUBLISH_RECENT` не даёт отправить одну и ту же
    подборку второй раз подряд.

    `note` — текст владельца для шапки ЭТОГО поста (кнопка «📤 Отправить
    саммари в чат» → «Добавить текст»). Постоянной подписи нет намеренно: она
    приедается и в чужом чате читается как реклама.
    """
    if not cfg.is_admin(owner_id):
        ev(f"source publish denied user_id={owner_id} chat_id={chat_id} "
           f"reason=not_admin ({source})")
        await _record(db, owner_id, "publish_denied",
                      f"chat_id={chat_id} reason=not_admin ({source})")
        return PUBLISH_FORBIDDEN
    # One publication per chat at a time: a second press is answered with a
    # short notice instead of a second copy, see PUBLISH_IN_FLIGHT.
    key = (int(owner_id), int(chat_id))
    if key in runner_state.publish_in_flight:
        ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
           f"reason=already_publishing ({source})")
        await _record(db, owner_id, "publish_skipped",
                      f"chat_id={chat_id} reason=already_publishing ({source})")
        return PUBLISH_BUSY
    reader_key = await engine.reader_for_chat(cfg, db, owner_id, chat_id)
    reader = readers.get(reader_key) if readers else None
    if reader is None:
        ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
           f"reader={reader_key} reason=reader_unavailable")
        await _record(db, owner_id, "publish_unavailable",
                      f"chat_id={chat_id} reader={reader_key} ({source})")
        await alert_service.notify(
            "publish_unavailable", user_id=owner_id,
            user_label=await _subject_label(db, owner_id),
            dedup_key=f"publish:{owner_id}",
            fields={"chat": payload.get("chat_name") or chat_id,
                    "reader": reader_key,
                    "link": await _chat_link(db, owner_id, chat_id,
                                             reader_key)},
            diagnostics=_diagnostics([
                ("chat", payload.get("chat_name") or chat_id),
                ("chat_id", chat_id),
                ("reader", reader_key),
                ("source", source),
            ]))
        return PUBLISH_UNAVAILABLE
    chat_name = payload.get("chat_name") or str(chat_id)
    stub = _payload_publisher(payload)
    if not (stub.rich_parts or stub.artifacts or stub.source_file):
        # Ничего не осталось (отчёт не сохранился, файл удалён) — молча выходим.
        ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
           f"reason=no_artifacts")
        await _record(db, owner_id, "publish_skipped",
                      f"chat_id={chat_id} reason=no_artifacts ({source})")
        return PUBLISH_EMPTY
    # Delivery health (service/publish.py): a chat that refused us before, or an
    # account Telegram restricted, must not burn the anti-flood slot and the
    # owner's quota on a send that cannot work. The read-back of the previous
    # post runs here too, unless the scheduled pre-flight just did it.
    # The same snapshot into the same chat, again: a pressed button, not a wish.
    # The window is short (`PUBLISH_DEDUP_SEC`) and the identity is the run —
    # see `_payload_fingerprint` — so a fresh run is never blocked.
    now = time.monotonic()
    for stale_key, (stamp, _) in list(runner_state.publish_recent.items()):
        if now - stamp >= PUBLISH_DEDUP_SEC:
            runner_state.publish_recent.pop(stale_key, None)
    # A post that is almost nothing but the shared tail is not published: it
    # carries no content for the chat and it is exactly what anti-spam measures
    # (see MIN_PUBLISH_TEXT_BYTES). Checked BEFORE the anti-flood slot, so a
    # refused post costs neither the slot nor the chat's delivery health.
    # Only the AUTOMATIC paths are gated (`auto`): a scheduled chat's own switch
    # posts without a human in the loop, which is what makes a mailing.
    text_bytes = _payload_text_bytes(payload)
    if source == "auto" and 0 < text_bytes < MIN_PUBLISH_TEXT_BYTES:
        ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
           f"reason=too_short bytes={text_bytes} ({source})")
        await _record(db, owner_id, "publish_skipped",
                      f"chat_id={chat_id} reason=too_short "
                      f"bytes={text_bytes} ({source})")
        return PUBLISH_TOO_SHORT
    fingerprint = _payload_fingerprint(payload)
    seen = runner_state.publish_recent.get(key)
    if fingerprint and seen is not None and seen[1] == fingerprint:
        ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
           f"reason=duplicate ({source})")
        await _record(db, owner_id, "publish_skipped",
                      f"chat_id={chat_id} reason=duplicate ({source})")
        return PUBLISH_DUPLICATE
    # Anti-flood: wait for a slot on the publishing account. The gate holds
    # nothing (the summary slot and the global semaphore are already released),
    # so waiting never blocks other users or this user's next summary.
    runner_state.publish_in_flight.add(key)
    try:
        # Under the in-flight guard: two presses must not both read the same
        # previous post back and count one deletion twice.
        blocked = await _publish_blocked_reason(alert_service, cfg, db, reader, reader_key,
                                                owner_id, chat_id, chat_name,
                                                publish_cache=publish_cache)
        if blocked:
            ev(f"source publish skipped user_id={owner_id} chat_id={chat_id} "
               f"reason={blocked}")
            await _record(db, owner_id, "publish_skipped",
                          f"chat_id={chat_id} reason={blocked} ({source})")
            return blocked
        # A human-looking pause, drawn anew for every post (see
        # `publish_jitter`). It stands AFTER the health gates, so a chat that
        # would not take the copy anyway costs no waiting, and inside the
        # in-flight guard, so a press arriving meanwhile is refused instead of
        # posting a second copy.
        jitter = publish_jitter(cfg) if delayed else 0.0
        if jitter > 0:
            ev(f"source publish delayed user_id={owner_id} chat_id={chat_id} "
               f"{jitter:.0f}s ({source})")
            await asyncio.sleep(jitter)
        await _publish_slot(
            reader_key, publish_interval(cfg, reader_key, scheduled=delayed),
            runner_state)
        # Reserve route (`BOT_PUBLISH_INLINE`, off by default): the account
        # delivers the BOT's inline result instead of composing a rich message
        # itself. A user account needs Premium for that editor; an inline result
        # goes out AS the account, with a «via @bot» mark and without the
        # «Forwarded from» header a forward always carries
        # (`service/inline_publish.py`, `engine.send_inline`). Off means the
        # normal path, byte for byte.
        route_allowed = getattr(cfg, "publish_inline_for", None)
        inline_allowed = bool(route_allowed and route_allowed(chat_id, reader_key))
        bot_username = getattr(cfg, "bot_username", "") or ""
        inline_ok = bool(inline_allowed and bot_username
                         and getattr(cfg, "inline_enabled", False))
        if inline_allowed and not inline_ok:
            reason = ("no_bot_username" if not bot_username
                      else "inline_disabled")
            ev(f"source publish inline unavailable user_id={owner_id} "
               f"chat_id={chat_id} reason={reason}")
            ev(f"source publish rich skipped user_id={owner_id} "
               f"chat_id={chat_id} reason=reserve_route_unavailable")
        attempt = await _publish_to_source(
            reader, chat_id, stub, chat_name, owner_id,
            lang=payload.get("lang") or "ru",
            forum_topic_id=payload.get("forum_topic_id"),
            note=note, greet=greet,
            inline_user_id=_reader_user_id(cfg, reader_key, owner_id),
            bot_username=bot_username if inline_ok else "",
            # A non-Premium account cannot compose a rich message at all, so when
            # the reserve route is allowed for this account/chat the native rich
            # attempt is not a fallback but a known failure: the order becomes
            # inline -> .md file (owner's decision, 29.11.2026).
            skip_rich=inline_allowed,
            inline_cache=inline_cache)
        state_row = await db.get_publish_state(owner_id, chat_id)
        streak = int(state_row["fail_streak"]) if state_row else 0
        await db.add_publication(
            owner_id, chat_id, reader_key, attempt.delivered,
            route=attempt.route, error_class=attempt.error_class,
            detail=(attempt.reason or None), msg_ids=attempt.msg_ids)
        if attempt.delivered:
            runner_state.publish_recent[key] = (time.monotonic(), fingerprint)
            # A success clears the flag and the streak: the chat accepts us.
            await db.save_publish_state(owner_id, chat_id, publish.STATE_OK, 0,
                                        ok=True)
            publish.mark_verified(owner_id, chat_id, publish_cache)
            await _record(db, owner_id, "publish_done",
                          f"chat_id={chat_id} route={attempt.route or '-'} "
                          f"({source})")
            return PUBLISHED
        await _record(db, owner_id, "publish_failed",
                      f"chat_id={chat_id} class={attempt.error_class} "
                      f"reason={attempt.reason} ({source})")
        await _apply_publish_failure(
            alert_service, cfg, db, owner_id, chat_id, reader_key, chat_name,
            publish.decide(attempt.error_class, streak),
            error_class=attempt.error_class, reason=attempt.reason,
            diagnostics=_diagnostics([
                ("chat", chat_name),
                ("chat_id", chat_id),
                ("reader", reader_key),
                ("source", source),
                ("class", attempt.error_class or "-"),
                ("reason", attempt.reason),
            ]))
        return PUBLISH_FAILED
    finally:
        runner_state.publish_in_flight.discard(key)


# ── publication health: state, account pause, alerts ──────────────────────
def _set_outcome(outcome: Optional[dict], denied: Optional[str] = None,
                 publish: Optional[str] = None) -> None:
    """Records what the boolean return cannot say, for a caller that asked.

    `None` keeps the contract cheap for every caller that does not care (the
    UI, the scheduler): the dict is a side channel, never a requirement.
    """
    if outcome is None:
        return
    if denied:
        outcome["denied"] = denied
    if publish:
        outcome["publish"] = publish


async def run_for_owner(core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, owner_id: int,
                        chat_id: int, parsed: dict, *, origin: str, target=None,
                        publish: bool = None,
                        forum_topic_id: int = None,
                        forum_topic_title: str = None,
                        max_messages: int = None,
                        outcome: dict = None,
                        resume_key: str = None,
                        truncation_confirmed: bool = False,
                        trim_reused: bool = False,
                        publish_cache, inline_cache) -> bool:
    """Runs one summary and keeps the call visible to the shutdown drain.

    `ACTIVE_SUMMARIES` (the «one run per user» guard) is released as soon as the
    core returns, while the accounting, the history snapshot and the publication
    into the source chat still follow — those talk to Telegram and the DB, so
    the drain must count the WHOLE call, not the guard (`wait_for_running`).

    `max_messages` (optional) is the caller's own ceiling for one run, applied
    together with the owner's quota (`message_cap`): a campaign passes its
    plan's ceiling here.

    `outcome` (optional) is a caller-owned dict that receives what the boolean
    cannot say: `denied` — why the run was refused before the core started
    (`reader_unavailable`, `no_quota`, `not_member`, `chat_unavailable`,
    `model_unavailable`, `busy`), and `publish` — the `publish_to_source`
    status of the copy into
    the chat. The campaign reads both: a refusal by Telegram must not be
    recorded under a reason of our own making, and a publication that never
    went out must not count as a post (see `outreach.dispatch_target`).
    """
    runner_state.in_flight.add(owner_id)
    try:
        return await _run_for_owner(core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, owner_id, chat_id,
                                    parsed, origin=origin, target=target,
                                    publish=publish,
                                    forum_topic_id=forum_topic_id,
                                    forum_topic_title=forum_topic_title,
                                    max_messages=max_messages,
                                    outcome=outcome,
                                    resume_key=resume_key,
                                    truncation_confirmed=truncation_confirmed,
                                    trim_reused=trim_reused,
                                    publish_cache=publish_cache,
                                    inline_cache=inline_cache)
    finally:
        runner_state.in_flight.discard(owner_id)


async def _run_publisher(ops_channel, bot, owner_id: int, origin: str):
    """Where a run's output goes.

    A campaign run is background work the owner did not start: its progress and
    the digest go to the group's «Рассылка» topic (owner's rule, 22.11.2026),
    so his personal chat stays clean. Everything else keeps the DM; an
    unconfigured or unreachable group falls back to the DM rather than losing
    the digest.
    """
    if origin == "campaign":
        chat_id, thread = await ops_channel.destination("campaign")
        try:
            if chat_id:
                return BotApiPublisher(bot, int(chat_id), thread_id=thread)
        except (TypeError, ValueError):
            pass
    return BotApiPublisher(bot, owner_id)


def _clock_now() -> str:
    """The current MSK time «13:32» — the clock a refusal shows the owner."""
    return datetime.now(timezone(timedelta(hours=3))).strftime("%H:%M")


def _probe_time(epoch) -> str:
    """The nearest key check in MSK: «29.11 06:52»."""
    moment = datetime.fromtimestamp(float(epoch),
                                    tz=timezone(timedelta(hours=3)))
    return moment.strftime("%d.%m %H:%M")


async def _wait_for_slot(runner_state, bot, db, target, owner_id: int, chat_name: str,
                         chat_id: int, period: str, origin: str) -> bool:
    """`True` when this press may claim the owner's slot, `False` when refused.

    One owner runs one summary at a time (the slot is what keeps a double press
    from running — and charging — twice). A press that lands behind ANOTHER run
    is queued and told what it waits for; a repeat press of the very same digest
    is answered instead of queued (otherwise the queue would become a second
    run of the same digest), and a background run never queues behind itself.

    Every refusal NAMES the run in progress and the time it started: «дождитесь
    результата» without saying which result reads as a promise of waiting that
    never happened (owner's rule, 24.11.2026 — the campaign runs as the same
    owner, so a manual digest regularly lands behind a background one).
    """
    running = runner_state.active_runs.get(owner_id) or {}
    same = (running.get("chat_id") == int(chat_id)
            and running.get("period") == period)
    ahead = escape_html(running.get("chat") or chat_name)
    if same or origin not in INTERACTIVE_ORIGINS:
        ev(f"summary busy user_id={owner_id} chat_id={chat_id} origin={origin} "
           f"running={running.get('chat_id') or '-'} same={int(same)}")
        await _record(db, owner_id, "summary_busy", f"{chat_name} ({origin})")
        if owner_id in runner_state.busy_told:
            # Already explained during this run: just stop the pressed button.
            await _notify(target, None)
        else:
            runner_state.busy_told.add(owner_id)
            await _tell_user(
                bot, target, owner_id,
                t("run.busy_same" if same else "run.busy_running",
                  chat=ahead, time=running.get("started") or "—"), origin)
        return False
    waiting = runner_state.queued_runs.setdefault(owner_id, set())
    key = (int(chat_id), period)
    if key in waiting:
        # The same digest is already waiting for the slot: a second place in
        # the queue would run it twice.
        ev(f"summary queue repeat user_id={owner_id} chat_id={chat_id} "
           f"origin={origin}")
        await _record(db, owner_id, "summary_busy",
                      f"{chat_name} already queued ({origin})")
        await _tell_user(bot, target, owner_id,
                         t("run.queue_already", chat=ahead), origin)
        return False
    waiting.add(key)
    try:
        ev(f"summary queue user_id={owner_id} chat_id={chat_id} origin={origin} "
           f"behind={running.get('chat_id') or '-'}")
        await _record(db, owner_id, "summary_queued",
                      f"{chat_name} behind {running.get('chat') or '-'} ({origin})")
        await _tell_user(bot, target, owner_id,
                         t("run.queued_behind", chat=ahead,
                           time=running.get("started") or "—"), origin)
        deadline = time.monotonic() + QUEUE_WAIT_SEC
        while owner_id in runner_state.active_summaries and time.monotonic() < deadline:
            await asyncio.sleep(1.0)
        if owner_id in runner_state.active_summaries:
            ahead = escape_html((runner_state.active_runs.get(owner_id) or running)
                                .get("chat") or chat_name)
            ev(f"summary queue timeout user_id={owner_id} chat_id={chat_id} "
               f"origin={origin}")
            await _record(db, owner_id, "summary_busy",
                          f"{chat_name} queue timeout ({origin})")
            await _tell_user(bot, target, owner_id,
                             t("run.queue_timeout",
                               minutes=int(QUEUE_WAIT_SEC // 60), chat=ahead),
                             origin)
            return False
        # The slot is free and nothing has awaited since that became true: the
        # caller claims it in the next statement, so no other press can slip in.
        return True
    finally:
        waiting.discard(key)


async def owner_has_finished_summary(db, owner_id: int) -> bool:
    """The runner's onboarding seam: same `users.has_summary` as the UI.

    A lookup failure keeps the previous conservative behavior (not a first
    summary) so a transient DB error does not offer the first-run cap twice.
    """
    try:
        return bool(await db.has_finished_summary(owner_id))
    except Exception as exc:
        ev(f"summary first-run lookup failed user_id={owner_id}: "
           f"{type(exc).__name__}")
        return True


async def _run_for_owner(core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, owner_id: int,
                         chat_id: int, parsed: dict, *, origin: str, target=None,
                         publish: bool = None,
                         forum_topic_id: int = None,
                         forum_topic_title: str = None,
                         max_messages: int = None,
                         outcome: dict = None,
                         resume_key: str = None,
                         truncation_confirmed: bool = False,
                         trim_reused: bool = False,
                        publish_cache, inline_cache) -> bool:
    """Runs one summary for the owner's chat through all stage-2 seams.

    `chat_id` is the Telegram chat id (from the chats/schedules rows, public or
    private); `parsed` is main.parse_chat_command_args output; `origin` is
    'ui' | 'schedule' (journal detail). `target` (optional aiogram callback /
    message) gets the short status feedback.

    `publish` decides whether the finished summary is also posted into the
    source chat (docs: «Публиковать в исходном чате»). `None` means a scheduled
    run: the chat's persistent switch decides. A bool means a one-off run: the
    one-shot button on the period screen decides, and the switch is ignored.

    The reader account comes from `engine.reader_key` (admin / guest / the
    owner's own account from USER_READERS); the model slot is a separate axis
    (`engine.model_role`), so a personal reader still uses the guest slot.

    `forum_topic_id` (optional) makes the run read one forum topic and the
    source-chat copy land in that same topic; None keeps the ordinary path.

    `max_messages` (optional) is the caller's ceiling for ONE run — a campaign
    passes the plan's `max_messages`, which answers «how big may one post be».
    It is combined with the owner's quota by `message_cap`, so an admin (whose
    quota is unlimited) is no longer unbounded: the plan's ceiling holds.

    Returns True only on a full success (the core's contract).
    """
    reader_key = await engine.reader_for_chat(cfg, db, owner_id, chat_id)
    role = engine.model_role(cfg, owner_id)
    is_admin = cfg.is_admin(owner_id)
    reader = readers.get(reader_key) if readers else None
    if reader is None:
        # A per-user reader whose session failed at startup: not a failure of
        # the summary itself, but there is nothing to read with.
        ev(f"summary denied user_id={owner_id} chat_id={chat_id} "
           f"reader={reader_key} reason=reader_unavailable")
        await _record(db, owner_id, "summary_denied", f"reader {reader_key} unavailable")
        await _tell_user(bot, target, owner_id, t("run.reader_unavailable"), origin)
        _set_outcome(outcome, "reader_unavailable")
        return False

    # Access is a message quota (not days): the UI gates its buttons, but the
    # scheduler reaches this path directly, so the check lives here too.
    access = quota.access_verdict(await db.get_user(owner_id), is_admin)
    if not access.allowed:
        ev(f"summary denied user_id={owner_id} chat_id={chat_id} "
           f"reader={reader_key} reason={access.reason}")
        await _record(db, owner_id, "access_denied", access.reason)
        # The refusal is where a guest learns he must pay, so the one button
        # that takes him there rides the refusal itself: «найди меню → найди
        # Лимиты → найди Пополнить» lost the moment the budget ran out, and a
        # press on an OLD summary's button lands here, not on the UI screen
        # that already has the button (owner's rule, 01.12.2026).
        await _tell_user(bot, target, owner_id, _access_denied_text(access.reason),
                         origin,
                         reply_markup=(_quota_topup_kb(cfg)
                                       if access.reason == "no_quota" else None))
        if access.reason == "no_quota":
            # The one refusal here the owner can act on (buy messages). A
            # blocked plan was told when it was blocked, and an unavailable
            # reader is not his to fix.
            await _tell_scheduled(runner_state, bot, db, owner_id, chat_id, origin,
                                  "no_quota", "run.no_messages",
                                  reply_markup=_quota_topup_kb(cfg))
        _set_outcome(outcome, access.reason or "no_access")
        return False

    membership = await db.get_membership(reader_key, chat_id)
    if membership is None or membership["join_state"] != "joined":
        state = membership["join_state"] if membership else "none"
        ev(f"summary denied user_id={owner_id} chat_id={chat_id} "
           f"reader={reader_key} state={state}")
        # A refused attempt is a user action like any other: journaled, or the
        # only trace stays the log line above (schedules land here too).
        await _record(db, owner_id, "summary_denied",
                      f"chat {chat_id} not joined ({state}, {origin})")
        name = str(chat_id)
        if membership is not None:
            name = (membership["title"]
                    or ("@" + membership["username"]
                        if membership["username"] else str(chat_id)))
        await _tell_user(bot, target, owner_id,
                         not_in_chat_text(state, name), origin,
                         reply_markup=connect_help_kb())
        await _tell_scheduled(runner_state, bot, db, owner_id, chat_id, origin, "not_in_chat",
                              _not_in_chat_key(state), chat=escape_html(name),
                              reply_markup=connect_help_kb())
        _set_outcome(outcome, "not_member")
        return False

    username = membership["username"] or ""
    chat_name = membership["title"] or ("@" + username if username else str(chat_id))
    if forum_topic_id and forum_topic_title:
        # The title names the THREAD in the journal, the report and the post's
        # header: «чат — тема» is what the owner sees, and it also tells the
        # reader of the source chat which topic the digest belongs to.
        chat_name = f"{chat_name} — {forum_topic_title}"

    # Model first, chat second: reading a history the model cannot process
    # costs a reader request and the owner's waiting time. The check is offline
    # (key state only), so a run refused here touches no Telegram chat.
    available, model_provider, next_moment, why = main.model_availability(
        core, role)
    if not available:
        ev(f"summary skipped user_id={owner_id} chat_id={chat_id} "
           f"model={model_provider} reason={why} ({origin})")
        await _record(db, owner_id, "summary_skipped",
                      f"{chat_name} model {why} ({origin})")
        if why == "no_keys":
            notice = t("run.model_not_configured")
        elif why == "probing":
            notice = t("run.model_unavailable_soon")
        elif next_moment:
            notice = t("run.model_unavailable", time=_probe_time(next_moment))
        else:
            notice = t("run.model_unavailable_unknown")
        await _tell_user(bot, target, owner_id, notice, origin)
        _set_outcome(outcome, "model_unavailable")
        return False

    # The record above says «joined», and the record can be stale. Checked
    # BEFORE the run: a chat the reader cannot resolve at all produces no
    # summary, no tokens and a raw Telethon line — see `_chat_unavailable`.
    lost = await _chat_unavailable(reader, chat_id)
    if lost:
        ev(f"summary chat unavailable user_id={owner_id} chat_id={chat_id} "
           f"reader={reader_key} why={lost}")
        await _record(db, owner_id, "summary_denied",
                      f"chat {chat_id} unavailable ({lost}, {origin})")
        # The base must stop claiming we are in a chat the account cannot
        # reach: the run path trusts exactly this record, and a wrong `joined`
        # is what sent the user into a failing run in the first place.
        await db.upsert_membership(
            reader_key, int(chat_id), username=membership["username"],
            title=membership["title"], join_state="failed")
        notice = t("run.chat_unavailable", chat=escape_html(chat_name))
        await _tell_user(bot, target, owner_id, notice, origin,
                         reply_markup=connect_help_kb())
        await _tell_scheduled(runner_state, bot, db, owner_id, chat_id, origin,
                              "chat_unavailable", "run.chat_unavailable",
                              chat=escape_html(chat_name),
                              reply_markup=connect_help_kb())
        _set_outcome(outcome, "chat_unavailable")
        return False

    first_summary = not await owner_has_finished_summary(db, owner_id)
    first_cap = first_run_cap(cfg, is_admin, first_summary)
    # ONE number bounds the run (see `message_cap`). The user never sees the
    # internal floor `min_summary_messages`: he is told only how much is missing
    # to his own request. A count request is checked on the send screen (the
    # number is known there); a period can be counted only after the read, so
    # the core decides and reports through `usage_sink` (owner's rule,
    # 02.12.2026).
    cap = message_cap(message_cap(access.messages_left, max_messages), first_cap)
    minimum = int(getattr(cfg, "min_summary_messages", 0) or 0)
    reply_markup = await summary_nav_kb(
        db, owner_id, chat_id,
        share=chat_name if cfg.inline_enabled else None,
        admin=bool(cfg.is_admin(owner_id)),
        refund_percent=cfg.share_bonus_percent,
        first=first_summary and not is_admin)

    # Публикация решается здесь, а не после прогона: у планового саммари решает
    # галка чата. С аккаунта СЕРВИСА публикует только админ: у гостя саммари
    # уходит в чат от его собственного аккаунта («📤 Отправить саммари в чат» и
    # «Вернуть N % сообщений»), поэтому у гостя публикации нет вовсе — ни здесь,
    # ни внутри `publish_to_source`, который отказывает не-админу сам.
    publish_source = (bool(cfg.is_admin(owner_id))
                      and (await db.get_chat_publish_source(owner_id, chat_id)
                           if publish is None else bool(publish)))
    if publish is None and publish_source and cfg.publish_preflight:
        # Решение владельца: если чат не примет публикацию, плановый прогон
        # пропускается целиком — токены не тратятся на саммари, которого в
        # чате всё равно не будет (см. service/publish.py). Стоит ДО проверки
        # занятости: там проверка и захват идут без единого await.
        allowed, why = await _publish_preflight(
            alert_service, cfg, db, reader, reader_key, owner_id, chat_id, chat_name,
            publish_cache=publish_cache)
        if not allowed:
            # A silent skip is indistinguishable from a broken schedule: the
            # owner sees «ничего не пришло» and has to guess. The reason goes
            # to him, with the one button that can undo it (owner's rule,
            # 20.11.2026, after @example_startup went quiet for three days
            # because its previous post had been deleted by the chat).
            ev(f"summary skipped user_id={owner_id} chat_id={chat_id} "
               f"reader={reader_key} publish={why} ({origin})")
            await _record(db, owner_id, "summary_skipped",
                          f"{chat_name} publish {why} ({origin})")
            # The button lifts the CHAT's own flag. An account pause is
            # Telegram's decision and expires by itself — a button there would
            # promise what the owner cannot do.
            markup = (None if why.startswith("account_paused")
                      else _unblock_kb(chat_id))
            await _tell_scheduled(runner_state, bot, db, owner_id, chat_id, origin,
                                  f"publish_{why}", "run.schedule_blocked",
                                  chat=escape_html(chat_name),
                                  reason_key=_block_reason_key(why),
                                  reply_markup=markup)
            _set_outcome(outcome, f"publish_{why}")
            return False

    period = period_code(parsed)
    # A UI press of a PERIOD button (its size is unknown before the read): if
    # the read turns out bigger than the quota, the run is HELD before the model
    # and the user is asked. A typed count was already confirmed on the send
    # screen, so it is not held a second time; a mention or a schedule has
    # nobody to ask and keeps the plain auto-cut. The resume key lets the
    # confirmed «continue» reuse the messages this run already read.
    count_known = origin == "ui" and count_request(parsed)
    # A read kept from a cancelled/short ask may already cover this request (a
    # shorter period or fewer messages): reuse it instead of walking the chat's
    # history again (owner's rule, 03.12.2026). The core cuts it to this request
    # (`trim_reused`); anything else reads fresh.
    reuse = None
    if not resume_key and not truncation_confirmed and origin == "ui":
        candidate = _reusable_read(runner_state, owner_id, chat_id, parsed)
        if candidate is not None:
            runner_state.held_reads.pop((int(owner_id), int(chat_id)), None)
            # Freshness by message id, not by a clock: one cheap probe of the
            # current top (`_read_is_current_safe`).
            if await _read_is_current_safe(core, reader, chat_id, candidate):
                reuse = candidate
            elif candidate.get("key"):
                # New messages above the read: it can never serve a smaller
                # request either, so free the copy and read fresh.
                main.resume_cache_drop(core, candidate["key"])
    reuse_trim = bool(trim_reused) or reuse is not None
    hold = (not truncation_confirmed) and origin == "ui" and not count_known
    hold_key = resume_key
    if reuse_trim:
        hold_key = reuse.get("key")
    if hold and not hold_key:
        hold_key = (f"hold:{owner_id}:{chat_id}:{period}:"
                    f"{time.monotonic_ns()}")
    # The check and the claim must be one step (no await between them): the
    # dispatcher handles updates as separate tasks, so two quick presses really
    # are two coroutines — a claim made after an await let both through, and
    # «2 дня» pressed twice ran two summaries and charged twice. A press that
    # lands behind ANOTHER run is queued (`_wait_for_slot`); the claim after it
    # is still atomic, because the helper returns without yielding control.
    if owner_id in runner_state.active_summaries:
        if not await _wait_for_slot(runner_state, bot, db, target, owner_id, chat_name,
                                    chat_id, period, origin):
            _set_outcome(outcome, "busy")
            return False
    runner_state.active_summaries.add(owner_id)
    runner_state.active_runs[owner_id] = {"chat": chat_name, "chat_id": int(chat_id),
                             "period": period, "origin": origin,
                             "started": _clock_now()}

    # The budget read at the top is stale by now: this press may have waited in
    # the queue behind a run that has since charged (29.11.2026, fearmorph:
    # 486 charged against a 300 budget, «осталось 103» promised on a spent
    # account). Re-read AFTER the slot is claimed — the claim is what makes this
    # run the only one for this owner — and use this verdict for both the cap
    # and the refusal.
    access = quota.access_verdict(await db.get_user(owner_id), is_admin)
    if not access.allowed:
        ev(f"summary denied user_id={owner_id} chat_id={chat_id} "
           f"reader={reader_key} reason={access.reason} state=after_wait")
        await _record(db, owner_id, "access_denied", access.reason)
        await _tell_user(bot, target, owner_id, _access_denied_text(access.reason),
                         origin,
                         reply_markup=(_quota_topup_kb(cfg)
                                       if access.reason == "no_quota" else None))
        if access.reason == "no_quota":
            await _tell_scheduled(runner_state, bot, db, owner_id, chat_id, origin,
                                  "no_quota", "run.no_messages",
                                  reply_markup=_quota_topup_kb(cfg))
        runner_state.active_summaries.discard(owner_id)
        runner_state.active_runs.pop(owner_id, None)
        runner_state.busy_told.discard(owner_id)
        _set_outcome(outcome, access.reason or "no_access")
        return False

    semaphore = _semaphore(runner_state, cfg.max_concurrent_summaries)
    queued = semaphore.locked()
    if queued:
        # Queue (FIFO) instead of refusing: the cap protects the shared LLM
        # key and the two readers, it must not drop requests. Refusing would
        # let a running guest job reject a waiting admin job — the opposite
        # of the rule "guests must not starve the admin".
        ev(f"summary queued user_id={owner_id} chat_id={chat_id} origin={origin}")

    ev(f"summary start user_id={owner_id} chat_id={chat_id} reader={reader_key} "
       f"role={role} origin={origin} period={period}")
    await _record(db, owner_id, "summary_start", f"{chat_name} {period} ({origin})")
    if queued:
        # The global cap makes this run wait; say so, or the chat stays silent
        # after the press. When not queued nothing is announced here: the core
        # sends its own "📊 Начинаю анализ чата «X»: N сообщений…" right after
        # reading the first messages.
        await _tell_user(bot, target, owner_id, t("run.queued"), origin)
    else:
        # An empty answer: the pressed button must stop spinning, but there is
        # nothing to add to the core's own start message.
        await _notify(target, None)

    started_at = None
    timed_out = False
    # Initialised before the run: the accounting tail reads both even if the
    # run never started (the publisher lookup is the one await that sits in
    # front of the `try`).
    usage = {}
    ok = False
    # Built before the run so its delivery artifacts (telegra.ph links, report
    # files) can be read afterwards and stored in the summary history.
    publisher = await _run_publisher(ops_channel, bot, owner_id, origin)
    # Is the FIRST (trial) summary the reason for the cut? Then the number the
    # question names is the demo ceiling, not the balance, and a newcomer must
    # be told so — otherwise «осталось 200» reads as «мой лимит 200» (owner's
    # rule, 03.12.2026). The line rides ABOVE `sum.truncate`, on both the note
    # and the hold question.
    demo_cap = (first_cap if first_cap is not None
                and (access.messages_left is None
                     or first_cap <= access.messages_left) else None)

    def quota_note(requested, kept):
        """The ONE wording of the cut, with the trial-cap line when it applies."""
        body = t("sum.truncate", requested=requested, left=kept,
                 msg=i18n.msg_word(requested))
        if demo_cap is not None:
            body = t("sum.first_cap_note", cap=demo_cap) + "\n\n" + body
        return body
    # «The chat is connected, but there is nothing to read in it»: the core's
    # own answer to an empty read is a bare «не найдено сообщений», which a guest
    # who just added the chat reads as «сломалось» and answers by deleting and
    # re-adding it (07.12.2026). The sentence lives in i18n; the core prints what
    # it is given (`main.run_analysis::empty_text`).
    empty_notice = i18n.text(
        await i18n.lang_for_user(db, owner_id), "sum.empty_read",
        chat=escape_html(chat_name))
    try:
        async with semaphore:
            started_at = datetime.now(timezone.utc)
            # Язык чата для обвязки отчёта: его узнаёт ядро (оно читает
            # сообщения) и возвращает через этот словарь-приёмник. Нужен для
            # публикации в исходный чат — там шапка идёт на языке чата.
            report_meta = {}
            excluded = await db.list_filters(owner_id, chat_id, "excluded")
            priority = await db.list_filters(owner_id, chat_id, "priority")
            try:
                ok = await asyncio.wait_for(
                    engine.run_summary(
                        core, reader, chat_name, chat_id, username, parsed,
                        publisher,
                        role, excluded=excluded, priority=priority,
                        usage_sink=usage,
                        report_meta=report_meta,
                        delivery=await db.get_delivery(owner_id),
                        post_to_source=publish_source,
                        max_messages=cap,
                        truncation_markup=lambda missing: _quota_topup_kb(cfg, missing=missing),
                        min_messages=minimum,
                        # A mention has no send screen: the person asked from
                        # a chat and never sees the period's size, so a quiet
                        # period is worth one line in the DM. UI time periods
                        # already ask (`sum.small_period`), and a campaign or a
                        # schedule reports its numbers elsewhere.
                        warn_few=origin == "mention",
                        # The ONE wording of the quota note lives in i18n
                        # (`sum.truncate`) and is used by the send screen too:
                        # the core takes the numbers, the service takes the
                        # sentence — in the user's own language. A count request
                        # was already confirmed on the send screen, and a
                        # confirmed «continue» was asked by the hold question;
                        # both get no note here (None).
                        truncation_text=(
                            None if (count_known or truncation_confirmed)
                            else quota_note),
                        resume_key=hold_key,
                        hold_truncation=hold,
                        trim_reused=reuse_trim,
                        empty_text=empty_notice,
                        reply_markup=reply_markup,
                        forum_topic_id=forum_topic_id),
                    timeout=cfg.summary_timeout_sec)
            except asyncio.TimeoutError:
                # Backstop for a run that looks alive but never finishes. The
                # core arms its own deadline from the time estimate
                # (main.RUN_DEADLINE_*); this one covers the case where that
                # never fires (a gateway trickling bytes defeats every read
                # timeout — incident 2026-11-16, a scheduled run hung two
                # hours). Not a crash: the notice below says a limit was hit.
                timed_out = True
                ev(f"summary timeout user_id={owner_id} chat_id={chat_id} "
                   f"origin={origin} limit={cfg.summary_timeout_sec}s")
                await _record(db, owner_id, "summary_timeout",
                              f"{chat_name} {period} > "
                              f"{cfg.summary_timeout_sec}s ({origin})")
                ok = False
            except Exception as exc:
                # A raise from the core is usually a bug — but not always. The
                # FIRST thing the core does is read the chat, and Telegram
                # refuses to serve the history of a chat the account is no
                # longer in (`ChannelPrivateError` and friends). That is not a
                # crash: no message was read, so no model was called and no
                # token was spent — the run must be refused in the owner's own
                # words and the chat must stop pretending it is readable
                # (26.11.2026). Everything else keeps the traceback and the
                # alert.
                klass = classify_error(exc)
                if klass in (CHAT_BANNED, CHAT_FORBIDDEN, CHAT_GONE):
                    ev(f"summary chat unreadable user_id={owner_id} "
                       f"chat_id={chat_id} reader={reader_key} class={klass} "
                       f"origin={origin}")
                    await _record(db, owner_id, "summary_denied",
                                  f"chat {chat_id} unreadable ({klass}, "
                                  f"{origin})")
                    # The mark and the publication switch: nothing is posted
                    # into a chat whose history we cannot read, and the list
                    # shows the red cross until the daily look clears it.
                    await db.mark_chat_left(owner_id, chat_id)
                    await db.upsert_membership(
                        reader_key, int(chat_id),
                        username=membership["username"],
                        title=membership["title"], join_state="failed")
                    notice = t("run.chat_unavailable",
                               chat=escape_html(chat_name))
                    await _tell_user(bot, target, owner_id, notice, origin,
                                     reply_markup=connect_help_kb())
                    await _tell_scheduled(runner_state, bot, db, owner_id, chat_id, origin,
                                          "chat_unavailable",
                                          "run.chat_unavailable",
                                          chat=escape_html(chat_name),
                                          reply_markup=connect_help_kb())
                    _set_outcome(outcome, "chat_unavailable")
                    ok = False
                else:
                    logging.getLogger("chatsum.runner").exception(
                        "summary crashed user_id=%s chat_id=%s", owner_id, chat_id)
                    await _record(db, owner_id, "summary_error",
                                  f"{chat_name} {period} {type(exc).__name__}: "
                                  f"{exc}"[:EVENT_DETAIL_MAX])
                    await alert_service.notify(
                        "crash", user_id=owner_id,
                        user_label=await _subject_label(db, owner_id),
                        dedup_key=f"crash:{owner_id}",
                        fields={"chat": chat_name, "period": period},
                        diagnostics=_diagnostics([
                            ("chat", chat_name),
                            ("chat_id", chat_id),
                            ("period", period),
                            ("origin", origin),
                            ("reader", reader_key),
                            ("user", await _subject_label(db, owner_id)),
                        ]) + "\n\n" + traceback.format_exc())
                ok = False
    finally:
        runner_state.active_runs.pop(owner_id, None)
        runner_state.busy_told.discard(owner_id)

    # The charge below must land BEFORE the owner's slot is released (the
    # `try/finally` that wraps this whole tail): the next queued press re-reads
    # the budget right after it claims the slot, and must see what this run
    # spent.
    try:
        day = quota.day_key()
        if not ok:
            held = dict(usage.get("hold_truncation") or {})
            too_few = dict(usage.get("too_few") or {})
            if held:
                # The period is bigger than the quota: the run stopped before
                # the model (nothing charged, no tokens), and the user decides.
                # The read is kept under `hold_key` for «continue».
                await _ask_truncation(
                    runner_state, cfg, bot, owner_id, target, origin,
                    chat_id=chat_id, period=period, parsed=parsed,
                    resume_key=hold_key,
                    forum_topic_id=forum_topic_id,
                    forum_topic_title=forum_topic_title,
                    requested=int(held.get("requested") or 0),
                    kept=int(held.get("kept") or 0),
                    demo_cap=demo_cap,
                    top_id=held.get("top_id"),
                    trim_reused=bool(reuse))
                await _record(db, owner_id, "summary_held",
                              f"{chat_name} {held.get('kept')} of "
                              f"{held.get('requested')} ({origin})")
                _set_outcome(outcome, "truncation_asked")
            elif too_few:
                # The budget cut the digest below the internal floor: the core
                # stopped before the model. The user is told only the shortfall
                # to his own request, never the floor (owner's rule, 02.12.2026).
                requested = int(too_few.get("requested") or 0)
                kept = int(too_few.get("kept") or 0)
                missing = max(0, requested - kept)
                await _record(db, owner_id, "summary_denied",
                              f"too few: {kept} of {requested} ({origin})")
                _set_outcome(outcome, "too_few")
                await _tell_user(
                    bot, target, owner_id,
                    t("run.too_few_messages", requested=requested, left=kept,
                      msg=i18n.msg_word(requested), missing=missing),
                    origin, reply_markup=_quota_topup_kb(cfg, missing=missing))
                lang = await i18n.lang_for_user(db, owner_id)
                await _tell_scheduled(
                    runner_state, bot, db, owner_id, chat_id, origin, "too_few",
                    "run.too_few_messages", requested=requested, left=kept,
                    msg=i18n.msg_word_for(lang, requested), missing=missing,
                    reply_markup=_quota_topup_kb(cfg, missing=missing))
            else:
                try:
                    await bot.send_message(owner_id,
                                           t("run.timeout" if timed_out
                                             else "run.failed"))
                except Exception as exc:
                    ev(f"summary notice failed user_id={owner_id}: "
                       f"{type(exc).__name__}")

        # Token accounting: фактический расход от провайдера (usage_sink).
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or 0)
        errors = len(usage.get("errors") or [])
        messages = int(usage.get("messages") or 0)
        # What the user actually pays for: the messages of the parts that made it
        # into the summary (see charged_messages).
        charged = charged_messages(usage)
        try:
            if ok:
                await db.increment_usage(owner_id, day)
                # Message quota: charged only for a clean run (the summary the user
                # can read in the bot), never for a failed one — and only for the
                # messages that reached that summary: a part the provider refused
                # is not summarised, so it is not billed either.
                if charged:
                    await db.add_messages_used(owner_id, charged)
            if prompt or completion or total or errors:
                await db.add_token_usage(owner_id, day, prompt, completion, total,
                                         runs=1 if ok else 0, errors=errors)
        except Exception as exc:
            ev(f"accounting failed user_id={owner_id}: {type(exc).__name__}")

        if ok:
            # Снимок доставки: «📤 Отправить саммари в чат» под готовым саммари берёт текст
            # отсюда — он строится один раз, пока publisher ещё доступен.
            payload = publication_payload(chat_name,
                                          report_meta.get('chat_lang', 'ru'),
                                          publisher,
                                          forum_topic_id=forum_topic_id)
            await _record_history(db, owner_id, chat_id, period, publisher,
                                  pub_payload=payload, messages=messages)
            if cfg.rag_enabled and getattr(runner_state, "rag_queue", None):
                # Every chat has RAG by default: the first successful summary
                # builds its archive, later ones append new messages in the
                # low-priority queue. Never await the indexing here.
                runner_state.rag_queue.enqueue(owner_id, chat_id)
            if origin in ("ui", "mention"):
                # The owner ran this summary himself, so it is not «new» to him:
                # only a scheduled run leaves the chat's 🔥 badge standing.
                try:
                    await db.mark_chat_seen(owner_id, chat_id)
                except Exception as exc:
                    ev(f"mark seen failed user_id={owner_id}: {type(exc).__name__}")
            if publish_source:
                # Авто-публикация планового саммари владельца сервиса (галка чата):
                # тот же путь, что у кампании.
                status = await publish_to_source(alert_service, runner_state, cfg, db, readers, owner_id,
                                                 chat_id, payload, source="auto",
                                                 delayed=(origin == "schedule"),
                                                 publish_cache=publish_cache,
                                                 inline_cache=inline_cache)
                _set_outcome(outcome, publish=status)
                # No DM line on purpose: `publish_to_source` already raised an
                # alert with the chat, the error class and the reason (`_alert`),
                # and publish kinds are delivered to the ops group's «Сбои
                # запусков» topic (`service/alerts.py`, OPS_KINDS). Two messages
                # about one failed post was exactly the duplication to remove.

        duration = (datetime.now(timezone.utc)
                    - (started_at or datetime.now(timezone.utc))).total_seconds()
        # Full API error texts: the core collects them in `usage_sink['errors']`
        # (main.create_summary). They are kept verbatim for observation; the caller
        # may shorten the cap later (EVENT_DETAIL_MAX).
        error_text = _error_detail(usage.get("errors") or [])
        if error_text:
            await _record(db, owner_id, "summary_error",
                          f"{chat_name} {period}: {error_text}")
        # What the user really has left, read AFTER the charge: the verdict
        # taken at the start (or even at the slot) is one write behind.
        try:
            left = quota.access_verdict(await db.get_user(owner_id),
                                        is_admin).messages_left
        except Exception as exc:
            ev(f"quota left lookup failed user_id={owner_id}: "
               f"{type(exc).__name__}")
            left = (None if access.messages_left is None
                    else max(0, int(access.messages_left) - charged))

        if ok and first_summary and not cfg.is_admin(owner_id):
            # ONE short ad for the share mechanic, right after the first result and
            # never again (owner's rule, 29.11.2026): the buttons under the digest
            # name the reward, but a newcomer does not read them as an offer. It
            # goes through `guest_talk`, so the owner sees his copy in «Переписка».
            percent = int(cfg.share_bonus_percent or 0)
            if percent > 0:
                try:
                    await guest_talk.to_guest(
                        ops_channel, cfg, db, bot, owner_id,
                        t("share.hint", percent=percent))
                except Exception as exc:
                    ev(f"share hint failed user_id={owner_id}: "
                       f"{type(exc).__name__}")
            # The funnel's last step, for the same reason the connect lines go to
            # «Гости»: the first result is the only honest measure of whether the
            # onboarding works (24.11.2026). Sent after the charge, so the numbers
            # are the ones the user really has left.
            left_word = ("лимит не ограничен" if left is None
                         else f"осталось {left}")
            who = await _subject_label(db, owner_id)
            try:
                await ops_channel.notify_guests(
                    bot, cfg,
                    f"✅ {escape_html(who)} сделал первое саммари «{chat_name}» — "
                    f"{charged} сообщений, {left_word} ({origin}).")
            except Exception as exc:
                ev(f"first summary notice failed user_id={owner_id}: "
                   f"{type(exc).__name__}")

        # ── admin alerts: problems the user cannot fix himself ────────────────
        # Everything here is a no-op when the alert service is not configured
        # (service/alerts.py) or the class is switched off in BOT_ALERT_KINDS.
        subject = await _subject_label(db, owner_id)
        truncated = dict(usage.get("truncated") or {})
        # The first-run ceiling is our own onboarding decision, not a shortage
        # the owner must look at: the guest gets the same «✂️ урезано» note in
        # the DM, and the alert would only repeat it. A quota tighter than the
        # ceiling is still a real shortage and stays reported.
        first_cap_binding = (first_cap is not None
                             and (access.messages_left is None
                                  or int(access.messages_left) >= first_cap))
        if (truncated and not first_cap_binding and not truncation_confirmed
                and should_alert_truncation(cfg, origin, parsed)):
            await alert_service.notify(
                "truncation", user_id=owner_id, user_label=subject,
                dedup_key=f"truncation:{owner_id}",
                fields={"kept": truncated.get("kept"),
                        "requested": truncated.get("requested"),
                        "period": period, "origin": origin,
                        "left": "∞" if left is None else left},
                diagnostics=_diagnostics([
                    ("chat", chat_name),
                    ("chat_id", chat_id),
                    ("period", period),
                    ("origin", origin),
                    ("reader", reader_key),
                    ("model", usage.get("model")),
                    ("provider", usage.get("provider")),
                    ("requested messages", truncated.get("requested")),
                    ("analysed messages", truncated.get("kept")),
                    ("budget left", "unlimited" if left is None else left),
                ]))
        error_texts = [str(text).strip() for text in (usage.get("errors") or [])
                       if str(text).strip()]
        reserve = dict(usage.get("reserve") or {})
        if reserve:
            await alert_service.notify(
                "llm_reserve", user_id=owner_id, user_label=subject,
                dedup_key=f"llm_reserve:{reserve.get('from')}",
                fields={"provider": reserve.get("provider") or "?",
                        "model": reserve.get("model") or "?",
                        "from_provider": reserve.get("from") or "?"},
                diagnostics=_diagnostics([
                    ("chat", chat_name),
                    ("chat_id", chat_id),
                    ("origin", origin),
                    ("reader", reader_key),
                    ("role", role),
                    ("provider", reserve.get("from")),
                    ("reserve provider", reserve.get("provider")),
                    ("reserve model", reserve.get("model")),
                ]))
            ev(f"model reserve user_id={owner_id} chat_id={chat_id} "
               f"role={role} from={reserve.get('from')} "
               f"to={reserve.get('provider')}/{reserve.get('model')}")
        if error_texts:
            provider = usage.get("provider") or ""
            await alert_service.notify(
                f"llm_{llm_error_class(error_texts)}", user_id=owner_id,
                user_label=subject, dedup_key=f"llm:{provider or 'unknown'}",
                fields={"provider": provider or "?",
                        "model": usage.get("model") or "?"},
                diagnostics=_diagnostics([
                    ("chat", chat_name),
                    ("chat_id", chat_id),
                    ("period", period),
                    ("origin", origin),
                    ("reader", reader_key),
                    ("provider", provider),
                    ("model", usage.get("model")),
                    ("errors", len(error_texts)),
                ]) + "\n\n" + "\n---\n".join(error_texts[:5]))

        # The journal keeps both numbers when they differ: `messages` is what the run
        # sent to the model, `charged` is what the user paid for (a part refused by
        # the provider is not billed — see charged_messages).
        billed_note = "" if charged == messages else f" charged={charged}"
        ev(f"summary done user_id={owner_id} chat_id={chat_id} reader={reader_key} "
           f"role={role} origin={origin} period={period} ok={ok} tokens={total} "
           f"messages={messages}{billed_note} time={duration:.0f}s")
        await _record(db, owner_id, "summary_done",
                      f"{chat_name} {period} ok={ok} messages={messages}{billed_note} "
                      f"left={'unlimited' if left is None else left} "
                      f"tokens={total} errors={errors} time={duration:.0f}s "
                      f"({origin})")
        return ok
    finally:
        runner_state.active_summaries.discard(owner_id)


def _error_detail(errors) -> str:
    """Journal text of the core's API errors (verbatim, bounded)."""
    parts = [str(error).strip() for error in errors]
    return " | ".join(part for part in parts if part)[:EVENT_DETAIL_MAX]


async def _record(db, owner_id: int, kind: str, detail: str) -> None:
    try:
        await db.log_event(owner_id, kind, detail)
    except Exception as exc:
        ev(f"journal write failed kind={kind}: {exc}")


# Priority of the model-error classes: the first one that matched decides the
# alert kind (a dead key is more actionable than a transient backend hiccup).
LLM_CLASS_ORDER = ("auth", "quota", "transient", "other")


def llm_error_class(error_texts) -> str:
    """The most actionable class among the core's error texts."""
    classes = {main.classify_llm_error(text) for text in error_texts or ()}
    for name in LLM_CLASS_ORDER:
        if name in classes:
            return name
    return "other"


def should_alert_truncation(cfg, origin: str, parsed: dict) -> bool:
    """True when the cap happened without asking the user.

    A count period asks «урезано, Продолжить?» in the UI, so that cap is the
    user's own decision; a time period is capped silently and a scheduled run is
    never asked. `BOT_ALERT_TRUNCATION_SILENT_ONLY=0` alerts on every cap.

    A campaign run never asks either, but its cap is BY DESIGN (the plan's
    `max_messages` is the cost ceiling of every post): telling the admin once
    per chat would bury the alerts that matter under a thousand identical
    lines, so campaign runs stay out of this signal and the report carries the
    numbers instead.
    """
    if not cfg.alert_truncation_silent_only:
        return True
    if origin == "campaign":
        return False
    return origin == "schedule" or not (parsed or {}).get("limit")


async def _ask_truncation(runner_state, cfg, bot, owner_id, target, origin, *, chat_id,
                          period, parsed, resume_key, requested, kept,
                          forum_topic_id=None, forum_topic_title=None,
                          demo_cap=None, trim_reused=False,
                          top_id=None) -> None:
    """The question under a HELD run: continue with N, or cancel.

    The period turned out bigger than the quota, so the model was not called
    yet. Reuses the ONE wording of the cut (`sum.truncate`), with the trial-cap
    line above it when the FIRST summary is the reason (`demo_cap`), and the
    same two buttons as the count-request screen («❌ Отмена» /
    «✅ Продолжить (N)»), plus the top-up. The answer comes back through
    `truncyes` / `truncno` (service/ui.py).

    The read (under `resume_key`) is registered for reuse: a shorter period or
    fewer messages after «Отмена» must not walk the chat's history again.
    """
    runner_state.pending_truncation[int(owner_id)] = {
        "chat_id": int(chat_id), "period": period,
        "parsed": dict(parsed or {}), "resume_key": resume_key,
        "requested": int(requested), "kept": int(kept),
        "forum_topic_id": forum_topic_id,
        "forum_topic_title": forum_topic_title,
        "trim": bool(trim_reused),
        "started": _clock_now(),
    }
    shape = _request_shape(parsed)
    if shape is not None and resume_key:
        runner_state.held_reads[(int(owner_id), int(chat_id))] = {
            "key": resume_key, "shape": shape, "size": int(requested),
            "chat_id": int(chat_id), "topic": forum_topic_id,
            "top_id": top_id, "ts": time.monotonic()}
    rows = []
    topup = _quota_topup_kb(cfg, missing=max(0, int(requested) - int(kept)))
    if topup is not None:
        rows.extend(topup.inline_keyboard)
    rows.append([
        InlineKeyboardButton(text=t("common.cancel_button"),
                             callback_data="truncno"),
        InlineKeyboardButton(text=t("sum.continue", remaining=int(kept)),
                             callback_data="truncyes")])
    body = t("sum.truncate", requested=int(requested), left=int(kept),
             msg=i18n.msg_word(int(requested)))
    if demo_cap is not None:
        body = t("sum.first_cap_note", cap=demo_cap) + "\n\n" + body
    await _tell_user(bot, target, owner_id, body, origin,
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def continue_truncation(core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, owner_id: int,
                              *, publish_cache, inline_cache) -> bool:
    """«✅ Продолжить (N)» on a held run: finish it on the messages already read.

    The SAME `resume_key` makes the core take the collected messages from its
    resume cache instead of reading the chat again — the whole reason the run
    was held instead of cut. `trim_reused` keeps cutting a reuse to the request
    it was reused FOR; `truncation_confirmed` keeps the quota note away: the
    user was asked once, here.
    """
    pending = runner_state.pending_truncation.pop(int(owner_id), None)
    if not pending:
        return False
    # The read is consumed by this run: it must not be reused again as if it
    # were still a fresh, unspent read.
    runner_state.held_reads.pop((int(owner_id), int(pending["chat_id"])), None)
    return await run_for_owner(
        core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, owner_id,
        int(pending["chat_id"]),
        dict(pending["parsed"]), origin="ui", publish=False,
        forum_topic_id=pending.get("forum_topic_id"),
        forum_topic_title=pending.get("forum_topic_title"),
        max_messages=int(pending["kept"]),
        resume_key=pending.get("resume_key"),
        trim_reused=bool(pending.get("trim")),
        truncation_confirmed=True, publish_cache=publish_cache,
        inline_cache=inline_cache)


async def _record_history(db, owner_id: int, chat_id: int, period: str,
                          publisher, pub_payload: dict = None,
                          messages: int = 0) -> None:
    """Stores a finished summary for the UI «История саммари» (best effort).

    Delivery is the source of truth for what the user got: the telegra.ph
    pages the publisher sent and the report document, if any. A temporary
    report is deleted right after sending, so only surviving files are kept.
    History must never break a run: any failure is logged and swallowed.

    `pub_payload` — the share snapshot (see `publication_payload`); it goes into
    the row as JSON so the share buttons work after a restart too. `messages` is
    what this run charged the owner: the share refund returns half of it.
    """
    links, files = _delivered_artifacts(publisher)
    # The rich format keeps an on-disk copy that is not a delivery artifact
    # (the summary went as a message): the history still needs its path.
    for path in getattr(publisher, "history_files", []) or []:
        if path not in files and os.path.exists(path):
            files.append(path)
    try:
        await db.add_summary(owner_id, chat_id, period=period,
                             links="\n".join(links) or None,
                             file_path=files[-1] if files else None,
                             pub_payload=(json.dumps(pub_payload, ensure_ascii=False)
                                          if pub_payload else None),
                             messages=int(messages or 0))
    except Exception as exc:
        ev(f"summary history write failed user_id={owner_id}: {type(exc).__name__}")


# ── scheduled refusals the owner can act on ──────────────────────────────
# A scheduled run keeps quiet about its refusals (`_tell_user`): its owner did
# not ask just now. Two of them are different — an exhausted budget and a chat
# the reader is not in — because the owner can fix both, and silence means a
# digest that simply stops arriving with no explanation. The window below keeps
# that honest: an exhausted budget refuses EVERY fire, so a schedule that runs
# hourly would otherwise turn one problem into a flood of identical messages.
SCHEDULE_NOTICE_INTERVAL_SEC = 24 * 3600


def _schedule_notice_due(runner_state, owner_id: int, chat_id: int, kind: str,
                         now: float = None) -> bool:
    """True when this scheduled refusal has not been reported within the window.

    In-memory on purpose: the record is a courtesy reminder, not bookkeeping —
    a restart may show it once more, which is cheaper than a table for it.
    Tests pass `now` to walk time without sleeping. Pure.
    """
    now = time.monotonic() if now is None else now
    key = (int(owner_id), int(chat_id), str(kind))
    last = runner_state.schedule_notice_last.get(key)
    if last is not None and now - last < SCHEDULE_NOTICE_INTERVAL_SEC:
        return False
    runner_state.schedule_notice_last[key] = now
    return True


async def _tell_scheduled(runner_state, bot, db, owner_id: int, chat_id: int, origin: str,
                          kind: str, key: str, reply_markup=None,
                          reason_key: str = None, **fmt) -> None:
    """One message about a scheduled run refused before it did any work.

    Skipped for anything but a scheduled run (a user press speaks through
    `_tell_user` right next to it) and while the window of
    `_schedule_notice_due` is open. The wording is built in HIS language: a
    background task carries no Telegram locale, so only the hand-picked
    language is known (`i18n.lang_for_user`). Best-effort — a blocked bot must
    not break the run that was refused.
    """
    if origin != "schedule" or not _schedule_notice_due(runner_state, owner_id, chat_id, kind):
        return
    lang = await i18n.lang_for_user(db, owner_id)
    if reason_key:
        # The sentence is built in HIS language, not in the caller's context:
        # a background task carries no Telegram locale at all.
        fmt["reason"] = i18n.text(lang, reason_key)
    try:
        await bot.send_message(owner_id, i18n.text(lang, key, **fmt),
                              reply_markup=reply_markup)
    except Exception as exc:
        ev(f"schedule notice failed user_id={owner_id}: {type(exc).__name__}")
        return
    await _record(db, owner_id, "schedule_notice",
                  f"{kind} chat={chat_id} ({key})")


def in_flight_counts(runner_state) -> tuple[int, int]:
    """`(summaries+indexing, publications)` still running — restart drain.

    Separate sets: summary calls (`in_flight`), RAG indexing jobs
    (`index_in_flight`) and a publication the owner asked for with the
    «Опубликовать» button (`publish_in_flight`). All are work already under way
    that a session close would damage; indexing does not share the summary
    slots, so it cannot block or release them.
    """
    return (len(runner_state.in_flight)
            + len(getattr(runner_state, "index_in_flight", ())),
            len(runner_state.publish_in_flight))


async def wait_for_running(runner_state, seconds: float, step: float = 1.0) -> int:
    """Waits until nothing is in flight; returns how many are left (0 = done).

    Used at shutdown (`bot_service.py`): a run already under way is money and
    minutes spent, and killing it leaves the user with «⌛ Начинаю анализ…» and
    nothing else. Counted by `IN_FLIGHT` and `PUBLISH_IN_FLIGHT`: whole calls,
    including the accounting and the history snapshot that follow the core run,
    and the source-chat copies the «Опубликовать» button asks for. The wait is
    bounded on purpose: systemd kills the process after its
    `TimeoutStopSec`, and one summary must not hold the whole service hostage.
    """
    deadline = time.monotonic() + max(0.0, float(seconds))
    while (runner_state.in_flight
           or runner_state.publish_in_flight
           or getattr(runner_state, "index_in_flight", None)):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        await asyncio.sleep(min(max(float(step), 0.01), left))
    return sum(in_flight_counts(runner_state))


async def _tell_user(bot, target, owner_id: int, text: str, origin: str,
                     reply_markup=None) -> None:
    """One status line the user must actually see (refused / already running).

    Sent as a chat message, not as a callback toast: a toast fades in seconds,
    and a run started by a TYPED period value has no callback to answer at all.
    That is how «the reader account is not in the chat yet» once came out as
    nothing but one log line — the user saw silence. The pressed button, if any,
    is answered separately so it stops spinning.

    Scheduled runs keep quiet (same as their failure notice): their owner did
    not ask just now, and a chat that is not readable would otherwise message
    him at every fire.
    """
    if origin in ("ui", "mention"):
        try:
            await bot.send_message(owner_id, text, reply_markup=reply_markup)
        except Exception as exc:
            ev(f"summary notice failed user_id={owner_id}: {type(exc).__name__}")
    await _notify(target, None)


async def _notify(target, text: str) -> None:
    """Best-effort UI reply; a stale callback query must not raise.

    `text=None` only stops a pressed button spinning — a plain message has
    nothing to answer then (`Message.answer(None)` is a request Telegram
    rejects), and a scheduled run has no target at all.
    """
    if target is None or (text is None and not isinstance(target, CallbackQuery)):
        return
    try:
        answer = target.answer
        await answer(text)
    except Exception as exc:
        ev(f"summary notice failed: {type(exc).__name__}")


