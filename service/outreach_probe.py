"""Outreach content probes, topic rescans and verify/gate notices."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import random
import re
import time
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import main
from telethon import functions
from telethon.tl import types as tl_types
from service import (alerts, engine, ops, plan as plan_mod, probe, publish,
                     quota, refs, restriction)
from service import runner
from service.scheduler import parse_limit
from service.htmlsafe import escape_html
from service.outreach_report import (message_link, reply_line,  # noqa: F401
                                    _report_note_parts, joined_block, _row_value,
                                    _chat_name, _probe_snapshot, report_plan,
                                    _gone_line, joined_report_messages)
from service.outreach_common import (ev, facade_attr, due_stamp,
                                     first_post_pause, hours_since, now_stamp,
                                     paused)

# ── the verify step: a chat that mutes new members ───────────────────────────
# Many large public chats install an anti-spam bot: a new member is muted until
# he passes a captcha, and is kicked if he does not. Our account cannot post
# until then — and must not try, because a failed send there is exactly the
# pattern the bot is looking for. The owner passes the check BY HAND in his own
# Telegram client (the captcha message is already delivered to the account), so
# this step only has to (a) notice the mute, (b) tell him, (c) look again later.
#
# The numbers describe how such bots behave, not a preference: they are module
# constants, not configuration.
VERIFY_FIRST_DELAY_SEC = 120.0   # let the anti-bot mute us before looking
VERIFY_RETRY_SEC = 900.0         # how often to look again (15 min)
# Still muted and not kicked: how long to keep waiting. A newcomer's write ban
# lasts from an hour to several days, and the owner does not pass every captcha
# the same day; a week is the ceiling (owner's rule, 1.12.2026).
# `BOT_VERIFY_GIVE_UP_HOURS` overrides this default.
VERIFY_GIVE_UP_HOURS = 168.0
# One batched reminder per this many seconds, not per chat. An hour was right
# while the window was six hours; with two days it would be forty-eight
# messages about the same captchas, and the owner passes them about once a day.
VERIFY_NOTICE_SEC = 6 * 3600.0
VERIFY_NOTICE_LIST_MAX = 20      # chats named in one reminder


def verify_window_hours(cfg) -> float:
    """How long a muted chat waits for the owner to pass its check."""
    value = float(getattr(cfg, "verify_give_up_hours", 0) or 0)
    return value if value > 0 else VERIFY_GIVE_UP_HOURS


# How often a muted chat is asked again, from the very first one (owner's rule,
# 26.11.2026): he passes such checks about once a day, so fifteen-minute or
# hourly looks changed nothing and only spent the account's requests — two days
# of six-hour looks is eight questions per chat instead of two hundred.
VERIFY_LOOK_HOURS = 6.0


# A chat that threw us out BEFORE we ever posted: `gate`. Not «closed», but the
# usual gate of a large chat — a new account is muted or kicked until a human
# passes its check, and `can_write` answers «left» for both a kick and a mute
# the pre-flight could not read (measured 26.11.2026: 66 of 67 such verdicts
# arrived before the first post). Own reason and own re-check, because the two
# cases need different words on the operator's list.
GATE = "gate"
LEFT = "left"
GATE_RECHECK_HOURS = 48.0
GATE_LOOK_HOURS = 24.0           # how often a gate chat is asked about
# A look that could not even resolve the chat («unknown»: the account is not a
# member, so Telegram gives no handle on the id). Twelve hours is plenty — the
# owner works these chats by hand, not within the hour (26.11.2026).
GATE_UNKNOWN_HOURS = 12.0


def gate_window_hours(cfg) -> float:
    """How long `gate` chats get the DAILY look before the ordinary one."""
    value = float(getattr(cfg, "gate_recheck_hours", 0) or 0)
    return value if value > 0 else GATE_RECHECK_HOURS

# A chat the account cannot even FIND is retried before it is called dead.
# «Cannot resolve» is OUR lookup failing (a cold peer cache after a restart, a
# hiccup in the dialog pass), not Telegram saying the chat is gone — and the
# run path trusts the target's state, so one such hiccup used to throw a working
# chat out of the rotation for good (17.11: five chats that had already posted
# were blocked as `entity_unresolved`, and the admin's work list filled with
# chats we were actually in). Only what Telegram NAMES is terminal; a plain
# lookup failure is retried 24 times, 15 minutes apart (six hours).
ENTITY_GIVE_UP_ATTEMPTS = 24
ENTITY_TERMINAL_CLASSES = (publish.CHAT_GONE, publish.CHAT_BANNED)

# A chat set aside for a reason that CAN change is looked at once a day, so the
# admin's work list empties itself: the owner joins the chat by hand (that is
# what the list is for), and the entry has to leave without him telling the
# service. Only recoverable reasons qualify — a mute that expires, a chat that
# refused to publish, a lookup that failed, or a target that claims to be joined
# while the membership record says otherwise (`not_member`: a disagreement the
# daily look heals, because a successful check writes the record back). A dead
# reference is not re-checked: `username_not_found`, `bad_ref`, `no_chat_id`,
# `left:`, `pending_gave_up` and `pending_invite` are verdicts, and asking again
# every day would only hide them.
#
# `pending_gave_up` is recoverable since 21.11.2026: the owner works through the
# manual list and joins such a chat himself (`@campaignreader`), and the daily look is
# what returns it to the rotation — without it the join he made would change
# nothing, the target staying blocked for ever with «заявку не одобрили». An
# unanswered request is not a dead reference: the chat is alive and the admins
# simply never answered.
BLOCKED_RECHECK_HOURS = 24.0
RECOVERABLE_BLOCK_ERRORS = ("verify_timeout:", "publish_blocked",
                            "entity_unresolved", "not_member",
                            # The owner left the chat by hand (presence sweep,
                            # 22.11.2026). One cheap look a day is what brings
                            # it back if he walks in again — the campaign never
                            # joins a chat on its own.
                            "pending_gave_up", "left:by_owner",
                            # The gate window is over (`gate_timeout:`): the chat
                            # stays set aside, but one look a day is cheap and a
                            # mute that lasts a week (a chat that restricts new
                            # members until a date) must not cost us the chat for
                            # ever (26.11.2026).
                            "gate_timeout:",
                            # The chat's anti-spam bot muted the account until a
                            # date (`restriction.PREFIX`): the mute ends by
                            # itself, so one look a day brings the chat back
                            # (2.12.2026, «Тотал Футбол»).
                            "muted_until:")
# `publish_removing` is deliberately NOT here since 22.11.2026: a chat that
# deleted our digest is not served again (the owner's rule), the target is left
# for good and the account leaves the chat (`db.list_outreach_to_leave`) — a
# daily look would only ask the same chat again every morning.


# A chat whose own anti-spam bot has called us spam TWICE (owner's rule,
# 3.12.2026): the first mute is a pause until its date, the second is a verdict.
# It is deliberately NOT recoverable — the daily look must not bring such a chat
# back for a third digest — and the leave step takes the account out.
ANTISPAM_STOP = "antispam_stop"


def recoverable_block(error) -> bool:
    """True when a `blocked` target is worth looking at again tomorrow."""
    text = str(error or "")
    return any(text.startswith(prefix) for prefix in RECOVERABLE_BLOCK_ERRORS)

# The content probe (service/probe.py): how much of a chat to read before
# deciding whether a digest belongs there, and how much text to hand the model
# when the arithmetic is not sure. One read and, for the ambiguous middle, one
# small request — the point is a cheap judgement, not a second summary.
# Verdicts that mean "a digest does not belong here": a listing board and a
# UKRAINIAN chat (the only language the campaign does not serve — every other
# one gets the digest in its own language, `probe.VERDICT_FOREIGN` means
# Ukrainian since 21.11.2026). A forum used to be refused here too; now it is
# served by its liveliest topic (docs/chat_select.md), and `VERDICT_TOPICS` only
# survives for the case "a forum with no open topic to serve".
UNSUITABLE_VERDICTS = (probe.VERDICT_BOARD, probe.VERDICT_FOREIGN)
PROBE_SAMPLE = 200
# The verdict ask answers JSON with 2-3 themes and their examples. The old
# two-line answer needed 400 tokens; a JSON cut mid-answer is unparsable, and
# two failed attempts would leave the chat to the arithmetic (29.11.2026).
PROBE_MAX_TOKENS = 700
PROBE_TIMEOUT_SEC = 60.0
# The fit-score answer carries a reason and a risk list, and a budget sized for
# a two-line verdict cut it mid-JSON (18.11: two chats stamped «ответ не в
# формате JSON» with an empty score). Paid only by `score_tick`.
SCORE_MAX_TOKENS = 700

# A forum: which topic the campaign posts into (owner's rule, 22.11.2026).
# Telegram hands the topics ordered by their LAST message and with no message
# count at all, so «the busiest topic» is not an answer the API gives — the old
# rule (take the freshest) once chose «Правила» and «КУПЛЮ/ПРОДАМ» as digests'
# home. The choice is made on evidence instead, and it is the DISCUSSION that
# ranks a topic, not its size: every candidate is sampled once, the coefficient
# is the share of messages that answer another message (quoting), and the four
# topics with the highest coefficient are the candidates; the first of them
# that does not read as a board is served. Size is only the tie-break, because
# a huge feed of one-way posts is exactly what a digest is NOT for — but a
# topic too quiet to fill the post window is no candidate at all
# (`TOPIC_MIN_VOLUME`). Nothing suitable → no post today, the chat stays joined
# and the choice is retried on the next interval. «General» (id 1) is the
# topic-less feed the old behaviour landed in: skipped on purpose.
FORUM_TOPICS_PAGE = 100
TOPIC_SCAN = 6          # topics sampled per forum (by recency)
TOPIC_PICK = 4          # most discussed of them that are candidates
TOPIC_PICK_SAMPLE = 100 # messages read per candidate
# A topic below this many messages a day cannot fill the post window (200 by
# default): «Работа» at 0,1/day and «Ремонт» at 0,2/day would never produce a
# digest. Measured on the sample; a sample that could not be read is «unknown»
# and never excludes a topic (our hiccup must not silence a chat).
TOPIC_MIN_VOLUME = 10.0
# A forum with no suitable topic is not refused at once: topics appear and die,
# and the choice is a snapshot of the last hundred messages. After two days of
# the same answer the chat is refused and left — it holds a subscription slot
# and a place in the operator's list for ever otherwise (owner's rule,
# 1.12.2026). The wait starts at the first «no suitable topic», not at every
# repeat.
TOPIC_NONE_GIVE_UP_HOURS = 48.0
# Names that give the topic's OWN purpose away: «Правила», «Навигация»,
# «Вакансии», «КУПЛЮ/ПРОДАМ». The content probe cannot see this — a rules
# topic reads as a short conversation — so the name is screened first, for
# free, exactly as the owner asked (22.11.2026). Chatter names («Болталка»,
# «Курилка», «Флудилка») are deliberately NOT here: they are what a digest
# wants.
TOPIC_NAME_BLOCK = ("правил", "навигац", "объявлен", "барахолк", "куплю",
                    "продам", "продаж", "ваканс", "услуг", "отдам",
                    "обмен ссылк", "подписк", "реклам", "прайс", "price",
                    "market", "ads", "биржа", "доска объяв",
                    # An «about/rules» thread is not a discussion either, and a
                    # «Работа» thread in a city chat is a job board (owner's
                    # rule, 22.11.2026). «Разработка» must not match: only the
                    # word forms below do.
                    "обо мне", "о группе", "о себе",
                    "работа", "работу", "работы")
# A one-off «re-choose every topic» pass, started by the operator
# (`tools/rescan_topics.py`): the marker lives in `settings`, the progress in a
# CSV, and ONE chat is looked at per campaign pass. It only READS and rewrites
# `topic_id/title/state` — no digest, no post, no tokens, so the owner reviews
# the chosen topics before anything goes out. The CSV is the progress record:
# a chat named in it is done.
TOPICS_RESCAN_KEY = "topics_rescan"
TOPICS_RESCAN_FILE = "outreach/topics_rescan.csv"
TOPICS_RESCAN_COLUMNS = ("ref", "title", "chat_id", "is_forum", "topic_id",
                         "topic_title", "discussion", "volume")
# The one-off re-probe of chats that were ALREADY joined (owner's rule,
# 29.11.2026). The mandatory model ask arrived on that day, and the chats joined
# before it were never asked: 13 of 134 accepted ones turned out to be services
# feeds with 2 % replies or fewer, already publishing. The marker is set by
# `tools/reprobe.py --start`; the walk takes one chat per pass because only the
# service holds the accounts, and the CSV is the progress record.
PROBE_RESCAN_KEY = "probe_rescan"
PROBE_RESCAN_FILE = "outreach/reprobe.csv"
PROBE_RESCAN_COLUMNS = ("ref", "title", "chat_id", "verdict", "note")
# The note fragment that says the MODEL failed the probe, not the chat. The
# first check already retries once back to back; after that the fragment used
# to stay forever, and the chat published on the arithmetic verdict alone —
# the one gap where a listing board can slip through. `probe_reask_tick` asks
# those chats again later: one per pass, a pause between attempts of the same
# chat, and a hard limit so a dead gateway cannot spin forever.
PROBE_NO_ANSWER = "модель не ответила"
PROBE_REASK_KEY = "outreach.probe_reask"
PROBE_REASK_MAX = 3
PROBE_REASK_PAUSE_HOURS = 6.0
# What `outreach_targets.topic_state` can say:
#   ok      — a topic is chosen (its id and title are stored)
#   none    — the chat is a forum, but it has no open topic to serve
#   chat    — the chat is not a forum (recorded once, so no look per post)
#   failed  — the chosen topic is gone; look again next interval
TOPIC_OK = "ok"
TOPIC_NONE = "none"
TOPIC_CHAT = "chat"
TOPIC_FAILED = "failed"

# Resolution failures that mean "this reference will never work". Anything else
# («failed») is transient — a network hiccup, or Telegram throttling a burst of
# username lookups — and must not cost a chat its few attempts: «@example_
# gorbaza» answered 200 on t.me while its two lookups from the account failed,
# which is throttling, not a dead chat.
PERMANENT_RESOLVE_CODES = ("username_not_found", "username_invalid",
                           "invite_expired", "invite_invalid")


async def ask_model(core, prompt: str, max_tokens: Optional[int] = None,
                    usage_sink: Optional[dict] = None) -> str:
    """One short request to the active model, for the ambiguous middle only.

    Deliberately small: a few hundred characters of answer, no reasoning
    budget, no retries of its own (`execute_gemini_request` already rotates
    keys and backs off). A failure is a failure of the probe, never of the
    campaign: the caller falls back to its own arithmetic.

    `usage_sink` — a dict that receives the prompt/completion/total counters of
    this answer, summed into whatever it already holds (a caller may retry the
    same prompt once). The caller books them: a probe costs real allowance and
    must not be invisible in `token_usage` (12.12.2026).
    """
    params = {"model": core.current_model,
              "messages": [{"role": "user", "content": prompt}],
              "temperature": 0,
              "max_completion_tokens": int(max_tokens or PROBE_MAX_TOKENS)}
    response = await asyncio.wait_for(
        main.execute_gemini_request(core, params), timeout=PROBE_TIMEOUT_SEC)
    if usage_sink is not None:
        numbers = getattr(response, "usage", None)
        if numbers is not None:
            for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
                try:
                    value = int(getattr(numbers, name, 0) or 0)
                except (TypeError, ValueError):
                    value = 0
                usage_sink[name] = int(usage_sink.get(name, 0) or 0) + value
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    return str(getattr(getattr(choices[0], "message", None), "content", "") or "")


def probe_asker(core, db, cfg):
    """The campaign's model call, with the tokens it spends written down.

    `probe_chat` asks the model about every chat its arithmetic has not already
    refused, and `score_tick` asks for a digest-fit score: both are real
    requests against the free allowance. Until 12.12.2026 they left no row in
    `token_usage`, so the panel showed only summaries and understated what the
    campaign really costs.

    The row goes under the campaign owner and the same MSK day the runner uses
    (`quota.day_key`). `runs` stays 0: a probe is a request, not a summary.
    Accounting is bookkeeping and never breaks the campaign — a failed write is
    logged and the answer still reaches the probe.
    """
    owner_id = int(getattr(cfg, "outreach_owner_id", 0) or 0)

    async def ask(prompt, max_tokens=None):
        usage = {}
        answer = await facade_attr("ask_model", ask_model)(core, prompt, max_tokens, usage_sink=usage)
        if owner_id and usage.get("total_tokens"):
            try:
                await db.add_token_usage(
                    owner_id, quota.day_key(),
                    int(usage.get("prompt_tokens") or 0),
                    int(usage.get("completion_tokens") or 0),
                    int(usage.get("total_tokens") or 0))
            except Exception as exc:            # noqa: BLE001
                ev(f"outreach probe accounting failed: {type(exc).__name__}")
        return answer

    return ask


async def probe_chat(client, chat_id: int, ask=None,
                     forum_topic_id: int = None, title: str = "",
                     about: str = "") -> tuple:
    """`(verdict, note)` for one chat, from a sample of its own messages.

    Reading needs membership, which the join already gave: Telegram has no way
    to read a group from outside, so this step cannot replace the join — it
    stops the POST, the tokens and the noise in a chat a digest does not suit.

    The model is asked for EVERY chat the arithmetic has not already refused
    (owner's rule, 29.11.2026). Before, the ask was made only when the verdict
    was «unclear», and that gap is what let services feeds through: few authors
    and no replies read as a monologue-conversation — measured the same day, 13
    of 134 accepted chats were exactly that (freight boards, flat rentals, a
    wholesale market, fitness offers).

    `forum_topic_id` reads the sample from ONE forum topic: that is the thread
    the campaign will serve, so the verdict must be about it — the mixed feed
    of a forum interleaves unrelated discussions and says nothing useful.
    """
    try:
        entity = await client.get_entity(chat_id)
    except Exception as exc:
        ev(f"outreach probe read failed chat_id={chat_id}: {type(exc).__name__}")
        return probe.VERDICT_UNCLEAR, f"чтение не удалось: {type(exc).__name__}"
    try:
        if forum_topic_id:
            # The NEWEST sample of that thread: getReplies starts at the
            # topic's root, so a plain read would judge the oldest messages.
            messages = await main.forum_topic_messages(
                client, chat_id, int(forum_topic_id), PROBE_SAMPLE)
        else:
            messages = await client.get_messages(entity, limit=PROBE_SAMPLE)
    except Exception as exc:
        # A read that failed says nothing about the chat: never reject on it.
        ev(f"outreach probe read failed chat_id={chat_id}: {type(exc).__name__}")
        return probe.VERDICT_UNCLEAR, f"чтение не удалось: {type(exc).__name__}"

    rows = list(messages or [])
    verdict, note, _values = probe.judge(rows)
    if verdict in (probe.VERDICT_BOARD, probe.VERDICT_FOREIGN):
        # Already refused by the arithmetic: the ask would only confirm it.
        return verdict, note
    if ask is None:
        return verdict, note
    # The ask: ONE cheap request on a sample the read has already paid for.
    # A model answer can turn a conversation into a board but never into a
    # refusal of its own — the language is a code decision now.
    prompt = probe.build_judge_prompt(title, about, rows)
    parsed = None
    for attempt in (1, 2):
        answer = ""
        try:
            answer = await ask(prompt)
        except Exception as exc:                # noqa: BLE001
            ev(f"outreach probe model failed chat_id={chat_id} "
               f"attempt={attempt}: {type(exc).__name__}")
        parsed = probe.parse_judgement(answer)
        if parsed is not None:
            break
        # A cut-off or chatty answer is worth one retry with the shape spelled
        # out; two failures leave the chat to the arithmetic.
        prompt = probe.build_judge_prompt(title, about, rows) + (
            "\n\nВАЖНО: ответ должен быть ТОЛЬКО JSON, без пояснений и без "
            "markdown.")
    if parsed is None:
        return verdict, f"{note} | {PROBE_NO_ANSWER}"
    asked = probe.judged(parsed) or verdict
    return asked, f"{note} | {probe.judge_note(parsed)}"


async def forum_topic_list(client, entity, limit: int = FORUM_TOPICS_PAGE) -> list:
    """One page of a forum's topics, liveliest first.

    Telethon 1.45 keeps the request in `telethon.tl.functions.messages` and
    calls the field `peer`; the retired `tools/test_bot.py` example still shows
    the old `channels` module and `channel=`, which would fail on this version.
    The list is ordered by each topic's last message, and the pagination
    offsets are that date/id/topic — so the first page already is the ranking.
    """
    from telethon.tl.functions.messages import GetForumTopicsRequest
    result = await client(GetForumTopicsRequest(
        peer=entity, offset_date=None, offset_id=0, offset_topic=0,
        limit=int(limit)))
    return list(getattr(result, "topics", None) or [])


def liveliest_topic(topics) -> Optional[dict]:
    """The first servable topic of a list, or None.

    Kept for the callers that only need "is there a topic at all" (the legacy
    plan-revive path): the CHOICE is made by `choose_forum_topic`, on evidence.

    Skips «General» (id 1 — the topic-less feed the old post landed in), closed
    and deleted topics (a send into one fails with TOPIC_CLOSED) and hidden
    ones. `id` is the id of the topic's ROOT message: that is what
    `messages.sendMessage` takes as `reply_to`. `ForumTopic.top_message` is the
    id of the topic's LAST message and must never be used here.
    """
    for topic in topics:
        if type(topic).__name__ == "ForumTopicDeleted":
            continue
        topic_id = int(getattr(topic, "id", 0) or 0)
        if topic_id <= 1:
            continue
        if getattr(topic, "closed", False) or getattr(topic, "hidden", False):
            continue
        title = str(getattr(topic, "title", "") or "").strip()
        return {"id": topic_id, "title": title or f"#{topic_id}"}
    return None


def topic_volume(messages) -> float:
    """Messages per day over a sample: how fast this thread fills.

    Telegram gives no per-topic message count, so the rate measured on the
    newest sample is the honest measure of «the big topic»: it is also what the
    digest window needs (a topic that fills slowly produces few digests).
    """
    dates = [getattr(row, "date", None) for row in (messages or [])]
    dates = [moment for moment in dates if moment is not None]
    if len(dates) < 2:
        return 0.0
    span = (max(dates) - min(dates)).total_seconds() / 86400.0
    span = max(span, 1.0 / 24.0)
    return len(dates) / span


def topic_name_blocked(title: str) -> bool:
    """True when the topic's NAME says it is not a discussion.

    A substring test on purpose: the titles are short and hand-written
    («КУПЛЮ/ПРОДАМ», «Правила и навигация», «Вакансии и поиск работников»),
    and a word list here would only miss the declensions.
    """
    text = str(title or "").lower()
    return any(marker in text for marker in TOPIC_NAME_BLOCK)


async def choose_forum_topic(client, chat_id: int, entity=None,
                             preferred: Optional[int] = None) -> Optional[dict]:
    """The topic to serve: the most discussed SUITABLE one of the forum, or None.

    A topic already in service (`preferred`) is tried FIRST and kept when it
    still passes the screens: the coefficient is measured on a sample, and
    without this the choice jumps between runs — 22.11.2026 a re-scan moved
    `@example_pvz` from «Болталка» to «Претензии», both fine, for no reason the
    owner could see. A chat that keeps its topic keeps its readers.

    Two cheap screens before anything is read: «General», closed, hidden and
    deleted topics are skipped, and so is a topic whose NAME says it is not a
    discussion (`TOPIC_NAME_BLOCK`). The rest are sampled — one read each, no
    model, no tokens — and every sample gives the DISCUSSION coefficient (the
    share of messages that answer another message) plus its volume. Boards are
    dropped, a topic too quiet to fill the post window is dropped
    (`TOPIC_MIN_VOLUME`), the most discussed four are the shortlist, and the
    first of them is served. A read that fails is «unknown», not «board»: our
    own hiccup must never put a chat aside — and for the topic already in
    service it means «keep», not «guess».
    """
    topics = await forum_topic_list(client, entity)
    scanned = []
    for topic in topics:
        if type(topic).__name__ == "ForumTopicDeleted":
            continue
        topic_id = int(getattr(topic, "id", 0) or 0)
        if topic_id <= 1:
            continue
        if getattr(topic, "closed", False) or getattr(topic, "hidden", False):
            continue
        title = str(getattr(topic, "title", "") or "").strip()
        if topic_name_blocked(title):
            # «Правила», «Вакансии», «КУПЛЮ/ПРОДАМ»: the name is enough, and
            # the read costs a request we do not need.
            ev(f"outreach topic skipped by name id={topic_id} title={title[:40]}")
            continue
        scanned.append({"id": topic_id,
                        "title": title or f"#{topic_id}"})
        if len(scanned) >= TOPIC_SCAN:
            break
    if not scanned:
        return None
    if preferred is not None:
        # The topic already in service goes first, and a passing one is kept
        # without looking further.
        for index, topic in enumerate(scanned):
            if int(topic["id"]) == int(preferred):
                scanned.insert(0, scanned.pop(index))
                break
    scored = []
    for topic in scanned:
        rows = []
        try:
            rows = await main.forum_topic_messages(
                client, chat_id, topic["id"], TOPIC_PICK_SAMPLE)
        except Exception as exc:                # noqa: BLE001
            ev(f"outreach topic sample failed id={topic['id']}: "
               f"{type(exc).__name__}")
        measured = bool(rows)
        verdict, discussion = probe.VERDICT_UNCLEAR, 0.0
        if rows:
            verdict, _note, values = probe.judge(rows)
            if int(values.get("messages") or 0) >= probe.MIN_SAMPLE:
                # The share of messages that answer another message. A sample
                # too small to measure is 0, not «the best»: an empty topic
                # must not win the ranking by having nothing to say.
                discussion = float(values.get("reply_share") or 0.0)
        volume = topic_volume(rows)
        scored.append({**topic, "verdict": verdict, "discussion": discussion,
                       "measured": measured, "volume": volume})
        if preferred is not None and int(topic["id"]) == int(preferred):
            if not measured:
                # Our read failed: keeping the working topic beats guessing.
                ev(f"outreach topic kept unmeasured id={topic['id']}")
                return {"id": topic["id"], "title": topic["title"]}
            if (verdict != probe.VERDICT_BOARD
                    and volume >= TOPIC_MIN_VOLUME):
                ev(f"outreach topic kept id={topic['id']} "
                   f"discussion={discussion:.0%} volume={volume:.1f}/day")
                return {"id": topic["id"], "title": topic["title"],
                        "discussion": discussion, "volume": volume}
    suitable = [row for row in scored
                if row["verdict"] != probe.VERDICT_BOARD
                # A topic that cannot fill the post window is no candidate;
                # «unknown» (the read failed) is never excluded from a chat.
                and (not row["measured"]
                     or row["volume"] >= TOPIC_MIN_VOLUME)]
    if not suitable:
        ev("outreach topic: none suitable of "
           + ", ".join(f"{row['id']}({row['verdict']},"
                       f"{row['volume']:.0f}/day)" for row in scored))
        return None
    # Most discussed first; size is only the tie-break (owner's rule,
    # 22.11.2026: the digest exists for the conversation, not the volume).
    shortlist = sorted(suitable, key=lambda row: (-row["discussion"],
                                                  -row["volume"]))[:TOPIC_PICK]
    topic = shortlist[0]
    ev(f"outreach topic chosen id={topic['id']} "
       f"discussion={topic['discussion']:.0%} "
       f"volume={topic['volume']:.1f}/day of={len(shortlist)}")
    return {"id": topic["id"], "title": topic["title"],
            "discussion": topic["discussion"], "volume": topic["volume"]}


async def pick_topic(client, chat_id: int = None, entity=None,
                     preferred: Optional[int] = None) -> tuple:
    """`(is_forum, topic)` for a chat; `is_forum` is None when unknown.

    `preferred` is the topic already in service: it is kept when it still
    passes, so a re-check does not move a working chat to another topic.

    Costs the entity lookup (which the caller usually already needs) plus
    `getForumTopics` and a sample per scanned topic for a forum. A failed look
    is reported as UNKNOWN, not as "not a forum": posting into the mixed feed
    of a forum because our own request hiccuped is exactly the «General»
    mistake this feature exists to avoid.
    """
    try:
        if entity is None:
            entity = await engine.resolve_by_id(chat_id, client)
        if not getattr(entity, "forum", False):
            return False, None
        return True, await choose_forum_topic(client, chat_id, entity,
                                              preferred=preferred)
    except Exception as exc:
        ev(f"outreach forum topics failed chat_id={chat_id}: "
           f"{type(exc).__name__}")
        return None, None


def _rescan_done(path: str) -> set:
    """Refs already written to the rescan file — the pass's own progress."""
    if not os.path.isfile(path):
        return set()
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            return {str(row.get("ref") or "") for row in csv.DictReader(handle)}
    except OSError:
        return set()


def _rescan_append(path: str, row: dict, columns=TOPICS_RESCAN_COLUMNS) -> None:
    """Adds one chat's outcome; the header goes in only on a fresh file."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    values = [row.get(name, "") for name in columns]
    fresh = not os.path.isfile(path) or os.path.getsize(path) == 0
    if fresh:
        with open(path, "w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(list(columns))
            writer.writerow(values)
        return
    with open(path, "a", encoding="utf-8", newline="") as out:
        csv.writer(out).writerow(values)


# Lookup failures in a row after which the rescan gives a chat up: a chat the
# account cannot resolve must not stall the whole pass.
RESCAN_LOOKUP_TRIES = 3


def rescan_message(path: str) -> list:
    """The review message for the ops topic, built from the rescan file.

    Returns a list of HTML chunks: one message is limited by Telegram, and a
    campaign may hold more forums than fit. Only forums are listed — an
    ordinary chat has no topic to review.
    """
    rows = []
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except OSError:
            rows = []
    forums = [row for row in rows if str(row.get("is_forum")) == "1"]
    lines = [
        "🔎 <b>Пересмотр тем форумов</b>",
        "Правила 22.11.2026: стоп-слова в названии, затем коэффициент "
        "обсуждения; размер — только при равенстве. "
        f"Проверено чатов: {len(rows)}, форумов: {len(forums)}.",
    ]
    for row in forums:
        name = escape_html(row.get("title") or row.get("ref") or "-")
        ref = escape_html(row.get("ref") or "")
        topic = str(row.get("topic_title") or "-")
        if topic in ("— нет подходящей темы —", "lookup_failed"):
            lines.append(f"• {name} ({ref}) → <i>{escape_html(topic)}</i>")
            continue
        extra = []
        try:
            extra.append(f"обсуждение {float(row.get('discussion') or 0):.0%}")
        except (TypeError, ValueError):
            pass
        try:
            extra.append(f"{float(row.get('volume') or 0):.0f}/день")
        except (TypeError, ValueError):
            pass
        tail = f" ({', '.join(extra)})" if extra else ""
        lines.append(f"• {name} ({ref}) → «{escape_html(topic)}»{tail}")
    chunks, buffer, size = [], [], 0
    for line in lines:
        if buffer and size + len(line) + 1 > 3500:
            chunks.append("\n".join(buffer))
            buffer, size = [], 0
        buffer.append(line)
        size += len(line) + 1
    if buffer:
        chunks.append("\n".join(buffer))
    return chunks


async def topics_rescan_tick(outreach_state, ops_channel, cfg, db, readers) -> Dict[str, Any]:
    """Re-chooses ONE chat's topic per pass while a rescan is requested.

    The marker is `settings.topics_rescan` (`tools/rescan_topics.py --start`),
    the progress is the CSV itself: a chat named there is done. The step only
    READS — no digest, no post, no tokens — and rewrites `topic_id`, title and
    state, so the operator can review the new choice before anything goes out.
    """
    marker = str(await db.get_setting(TOPICS_RESCAN_KEY) or "").strip()
    if not marker:
        return {"scanned": 0, "done": False}
    if marker == "done":
        return {"scanned": 0, "done": True}
    path = facade_attr("TOPICS_RESCAN_FILE", TOPICS_RESCAN_FILE)
    done = _rescan_done(path)
    targets = [row for row in await db.list_outreach_targets(states=["joined"])
               if row["chat_id"] is not None and str(row["ref"]) not in done]
    targets.sort(key=lambda row: int(row["id"]))
    if not targets:
        await db.set_setting(TOPICS_RESCAN_KEY, "done")
        ev(f"outreach topics rescan: done {len(done)} chat(s) -> {path}")
        # The owner reviews the choice in the ops group («Проверка чатов»):
        # the walk is long, and a file he has to fetch is a step too many.
        for chunk in rescan_message(path):
            try:
                await ops_channel.send("verify", chunk, parse_mode="HTML")
            except Exception as exc:            # noqa: BLE001
                ev(f"outreach topics rescan: message failed "
                   f"({type(exc).__name__})")
        return {"scanned": 0, "done": True}
    target = targets[0]
    target_id = int(target["id"])
    reader_key = target_reader(cfg, target)
    client = (readers or {}).get(reader_key)
    if client is None:
        return {"scanned": 0, "done": False, "reason": "reader"}
    is_forum, topic = await facade_attr("pick_topic", pick_topic)(
        client, int(target["chat_id"]),
        preferred=(int(target["topic_id"])
                   if target["topic_state"] == TOPIC_OK
                   and target["topic_id"] else None))
    row = {"ref": target["ref"], "title": target["title"] or "",
           "chat_id": int(target["chat_id"]),
           "is_forum": "" if is_forum is None else int(bool(is_forum))}
    if is_forum is None:
        # OUR look failed: nothing to say about the chat. Retried once per pass,
        # bounded, so one unreachable chat cannot stop the whole review.
        outreach_state.rescan_fails[target_id] = outreach_state.rescan_fails.get(target_id, 0) + 1
        ev(f"outreach topics rescan lookup failed id={target_id} "
           f"ref={target['ref']} try={outreach_state.rescan_fails[target_id]}")
        if outreach_state.rescan_fails[target_id] < RESCAN_LOOKUP_TRIES:
            return {"scanned": 0, "done": False, "reason": "lookup"}
        row["topic_title"] = "lookup_failed"
    elif not is_forum:
        await db.mark_outreach_topic(target_id, None, None, TOPIC_CHAT)
        row["topic_title"] = "не форум"
    elif topic is None:
        await db.mark_outreach_topic(target_id, None, None, TOPIC_NONE)
        row["topic_title"] = "— нет подходящей темы —"
    else:
        await db.mark_outreach_topic(target_id, topic["id"], topic["title"],
                                     TOPIC_OK)
        row.update({"topic_id": topic["id"], "topic_title": topic["title"],
                    "discussion": f"{float(topic.get('discussion') or 0):.2f}",
                    "volume": f"{float(topic.get('volume') or 0):.1f}"})
    _rescan_append(path, row)
    outreach_state.rescan_fails.pop(target_id, None)
    ev(f"outreach topics rescan id={target_id} ref={target['ref']} "
       f"forum={bool(is_forum)} topic={row['topic_title'] or '-'}")
    return {"scanned": 1, "done": False, "ref": target["ref"]}


def reprobe_message(path: str) -> list:
    """The report of the re-probe, as HTML chunks for the ops group.

    Only the refused chats are listed: a chat that passed is not news, and a
    hundred «остался» lines would bury the few that matter. The numbers come
    from the same verdicts the database now holds.
    """
    rows = []
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except OSError:
            rows = []
    bad = [row for row in rows
           if str(row.get("verdict")) in (probe.VERDICT_BOARD,
                                         probe.VERDICT_FOREIGN)]
    lines = [
        "🧹 <b>Перепроверка вступивших чатов</b>",
        f"Проверено {len(rows)}, отбраковано {len(bad)}. Отбракованные уже "
        "помечены и выходят из чатов сами.",
    ]
    for row in bad:
        name = escape_html(row.get("title") or row.get("ref") or "-")
        ref = escape_html(row.get("ref") or "")
        why = escape_html(str(row.get("note") or "")[:200])
        lines.append(f"• {name} ({ref}) — {why}")
    chunks, buffer, size = [], [], 0
    for line in lines:
        if buffer and size + len(line) + 1 > 3500:
            chunks.append("\n".join(buffer))
            buffer, size = [], 0
        buffer.append(line)
        size += len(line) + 1
    if buffer:
        chunks.append("\n".join(buffer))
    return chunks


async def probe_rescan_tick(core, ops_channel, cfg, db, readers, ask=None) -> Dict[str, Any]:
    """Re-probes ONE already-joined chat per pass while a rescan is requested.

    The mandatory ask (29.11.2026) reached only the chats joined after it, and
    the earlier ones keep posting — including the services feeds it exists to
    refuse. This walks them once: verdict and note are rewritten, a board is
    set `rejected` (so `leave_tick` gives its subscription slot back), and a
    passing chat is left exactly as it was.

    The marker is `settings.probe_rescan` (`tools/reprobe.py --start`), the
    progress is the CSV: a chat named there is done. Reading needs the account
    that serves the chat, so this cannot be a tool of its own.
    """
    marker = str(await db.get_setting(PROBE_RESCAN_KEY) or "").strip()
    if not marker:
        return {"probed": 0, "done": False}
    if marker == "done":
        return {"probed": 0, "done": True}
    done = _rescan_done(facade_attr("PROBE_RESCAN_FILE", PROBE_RESCAN_FILE))
    targets = [row for row in await db.list_outreach_targets(states=["joined"])
               if row["chat_id"] is not None and str(row["ref"]) not in done]
    targets.sort(key=lambda row: int(row["id"]))
    if not targets:
        await db.set_setting(PROBE_RESCAN_KEY, "done")
        ev(f"outreach probe rescan: done {len(done)} chat(s)")
        for chunk in reprobe_message(facade_attr("PROBE_RESCAN_FILE", PROBE_RESCAN_FILE)):
            try:
                await ops_channel.send("verify", chunk, parse_mode="HTML")
            except Exception as exc:            # noqa: BLE001
                ev(f"outreach probe rescan: message failed "
                   f"({type(exc).__name__})")
        return {"probed": 0, "done": True}
    target = targets[0]
    target_id = int(target["id"])
    reader_key = target_reader(cfg, target)
    client = (readers or {}).get(reader_key)
    if client is None:
        return {"probed": 0, "done": False, "reason": "reader"}
    topic_id = (int(target["topic_id"])
                if target["topic_state"] == TOPIC_OK and target["topic_id"]
                else None)
    verdict, note = await facade_attr("probe_chat", probe_chat)(
        client, int(target["chat_id"]),
        ask=ask or probe_asker(core, db, cfg),
        forum_topic_id=topic_id, title=target["title"] or "")
    await db.mark_outreach_probe(target_id, verdict, note)
    if verdict in UNSUITABLE_VERDICTS:
        # `rejected` is what `leave_tick` reads: the chat gives its subscription
        # slot back on a later pass, and the database stops claiming it works.
        await db.mark_outreach_join(
            target_id, "rejected", error=f"{verdict}: {note}",
            count=False, why="probe:rescan")
    _rescan_append(facade_attr("PROBE_RESCAN_FILE", PROBE_RESCAN_FILE),
                   {"ref": target["ref"], "title": target["title"] or "",
                    "chat_id": int(target["chat_id"]), "verdict": verdict,
                    "note": note},
                   PROBE_RESCAN_COLUMNS)
    ev(f"outreach probe rescan id={target_id} ref={target['ref']} "
       f"verdict={verdict}")
    return {"probed": 1, "done": False, "verdict": verdict,
            "rejected": verdict in UNSUITABLE_VERDICTS}


def _reask_book(raw) -> dict:
    """The `{ref: {attempts, at}}` map of the deferred asks, never a crash."""
    try:
        data = json.loads(str(raw or "{}"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def probe_reask_tick(core, cfg, db, readers, ask=None) -> Dict[str, Any]:
    """Asks the model again about ONE chat whose probe it failed to answer.

    The first check makes two attempts back to back and then writes
    «модель не ответила» into the note. Without a later ask that note is final:
    the chat keeps publishing on the arithmetic verdict, and the model's only
    lever — turning a services feed into a board — never runs (8 such chats on
    30.11.2026). The retry is deferred on purpose: the usual cause is the
    gateway's quota or a timeout, which a second request a minute later does
    not fix.

    Bounds: one chat per pass, no more than one attempt per chat per
    `PROBE_REASK_PAUSE_HOURS`, and `PROBE_REASK_MAX` attempts in total. A chat
    that is now a board is refused exactly like the rescan does it, so
    `leave_tick` gives the subscription slot back.
    """
    if await paused(db):
        return {"probed": 0, "paused": True}
    now = datetime.now(timezone.utc).replace(microsecond=0)
    book = _reask_book(await db.get_setting(PROBE_REASK_KEY))
    waiting, candidates = set(), []
    for target in await db.list_outreach_targets(states=["joined"]):
        if target["chat_id"] is None:
            continue
        if PROBE_NO_ANSWER not in str(target["probe_note"] or ""):
            continue
        ref = str(target["ref"])
        waiting.add(ref)
        entry = book.get(ref) if isinstance(book.get(ref), dict) else {}
        attempts = int(entry.get("attempts") or 0)
        if attempts >= PROBE_REASK_MAX:
            continue
        stamp = str(entry.get("at") or "")
        if stamp:
            try:
                last = datetime.fromisoformat(stamp)
            except ValueError:
                last = None
            if (last is not None
                    and (now - last).total_seconds()
                    < PROBE_REASK_PAUSE_HOURS * 3600):
                continue
        candidates.append((attempts, int(target["id"]), target))
    # The map is pruned to the chats that still wait: it must not keep a row
    # per chat forever.
    book = {ref: entry for ref, entry in book.items() if ref in waiting}
    if not candidates:
        await db.set_setting(PROBE_REASK_KEY,
                             json.dumps(book, ensure_ascii=False, sort_keys=True))
        return {"probed": 0}
    candidates.sort()
    attempts, target_id, target = candidates[0]
    reader_key = target_reader(cfg, target)
    client = (readers or {}).get(reader_key)
    if client is None:
        return {"probed": 0, "reason": "reader"}
    topic_id = (int(target["topic_id"])
                if target["topic_state"] == TOPIC_OK and target["topic_id"]
                else None)
    verdict, note = await facade_attr("probe_chat", probe_chat)(
        client, int(target["chat_id"]),
        ask=ask or probe_asker(core, db, cfg),
        forum_topic_id=topic_id, title=target["title"] or "")
    await db.mark_outreach_probe(target_id, verdict, note)
    if verdict in UNSUITABLE_VERDICTS:
        await db.mark_outreach_join(
            target_id, "rejected", error=f"{verdict}: {note}",
            count=False, why="probe:reask")
    ref = str(target["ref"])
    if PROBE_NO_ANSWER in str(note or ""):
        book[ref] = {"attempts": attempts + 1,
                     "at": now.isoformat()}
    else:
        book.pop(ref, None)
    await db.set_setting(PROBE_REASK_KEY,
                         json.dumps(book, ensure_ascii=False, sort_keys=True))
    ev(f"outreach probe reask id={target_id} ref={ref} "
       f"attempt={attempts + 1}/{PROBE_REASK_MAX} verdict={verdict} "
       f"answered={PROBE_NO_ANSWER not in str(note or '')}")
    return {"probed": 1, "verdict": verdict,
            "rejected": verdict in UNSUITABLE_VERDICTS,
            "attempt": attempts + 1}


# Anti-spam services that act as a member's judge: a chat where one of them is
# an admin treats a new account by its own rules, and an admin's consent does
# not override them (18.11.2026: a Lols listing kicked the reader within two
# minutes in 37 of 37 gated chats, no post involved). Matched against the
# usernames of the chat's admins, never against the chat's title.
GATE_BOT_MARKERS = ("example_lols", "combot", "shieldy", "antispam", "antispam_bot",
                    "tgantispam", "cassandra", "guardian")


async def read_chat_contacts(client, chat_id: int) -> Tuple[Optional[str], Optional[str]]:
    """`(admin_contact, gate_bot)` of a chat we are a member of.

    Telegram shows no participant list to a stranger, so this runs AFTER the
    join: that is the first moment the campaign can learn who to write to. The
    admin list also names any anti-spam bot, which is what tells the owner why
    a gated chat kicks the account while a quiet one lets it in.

    A failure here is not a failure of the join: the target is joined either
    way, and both values stay empty until a later look fills them.
    """
    try:
        entity = await engine.resolve_by_id(chat_id, client)
        result = await client(functions.channels.GetParticipantsRequest(
            channel=entity, filter=tl_types.ChannelParticipantsAdmins(),
            offset=0, limit=100, hash=0))
    except Exception as exc:                    # noqa: BLE001 — not a verdict
        ev(f"outreach contacts failed chat_id={chat_id}: {type(exc).__name__}")
        return None, None
    admin_contact = None
    gate_bot = None
    for user in getattr(result, "users", None) or []:
        username = (getattr(user, "username", None) or "").strip()
        if not username:
            continue
        lowered = username.lower()
        if any(marker in lowered for marker in GATE_BOT_MARKERS):
            gate_bot = lowered
            continue
        if admin_contact is None and not getattr(user, "bot", False):
            admin_contact = "@" + username
    return admin_contact, gate_bot


async def verify_target(outreach_state, cfg, db, client, reader_key: str, target, ask=None, *,
                        publish_cache) -> str:
    """Decides what a `verify` target becomes; returns its new state.

    `ok`/`unknown` means the account may write (a human passed the check, or
    there was no check at all) — the target is due for its first post after the
    configured wait. `forbidden` means muted: the target becomes `verify` and is
    looked at again, which is also what puts it on the owner's work list. `left`
    means the anti-spam bot already kicked us: terminal, and the membership
    record is corrected so the base stops claiming we are in the chat.
    """
    if target["chat_id"] is None:
        # `checking`/`verify` targets always have a chat; without one there is
        # nothing to ask about, so this is bad data rather than a chat.
        await db.mark_outreach_join(target["id"], "blocked",
                                    error="no_chat_id", count=False)
        return "blocked"
    chat_id = int(target["chat_id"])
    status, note = await publish.can_write(client, chat_id, refresh=True,
                                   cache=publish_cache)

    if status in ("ok", "unknown"):
        # The account may write. Before the first post, look at what the chat
        # actually is: a digest belongs in a conversation, and a listing board
        # loses its meaning when compressed (service/probe.py).
        #
        # A forum (a supergroup split into topics) is served by its liveliest
        # topic: one digest, read from that topic and posted into it. The
        # alternative — one digest over the whole feed — would mix unrelated
        # threads, and a post without a topic lands in «General».
        try:
            entity = await engine.resolve_by_id(chat_id, client)
        except engine.ChatResolveError as exc:
            # A chat we cannot FIND is not a chat that refuses us. The account
            # is recorded as its member, so «cannot resolve» is at first OUR
            # lookup failing — a cold peer cache after a restart, a hiccup in
            # the dialog pass — and calling the chat dead on the spot threw
            # working chats out of the rotation for good (17.11: five chats
            # that had already posted, blocked as `entity_unresolved`).
            #
            # So only what Telegram NAMES is terminal, and a plain lookup
            # failure is looked at again every 15 minutes with the tries
            # counted. After `ENTITY_GIVE_UP_ATTEMPTS` of them the verdict
            # stands — six hours is the same window a muted chat gets — the
            # membership record is corrected, and the chat lands on the manual
            # list where a human sees it.
            klass = publish.classify(exc.__cause__)
            attempts = int(target["verify_attempts"] or 0) + 1
            if (klass not in ENTITY_TERMINAL_CLASSES
                    and attempts <= ENTITY_GIVE_UP_ATTEMPTS):
                await db.mark_outreach_join(
                    target["id"], "checking", error="entity_lookup",
                    next_run_at=due_stamp(VERIFY_RETRY_SEC / 3600.0),
                    count=False, why="verify:lookup",
                    verify_attempts=attempts)
                ev(f"outreach verify entity lookup failed id={target['id']} "
                   f"try={attempts}/{ENTITY_GIVE_UP_ATTEMPTS} class={klass}")
                return "checking"
            await db.mark_outreach_join(
                target["id"], "blocked", error="entity_unresolved",
                count=False, why="verify:entity_unresolved",
                verify_attempts=attempts)
            # The base must stop claiming we are in a chat the account cannot
            # resolve at all: that is what an id it has no access to means —
            # left, kicked, or deleted — and the run path trusts exactly this
            # record. After six hours of tries it is the honest answer.
            await db.upsert_membership(reader_key, chat_id,
                                       username=target["username"],
                                       title=target["title"],
                                       join_state="failed")
            ev(f"outreach verify entity unresolved id={target['id']} "
               f"chat_id={chat_id} tries={attempts} class={klass}")
            return "blocked"
        is_forum, topic = await facade_attr("pick_topic", pick_topic)(
            client, chat_id, entity=entity,
            preferred=int(target["topic_id"]) if target["topic_id"] else None)
        if is_forum is None:
            # Our own look failed. Refusing a chat over our uncertainty is
            # worse than one more check, and posting into the mixed feed
            # «just in case» is the mistake this step exists to prevent.
            await db.mark_outreach_join(
                target["id"], "checking", error="forum_lookup_failed",
                next_run_at=due_stamp(VERIFY_RETRY_SEC / 3600.0), count=False,
                why="verify:forum-lookup")
            ev(f"outreach verify forum lookup failed id={target['id']}")
            return "checking"
        if is_forum and not int(target["topics"] or 0):
            note = "форум: обслуживание тем выключено в плане (topics: 0)"
            await db.mark_outreach_probe(target["id"], probe.VERDICT_TOPICS, note)
            # The code comes first: the daily report groups refusals by it, and
            # a reason stored as free prose lands in «прочее» (25.11.2026).
            await db.mark_outreach_join(target["id"], "rejected",
                                        error=f"topics: {note}",
                                        count=False, why="verify:probe")
            ev(f"outreach probe rejected id={target['id']} "
               f"ref={target['ref']} why=topics_disabled")
            return "rejected"
        if is_forum and topic is None:
            # A forum with no suitable topic is not a bad chat at once: it is
            # OUR choice failing (every scanned topic reads as a board, or the
            # forum has none yet). The owner's rule of 22.11.2026 — keep the
            # chat, publish nothing, choose again on the next interval — and of
            # 1.12.2026: after two days of the same answer, leave it.
            await db.mark_outreach_topic(target["id"], None, None, TOPIC_NONE)
            await db.start_topic_none(target["id"], now_stamp())
            await db.mark_outreach_join(
                target["id"], "joined", count=False,
                next_run_at=due_stamp(target["interval_hours"]),
                why="verify:no_topic")
            ev(f"outreach verify no suitable topic id={target['id']} "
               f"ref={target['ref']} — попробуем на следующем такте")
            return "joined"
        if topic is not None:
            await db.mark_outreach_topic(target["id"], topic["id"],
                                         topic["title"], TOPIC_OK)
            await db.clear_topic_none(target["id"])
        else:
            # Not a forum: record the look once, so a dispatch does not repeat
            # the entity lookup for an ordinary chat on every interval.
            await db.mark_outreach_topic(target["id"], None, None, TOPIC_CHAT)
        verdict, note = await facade_attr("probe_chat", probe_chat)(
            client, chat_id, ask=ask,
            forum_topic_id=topic["id"] if topic else None,
            title=target["title"] or "")

        await db.mark_outreach_probe(target["id"], verdict, note)
        if verdict in UNSUITABLE_VERDICTS:
            # `board:`/`foreign:` first, the model's explanation after it: the
            # report groups by the code, the manual list still shows the reason.
            await db.mark_outreach_join(target["id"], "rejected",
                                        error=f"{verdict}: {note}",
                                        count=False, why="verify:probe")
            ev(f"outreach probe rejected id={target['id']} "
               f"ref={target['ref']} why={verdict}")
            return "rejected"
        admin_contact, gate_bot = await read_chat_contacts(client, chat_id)
        if admin_contact or gate_bot:
            await db.set_outreach_contact(target["id"], admin_contact, gate_bot)
            ev(f"outreach contacts id={target['id']} admin={admin_contact or '-'} "
               f"gate={gate_bot or '-'}")
        await db.mark_outreach_join(
            target["id"], "joined",
            next_run_at=due_stamp(first_post_pause(outreach_state, cfg)), count=False,
            why="verify:ok", verify_attempts=0)
        # The record the RUN PATH trusts must say we are in the chat: a target
        # set aside earlier had its membership corrected then, and the daily
        # re-check exists exactly to bring such a chat back — leaving the record
        # «failed» would keep the run path refusing what the check just allowed.
        await db.upsert_membership(reader_key, chat_id,
                                   username=target["username"],
                                   title=target["title"], join_state="joined")
        ev(f"outreach verify ok id={target['id']} status={status} "
           f"probe={verdict} topic={topic['id'] if topic else '-'}")
        return "joined"

    if status == "left":
        if int(target["posts_ok"] or 0) == 0:
            # Never published here, and Telegram says we are not inside: the
            # usual gate of a large chat against a new account, not a verdict
            # on our digest. Own state, own re-check — see `GATE`.
            await db.mark_outreach_join(
                target["id"], GATE, error=f"gate:{note}", count=False,
                next_run_at=due_stamp(GATE_LOOK_HOURS), why="verify:gate")
            await db.upsert_membership(reader_key, chat_id,
                                       username=target["username"],
                                       title=target["title"],
                                       join_state="failed")
            ev(f"outreach verify gate id={target['id']} note={note}")
            return GATE
        await db.mark_outreach_join(target["id"], "blocked",
                                    error=f"left:{note}", count=False,
                                    why="verify:kicked")
        # The base must stop saying we are in a chat we were kicked from: the
        # run path checks exactly this record.
        await db.upsert_membership(reader_key, chat_id,
                                   username=target["username"],
                                   title=target["title"], join_state="failed")
        ev(f"outreach verify kicked id={target['id']} note={note}")
        return "blocked"

    waited = hours_since(target["joined_at"]) or 0.0
    if waited >= verify_window_hours(cfg):
        await db.mark_outreach_join(target["id"], "blocked",
                                    error=f"verify_timeout:{note}", count=False,
                                    why="verify:timeout")
        ev(f"outreach verify timeout id={target['id']} waited={waited:.1f}h "
           f"window={verify_window_hours(cfg):.0f}h")
        return "blocked"

    await db.mark_outreach_join(
        target["id"], "verify", error=f"muted:{note}",
        next_run_at=due_stamp(VERIFY_LOOK_HOURS), count=False,
        why="verify:muted", verify_attempts=0)
    return "verify"


async def daily_look(outreach_state, cfg, db, client, reader_key: str, target, ask=None, *,
                     publish_cache):
    """One attempt a day for a chat set aside, so the admin's list empties itself.

    The question is only «may this account post here NOW?» — one permissions
    request. A hand-fixed chat (the owner passed the captcha, the admins restored
    posting, he joined it himself) moves on to the ordinary check and returns to
    the rotation; anything else keeps the reason it was set aside with, and NO
    retry pressure is added: the chat is already out of the rotation, and a dead
    one must not blink in and out of the operator's list every day (it would sit
    in `checking` for six hours of retries, where the list does not show it).

    Only a clear `ok` counts as «fixed»: `unknown` is a hiccup or a chat kind
    Telethon cannot answer for, and tomorrow is soon enough to ask again.
    """
    if target["chat_id"] is None:
        # Nothing to ask: the join request never turned into a chat, so there is
        # no chat to check and nothing that could put it back into rotation.
        # Marked TERMINAL (`no_chat_id` is deliberately not recoverable),
        # because such a row otherwise sits at the head of the daily queue for
        # ever and every other chat waits behind it — measured 24.11.2026: nine
        # id-less rows took the whole five-per-pass budget, ninety-six blocked
        # chats were never looked at again and the owner's manual joins changed
        # nothing at all.
        await db.mark_outreach_join(target["id"], "blocked",
                                    error="no_chat_id", count=False,
                                    why="blocked:daily-look")
        ev(f"outreach daily look no chat id id={target['id']}")
        return "blocked"
    status, note = await publish.can_write(client, int(target["chat_id"]),
                                           refresh=True, cache=publish_cache)
    if status != "ok":
        # The state is kept as it was: a chat the owner walked out of stays
        # `left` (that is the word the operator's list and his own memory use),
        # a chat set aside for a mute stays `blocked`. Writing `blocked` for
        # both would erase the distinction the presence sweep just made.
        state = (target["join_state"] or "blocked")
        if state not in ("blocked", LEFT):
            state = "blocked"
        await db.mark_outreach_join(
            target["id"], state, error=target["last_join_error"],
            count=False, why="blocked:daily-look")
        ev(f"outreach daily look unchanged id={target['id']} status={status} "
           f"state={state}")
        return state
    # The account may post again: hand it to the ordinary check, which probes
    # the chat and decides the state (`verify:ok` puts it back in the rotation).
    # The reason is carried along, not cleared: the daily report counts a
    # verdict only when the reason CHANGED, and a cleared one would make the
    # same «not approved» verdict look new every morning.
    await db.mark_outreach_join(target["id"], "checking", count=False,
                                why="blocked:daily-look",
                                error=target["last_join_error"])
    return await verify_target(outreach_state, cfg, db, client, reader_key,
                               await db.get_outreach_target(target["id"]),
                               ask=ask, publish_cache=publish_cache)


async def gate_look(outreach_state, cfg, db, client, reader_key: str, target, ask=None, *,
                    publish_cache):
    """One look at a chat that would not let a NEWCOMER write.

    `gate` is the verdict «Telegram says we are not inside, and we never posted
    there». The same answer comes from a real kick and from the pre-flight
    failing to read a mute (26.11.2026: a chat showed the owner «admins
    restricted writing until 4 December» while the base said «kicked out»), so
    it is not a decision about the chat — it is a question to ask again.

    Daily for `BOT_GATE_RECHECK_HOURS`, then the chat is set aside with
    `gate_timeout:` — a reason the ordinary daily look still re-checks, because
    a newbie restriction can last a week and one request a day costs nothing.
    Only a clear `ok` counts as fixed; `unknown` is a hiccup, and the next look
    is tomorrow.
    """
    if target["chat_id"] is None:
        await db.mark_outreach_join(target["id"], "blocked",
                                    error="no_chat_id", count=False,
                                    why="gate:daily-look")
        return "blocked"
    if hasattr(client, "get_entity"):
        # A StringSession keeps no entities, so the first look after a restart
        # cannot find a chat by id and answers `unknown`. One dialog pass fills
        # the cache for every chat of the pass — the same trick the ordinary
        # check uses (`verify_target`).
        try:
            await engine.resolve_by_id(int(target["chat_id"]), client)
        except Exception:                          # noqa: BLE001
            pass          # the permission check below names the real reason
    status, note = await publish.can_write(client, int(target["chat_id"]),
                                           refresh=True, cache=publish_cache)
    if status == "ok":
        await db.mark_outreach_join(target["id"], "checking", count=False,
                                    why="gate:ok", error=target["last_join_error"])
        return await verify_target(outreach_state, cfg, db, client, reader_key,
                                   await db.get_outreach_target(target["id"]),
                                   ask=ask, publish_cache=publish_cache)
    waited = hours_since(target["joined_at"]) or 0.0
    window = gate_window_hours(cfg)
    if waited >= window:
        # The window is over — and it is over for an unanswered chat too. A
        # chat we are not a member of cannot be resolved by id at all (Telegram
        # gives no access hash without a membership), so «unknown» can repeat
        # for ever; hourly retries of forty such chats were 960 requests a day
        # (26.11.2026).
        await db.mark_outreach_join(
            target["id"], "blocked", error=f"gate_timeout:{note or 'left'}",
            count=False, why="gate:timeout")
        await db.upsert_membership(reader_key, int(target["chat_id"]),
                                   username=target["username"],
                                   title=target["title"], join_state="failed")
        ev(f"outreach gate timeout id={target['id']} waited={waited:.1f}h "
           f"window={window:.0f}h status={status}")
        return "blocked"
    if status == "unknown":
        # A hiccup, or a chat we cannot even resolve: not a verdict, and it must
        # not burn the one look this chat gets today. Six hours, not one: an id
        # that refuses to resolve will not start resolving an hour later.
        await db.mark_outreach_join(
            target["id"], GATE, error=target["last_join_error"], count=False,
            next_run_at=due_stamp(GATE_UNKNOWN_HOURS), why="gate:unknown")
        ev(f"outreach gate look unknown id={target['id']} note={note}")
        return GATE
    await db.mark_outreach_join(
        target["id"], GATE,
        error=(target["last_join_error"] or f"gate:{note or 'left'}"),
        next_run_at=due_stamp(GATE_LOOK_HOURS), count=False, why="gate:look")
    ev(f"outreach gate look id={target['id']} status={status} "
       f"waited={waited:.1f}h")
    return GATE


def target_reader(cfg, target) -> str:
    """The account that serves this target, else the campaign owner's.

    A target's account is chosen BY A HUMAN (`tools/handover.py`) — after the
    campaign runs, when the reason a chat refused us is known. The campaign
    never rotates accounts on its own: handing a hostile chat to a fresh account
    is how a second account gets burned, and that decision needs the evidence,
    not a rule.
    """
    try:
        pinned = (target["reader"] or "").strip()
    except (IndexError, KeyError, TypeError):
        pinned = ""
    return pinned or engine.reader_key(cfg, int(target["owner_id"]))


async def score_tick(cfg, db, readers, limit: int = 2,
                     ask=None) -> Dict[str, Any]:
    """Scores joined chats for digest fit — the number that ranks the letters.

    The verdict probe answers «разговор или доска» and stops a post; this asks
    the model for a 0-10 score with the ad share and the risks, so a hundred
    chats can be ordered. It runs ONCE per chat (`fit_at`), a couple per pass:
    each call costs tokens, and nothing here is urgent.
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if not owner_id or ask is None:
        return {"scored": 0, "reason": "no owner or no model"}
    scored = 0
    for target in await db.outreach_fit_due(limit=limit):
        reader_key = target_reader(cfg, target)
        client = (readers or {}).get(reader_key)
        if client is None:
            ev(f"outreach score skipped id={target['id']} "
               f"reader={reader_key} unavailable")
            continue
        chat_id = target["chat_id"]
        if chat_id is None:
            continue
        about = ""
        try:
            entity = await engine.resolve_by_id(chat_id, client)
            full = await client(functions.channels.GetFullChannelRequest(
                channel=entity))
            about = getattr(getattr(full, "full_chat", None), "about", "") or ""
            messages = await client.get_messages(entity, limit=PROBE_SAMPLE)
        except Exception as exc:                    # noqa: BLE001
            ev(f"outreach score read failed id={target['id']}: "
               f"{type(exc).__name__}")
            await db.mark_outreach_fit(target["id"], None,
                                       "чтение не удалось")
            continue
        prompt = probe.build_score_prompt(target["title"] or "", about,
                                           messages)
        parsed = None
        for attempt in (1, 2):
            try:
                answer = await ask(prompt, SCORE_MAX_TOKENS)
            except Exception as exc:                # noqa: BLE001
                ev(f"outreach score model failed id={target['id']} "
                   f"attempt={attempt}: {type(exc).__name__}")
                answer = ""
            parsed = probe.parse_score(answer)
            if parsed is not None:
                break
            # A cut-off or chatty answer is worth one retry with the shape
            # spelled out; two failures mean the model will not give JSON.
            prompt = probe.build_score_prompt(target["title"] or "", about,
                                               messages) + (
                "\n\nВАЖНО: ответ должен быть ТОЛЬКО JSON, без пояснений "
                "и без markdown.")
        if parsed is None:
            await db.mark_outreach_fit(target["id"], None,
                                       "ответ не в формате JSON")
            continue
        note = parsed["reason"]
        if parsed["risks"]:
            note = (note + " | риски: " + "; ".join(parsed["risks"])).strip()
        if parsed["ads_share"] is not None:
            note += f" | реклама {parsed['ads_share']:.0%}"
        await db.mark_outreach_fit(target["id"], parsed["score"], note)
        scored += 1
        ev(f"outreach score id={target['id']} ref={target['ref']} "
           f"score={parsed['score']} ads={parsed['ads_share']} "
           f"risks={len(parsed['risks'])}")
    return {"scored": scored, "reason": None}


async def contacts_tick(cfg, db, readers, limit: int = 3) -> Dict[str, Any]:
    """Reads the admin list of joined chats that have none yet.

    A chat is read ONCE (`contacts_at`), because the answer decides two things
    for good: whom the owner writes to, and whether an anti-spam bot — not an
    admin — will judge every post there. The pass is deliberately small: each
    read asks Telegram for up to a hundred admins, and it must never compete
    with a summary run for the account's rate limit.
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if not owner_id:
        return {"contacts": 0, "reason": "no owner configured"}
    targets = await db.outreach_contacts_due(limit=limit)
    filled = 0
    for target in targets:
        reader_key = target_reader(cfg, target)
        client = (readers or {}).get(reader_key)
        if client is None:
            ev(f"outreach contacts skipped id={target['id']} "
               f"reader={reader_key} unavailable")
            continue
        admin_contact, gate_bot = await read_chat_contacts(
            client, int(target["chat_id"]))
        await db.set_outreach_contact(target["id"], admin_contact, gate_bot)
        if admin_contact or gate_bot:
            filled += 1
        ev(f"outreach contacts id={target['id']} ref={target['ref']} "
           f"admin={admin_contact or '-'} gate={gate_bot or '-'}")
    return {"contacts": filled, "reason": None}


async def verify_tick(outreach_state, cfg, db, readers, limit: int = 5,
                      ask=None, *, publish_cache) -> Dict[str, Any]:
    """Looks again at the chats that muted us, oldest due first.

    `ask` is the model seam for the content probe: `None` keeps the probe to
    its own arithmetic (tests, and any deployment that wants no extra calls).
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if not owner_id:
        return {"checked": 0, "joined": 0, "blocked": 0, "waiting": 0,
                "reason": "no owner configured"}
    if not readers:
        return {"checked": 0, "joined": 0, "blocked": 0, "waiting": 0,
                "rejected": 0, "reason": "no readers"}

    joined = blocked = waiting = rejected = gated = 0
    # The query also brings back the chats set aside for a reason that can
    # change: their entry has to leave the panel's list by itself once the owner
    # has joined the chat by hand (see `RECOVERABLE_BLOCK_ERRORS`) — those get
    # the cheap daily question, not another six hours of retries. `gate` chats
    # come with them: a chat that would not let a newcomer write is asked about
    # once a day, not every fifteen minutes.
    targets = await db.due_outreach_verifications(
        now_stamp(), limit=limit,
        block_retry_hours=BLOCKED_RECHECK_HOURS,
        block_errors=RECOVERABLE_BLOCK_ERRORS)
    for target in targets:
        reader_key = target_reader(cfg, target)
        client = (readers or {}).get(reader_key)
        if client is None:
            ev(f"outreach verify skipped id={target['id']} "
               f"reader={reader_key} unavailable")
            continue
        if target["join_state"] in ("blocked", LEFT):
            state = await daily_look(outreach_state, cfg, db, client, reader_key, target,
                                     ask=ask, publish_cache=publish_cache)
        elif target["join_state"] == GATE:
            state = await gate_look(outreach_state, cfg, db, client, reader_key, target,
                                    ask=ask, publish_cache=publish_cache)
        else:
            state = await verify_target(outreach_state, cfg, db, client, reader_key, target,
                                        ask=ask, publish_cache=publish_cache)
        joined += state == "joined"
        blocked += state == "blocked"
        waiting += state == "verify"
        rejected += state == "rejected"
        gated += state == GATE
    return {"checked": len(targets), "joined": joined, "blocked": blocked,
            "waiting": waiting, "rejected": rejected, "gate": gated,
            "reason": None}


# ── replies to our digests ──────────────────────────────────────────────────
# A reply to a published summary is the campaign's only feedback signal, and
# the owner asked for it in the ops «Письма» topic (23.11.2026). The Bot API
# cannot see a reply to a message sent by a USER account, so the reader account
# reads the thread under each digest; every reply is reported exactly once
# (`publication_replies`), one look per publication every six hours, a week
# back. A read that fails is «looked» too: the next look is six hours away, and
# a hiccup must not turn into a request on every pass.
REPLIES_INTERVAL_SEC = 6 * 3600
# A digest's thread is alive in its first day: that is when people answer, and
# waiting six hours for every look meant a reply written in the morning was
# reported after lunch (owner's complaint, 26.11.2026: a post at 06:10 was
# looked at once, right after it went out, and then only at 12:10). Fresh
# posts are looked at every half hour; older ones keep the six-hour cadence.
REPLIES_FRESH_SEC = 30 * 60
REPLIES_FRESH_HOURS = 24
REPLIES_PER_PASS = 2
REPLIES_MAX_AGE_DAYS = 7
REPLIES_SAMPLE = 50
# A forum topic is read as a window of its NEWEST messages, then filtered by
# `reply_to_msg_id`: the thread read above does not work for a digest posted as
# a normal message inside a topic. A busier topic needs a wider window than the
# 50-message thread sample, or a direct reply scrolls out before the look.
REPLIES_TOPIC_SAMPLE = 100
# An ordinary group has no thread read either: the newest messages are read and
# filtered by `reply_to_msg_id`, exactly as a topic is. Fresh posts are looked
# at every half hour, so the window covers the replies that matter; a very busy
# group may need a wider one.
REPLIES_GROUP_SAMPLE = 100
REPLIES_TEXT_MAX = 500


async def _forum_replies(client, entity, anchor: int) -> list:
    """Replies to a digest inside a forum topic.

    `getReplies(reply_to=<digest>)` only accepts a thread root; a normal topic
    message makes Telegram answer `BadRequestError`. The topic is read (its root
    comes from the digest's own `reply_to`) and filtered by `reply_to_msg_id`.
    """
    post = await client.get_messages(entity, ids=int(anchor))
    header = getattr(post, "reply_to", None) if post is not None else None
    if header is None:
        return []
    root = (getattr(header, "reply_to_top_id", None)
            or getattr(header, "reply_to_msg_id", None))
    if not root or int(root) <= 1:
        return []
    rows = [message async for message in client.iter_messages(
        entity, reply_to=int(root), limit=REPLIES_TOPIC_SAMPLE)]
    return [message for message in rows
            if getattr(message, "reply_to", None) is not None
            and getattr(message.reply_to, "reply_to_msg_id", None)
            == int(anchor)]


async def _note_mute(db, reader_key: str, chat_id: int, reason: str) -> None:
    """Stops the publication into a chat whose anti-spam bot muted the account.

    The target row carries the reason (`muted_until:<ISO>`): the manual list and
    both CSV reports answer «почему тут не публикуем» from it, and a blocked row
    is out of the publication queue at once — no summary is spent on a post the
    chat will refuse. The daily look (`verify_tick`) asks about the rights once a
    day and puts the chat back when the mute has really ended.

    The FIRST mute is a pause; the SECOND in the same chat is a verdict
    (owner's rule, 3.12.2026): the row becomes `antispam_stop`, which the daily
    look does NOT re-check — a chat whose own anti-spam bot has called us spam
    twice gets no third digest, and the leave step takes the account out.
    """
    target = await db.outreach_target_for_chat(chat_id, reader_key)
    if target is None:
        return
    if target["join_state"] in ("blocked", "rejected", "dropped", "detached",
                                "left"):
        # Already out of the rotation with its own verdict: a mute notice must
        # not overwrite «the chat deletes our posts» or «the owner left».
        return
    mutes = await db.bump_outreach_mutes(target["id"])
    if mutes > 1:
        reason = ANTISPAM_STOP
    await db.mark_outreach_join(target["id"], "blocked", error=reason,
                                count=False, why="replies:muted")
    ev(f"outreach mute notice target={target['id']} reader={reader_key} "
       f"chat_id={chat_id} mutes={mutes} reason={reason}")


async def replies_tick(ops_channel, cfg, db, readers, limit: int = REPLIES_PER_PASS,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """Reports new replies to our published digests into the ops «Письма».

    One look per publication per `REPLIES_INTERVAL_SEC`, a couple of
    publications per pass: the campaign account is the only one that can read
    those threads, and it must not spend its rate limit on them. A CHANNEL post
    is read as a comment thread; a forum or group as the newest messages
    filtered by `reply_to_msg_id` (getReplies breaks on a non-root post).
    A post whose chat the account has left is dropped from the watch at once
    (`db.close_publication_replies`): there is no thread to read, and retrying
    for the rest of the week is a log line every few hours and nothing else.
    Never raises.
    """
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=REPLIES_MAX_AGE_DAYS)).replace(
        microsecond=0).isoformat()
    before = (now - timedelta(seconds=REPLIES_INTERVAL_SEC)).replace(
        microsecond=0).isoformat()
    fresh_since = (now - timedelta(hours=REPLIES_FRESH_HOURS)).replace(
        microsecond=0).isoformat()
    fresh_before = (now - timedelta(seconds=REPLIES_FRESH_SEC)).replace(
        microsecond=0).isoformat()
    try:
        # Fresh first: a reply under a digest published an hour ago matters
        # more than one under yesterday's post.
        publications = await db.publications_to_watch(
            fresh_since, fresh_before, limit=limit)
        publications += await db.publications_to_watch(
            since, before, limit=limit, until=fresh_since)
    except Exception as exc:                    # noqa: BLE001
        ev(f"replies: lookup failed ({type(exc).__name__})")
        return {"reported": 0}
    reported = 0
    for pub in publications:
        chat_id = int(pub["chat_id"])
        reader_key = ((pub["reader"] or "").strip()
                      or engine.reader_key(cfg, int(pub["owner_id"])))
        client = (readers or {}).get(reader_key)
        if client is None:
            continue
        anchors = [int(value) for value in str(pub["msg_ids"] or "").split(",")
                   if str(value).strip().isdigit()][:2]
        membership = await db.get_membership(reader_key, chat_id)
        if membership is not None and membership["join_state"] != "joined":
            # The account is not in the chat any more (a board we refused, a
            # ban, a chat we left): Telegram gives no thread to read, and the
            # week-long watch would only write a failure line every few hours —
            # 2.12.2026: about five hundred such lines a day, every one of them
            # a chat we had already left. Its thread is closed for good.
            await db.close_publication_replies(pub["id"])
            ev(f"replies: not a member, stop watching chat_id={chat_id} "
               f"reader={reader_key} state={membership['join_state']}")
            continue
        title = (membership["title"] if membership is not None else "") or str(chat_id)
        username = (membership["username"] if membership is not None else "") or ""
        try:
            # `resolve_by_id`, not a bare `get_entity`: the readers use a
            # StringSession, so after every restart the peer cache is empty and
            # a chat known only by its id answers «Could not find the input
            # entity» (ValueError). The helper warms the cache from the dialog
            # list once per process and retries — the same path the campaign's
            # own joins and leaves already use.
            entity = await engine.resolve_by_id(chat_id, client)
        except engine.ChatResolveError:
            ev(f"replies: chat unavailable id={chat_id} reader={reader_key}")
            await db.mark_publication_replies_checked(pub["id"])
            continue
        for anchor in anchors:
            try:
                if getattr(entity, "broadcast", False):
                    # A channel post: Telegram's own discussion thread.
                    rows = [message async for message in client.iter_messages(
                        entity, reply_to=anchor, limit=REPLIES_SAMPLE)]
                elif getattr(entity, "forum", False):
                    # A forum topic: `getReplies` does not accept the digest
                    # as a thread root, so the topic is read and filtered.
                    rows = await _forum_replies(client, entity, anchor)
                else:
                    # An ordinary (or basic) group: read the newest messages
                    # and keep the direct replies to the digest. There is no
                    # thread read that works for a normal group message.
                    rows = [message async for message in client.iter_messages(
                        entity, limit=REPLIES_GROUP_SAMPLE)]
                    rows = [message for message in rows
                            if getattr(message, "reply_to", None) is not None
                            and getattr(message.reply_to, "reply_to_msg_id", None)
                            == int(anchor)]
            except Exception as exc:            # noqa: BLE001
                ev(f"replies: read failed id={chat_id} anchor={anchor} "
                   f"({type(exc).__name__})")
                continue
            for message in rows or []:
                if getattr(message, "out", False) or not getattr(message, "id", None):
                    continue
                if getattr(message, "action", None) is not None:
                    continue
                if not await db.add_publication_reply(pub["id"], chat_id,
                                                      int(message.id)):
                    continue
                text = " ".join(str(getattr(message, "message", "") or "").split())
                text = text[:REPLIES_TEXT_MAX]
                # A chat's anti-spam bot answers a digest with «… отправляет
                # спам-сообщение. Действие: Ограничен(а) 🔇 до 05.12.2026,
                # 19:58» — a mute of our account. Stop posting there now: the
                # next post would only waste a summary and add another signal.
                reason = restriction.reason_for(text)
                if reason:
                    await _note_mute(db, reader_key, chat_id, reason)
                line = reply_line(title,
                                  message_link(username, chat_id, anchor),
                                  message_link(username, chat_id, int(message.id)),
                                  text)
                # The account the digest went out from heads the message: the
                # owner acts inside that account (owner's rule, 02.12.2026).
                if await ops_channel.send("letters",
                                  ops.account_text(cfg, reader_key, line),
                                  parse_mode="HTML"):
                    reported += 1
                    ev(f"reply reported publication={pub['id']} chat_id={chat_id} "
                       f"message_id={message.id}")
        await db.mark_publication_replies_checked(pub["id"])
    return {"reported": reported}


# The last batched reminder, so an hour of "still muted" does not become an
# hour of messages. In memory: a restart may repeat one reminder, and the owner
# needs no more than that.


def _verify_rich(groups: dict, tail: str = "") -> str:
    """The captcha reminder as a rich message: one `<details>` per account.

    `sendMessage` cannot fold a section down to its title, a rich message can —
    the same shape the gate list uses (`_gate_rich`). Why the account is the
    section and not a suffix: the captcha waits inside that account's Telegram,
    and one trip to the wrong client is a lost day.
    """
    from service import daily as daily_mod
    parts = ["🔐 <b>Пройти проверку от анти-спам-бота.</b>",
             "<p>Капчу проходит тот аккаунт, в чьём разделе стоит чат.</p>"]
    for account in sorted(groups):
        items = groups[account]
        parts.append(
            "<details><summary>Аккаунт " + escape_html(account) + " — "
            + str(len(items)) + " "
            + daily_mod.plural(len(items), "чат", "чата", "чатов")
            + "</summary>\n<ul>"
            + "".join(f"<li>{line}</li>" for line in items)
            + "</ul>\n</details>")
    if tail:
        parts.append("<p>" + escape_html(tail) + "</p>")
    return "\n".join(parts)


async def verify_notice(outreach_state, ops_channel, cfg, db, bot, force: bool = False) -> int:
    """One message an hour naming the chats that wait for a human check.

    The captcha itself needs no delivery: the anti-spam bot sent it to the
    account, and the owner reads it in his own Telegram client. What he cannot
    see is WHICH chats are waiting — that is what this message is for.

    It goes to the ops group's «Проверка чатов» topic (`BOT_OPS_CHAT_ID`),
    where the owner reads operations; when no group is configured, or the
    group is unreachable, the owner's own DM is the fallback — a notice
    nobody finds is a notice not sent.

    Admin-facing, so it stays in one language (the owner's), like the alerts.
    Returns how many chats were named (0 = nothing to say).
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if bot is None or not owner_id:
        return 0
    if not force and time.monotonic() - outreach_state.last_notice < VERIFY_NOTICE_SEC:
        return 0
    waiting = await db.list_outreach_targets(states=["verify"])
    if not waiting:
        return 0
    outreach_state.last_notice = time.monotonic()
    rows = waiting[:VERIFY_NOTICE_LIST_MAX]
    # The ACCOUNT groups the list: the captcha waits inside that account's own
    # Telegram, so a chat under the wrong name is a wasted trip. One collapsed
    # block per account is the same shape the gate list uses (owner's request,
    # 29.11.2026) — two accounts, two sections, and no "аккаунт …" on every line.
    groups: dict = {}
    lines = []
    for row in rows:
        name = (f"@{row['username']}" if row["username"]
                else (row["ref"] or "-"))
        line = escape_html(name)
        if row["title"]:
            line += f" — {escape_html(row['title'])}"
        account = engine.reader_label(cfg, target_reader(cfg, row))
        groups.setdefault(account, []).append(line)
        # What the DM fallback keeps: a client without rich messages has no
        # sections, so the account stays on the line itself.
        lines.append(f"{line} — аккаунт {escape_html(account)}")
    tail = ""
    if len(waiting) > len(rows):
        tail = f"… и ещё {len(waiting) - len(rows)}"
    text = ("🔐 <b>Пройти проверку от анти-спам-бота.</b>\n"
            "Капчу проходит тот аккаунт, что указан в строке.\n"
            + "\n".join(lines))
    if tail:
        text += "\n" + tail

    delivered = False
    rich = _verify_rich(groups, tail)
    if rich:
        delivered = await ops_channel.send_rich("verify", rich)
    if not delivered:
        delivered = await ops_channel.send("verify", text, parse_mode="HTML")
    if delivered:
        ev(f"outreach verify notice: {len(waiting)} chat(s) waiting, "
           f"topic=verify")
    else:
        # No group configured, or it is unreachable: the owner's DM is the
        # fallback, so a broken group cannot silence the notice.
        try:
            await bot.send_message(owner_id, text, parse_mode="HTML")
        except Exception as exc:
            ev(f"outreach verify notice failed: {type(exc).__name__}")
            return 0
        ev(f"outreach verify notice: {len(waiting)} chat(s) waiting, DM")
    try:
        # A trace in the journal, so «did it tell me?» is answerable later
        # without the file log (the panel shows these rows).
        await db.log_event(owner_id, "outreach_notice",
                           f"{len(waiting)} chat(s) waiting for a check")
    except Exception:
        pass
    return len(waiting)


# The daily list of chats that will not let a newcomer write. It goes into the
# same «Проверка чатов» topic as the captcha reminder: both are «what waits for
# my hand», and the owner asked for the list in the group rather than on page 17
# of the panel (26.11.2026).
GATE_NOTICE_KEY = "outreach.gate_notice_day"      # last day the list went out
GATE_NOTICE_SET_KEY = "outreach.gate_notice_set"  # the list itself, as ids
# The plain-text fallback is 4096 characters; a blockquote plus the header must
# stay under it. Rich messages allow 32 KB, but the same pages are kept: one
# page is one collapsed spoiler, and a smaller page is easier to read.
GATE_NOTICE_PAGE = 3400
GATE_NOTICE_PAGES = 5            # a whole chat list never needs more
GATE_NOTICE_REMIND_DAYS = 7      # silence is fine: one reminder a week


async def gate_notice(ops_channel, cfg, db, force: bool = False) -> int:
    """The list of chats that do not let a newcomer write, for the owner's hand.

    Nothing is retried for them by the campaign — the number would only grow —
    so the list exists to be worked through: pass the check in the client of the
    account named on the line, or hand the chat to another account
    (`tools/handover.py`).

    When it goes out: after `BOT_OUTREACH_DAILY_HOUR`, and only when the list
    CHANGED since the last message or a week has passed since it — the owner
    works these chats when he has time, and a daily copy of the same rows is
    noise (26.11.2026). Every chat is named inside one collapsed `<details>`
    spoiler, the digest's own format: the list costs one tap, and tapping the
    rows does not fold it back. A bot without rich messages gets the old
    `<blockquote expandable>` instead.
    """
    owner_id = int(getattr(cfg, "outreach_owner_id", 0) or 0)
    if not owner_id:
        return 0
    from main import MSK

    moment = datetime.now(MSK)
    if not force and moment.hour < int(getattr(cfg, "outreach_daily_hour", 10)
                                       or 0):
        return 0
    rows = await db.list_outreach_targets(states=[GATE], owner_id=owner_id)
    if not rows:
        return 0
    today = moment.date()
    fingerprint = ",".join(str(int(row["id"]))
                           for row in sorted(rows, key=lambda r: r["id"]))
    prev_set = str(await db.get_setting(GATE_NOTICE_SET_KEY) or "")
    prev_day = str(await db.get_setting(GATE_NOTICE_KEY) or "")
    changed = fingerprint != prev_set
    if not force and not changed:
        try:
            last = date.fromisoformat(prev_day)
        except ValueError:
            last = None
        if last is not None and (today - last).days < GATE_NOTICE_REMIND_DAYS:
            return 0

    # The ACCOUNT is a group, not a suffix: it is one and the same everywhere
    # today, and repeating it on sixty lines was noise (owner's rule,
    # 26.11.2026). With a pool of accounts each gets its own subheader, which
    # is exactly what the handover needs.
    groups: dict = {}
    for row in rows:
        account = engine.reader_label(cfg, target_reader(cfg, row))
        name = (f"@{row['username']}" if row["username"]
                else (row["ref"] or "-"))
        line = "• " + escape_html(name)
        if row["title"]:
            line += f" — {escape_html(row['title'])}"
        groups.setdefault(account, []).append(line)
    blocks = []
    for account in sorted(groups):
        for chunk in _gate_pages(groups[account]):
            blocks.append((account, chunk))
    from service import daily as daily_mod      # a late import: no cycle
    header = ("🚧 <b>Не пускают новичков писать: "
              f"{len(rows)} "
              f"{daily_mod.plural(len(rows), 'чат', 'чата', 'чатов')}.</b>\n"
              "Сами они в работу не вернутся: проверку проходит указанный "
              "аккаунт, либо чат передают другому аккаунту "
              "(tools/handover.py).")
    if len(blocks) > GATE_NOTICE_PAGES:
        shown = sum(len(chunk) for _, chunk in blocks[:GATE_NOTICE_PAGES])
        blocks = blocks[:GATE_NOTICE_PAGES]
        blocks[-1][1].append(f"… и ещё {len(rows) - shown}")
    sent = 0
    for index, (account, chunk) in enumerate(blocks):
        if index == 0:
            summary, _, note = header.partition("\n")
        else:
            summary, note = ("🚧 <b>Не пускают новичков писать "
                             "(продолжение).</b>", "")
        text = ("🚧 <b>Не пускают новичков писать.</b>\n" if index else header)
        text += (f"\n<b>Аккаунт {escape_html(account)}</b>\n"
                 "<blockquote expandable>" + "\n".join(chunk)
                 + "</blockquote>")
        if await ops_channel.send_rich("verify",
                               _gate_rich(summary, note, account, chunk)):
            sent += 1
        elif await ops_channel.send("verify", text, parse_mode="HTML"):
            sent += 1
        else:
            ev(f"outreach gate notice undelivered page={index + 1}")
            return 0
    ev(f"outreach gate notice: {len(rows)} chat(s), pages={sent}, "
       f"changed={changed}")
    try:
        await db.set_setting(GATE_NOTICE_SET_KEY, fingerprint)
        await db.set_setting(GATE_NOTICE_KEY, today.isoformat())
        await db.log_event(owner_id, "outreach_notice",
                           f"{len(rows)} chat(s) wait for a hand (gate)")
    except Exception:                               # noqa: BLE001
        pass
    return len(rows)


def _gate_rich(summary: str, note: str, account: str, chunk: list) -> str:
    """The gate list as a rich message: the digest's `<details>` spoiler.

    `sendMessage` has only `<blockquote expandable>`: it shows the first lines
    and collapses whenever the body is tapped. A rich message's `<details>` is
    one summary line and toggles only by that line — the format the owner asked
    for (27.11.2026).
    """
    body = []
    if note:
        body.append(f"<p>{note}</p>")
    body.append(f"<p><b>Аккаунт {escape_html(account)}</b></p>")
    items = [line[2:] for line in chunk if line.startswith("• ")]
    tail = [line for line in chunk if not line.startswith("• ")]
    if items:
        body.append("<ul>")
        body.extend(f"<li>{line}</li>" for line in items)
        body.append("</ul>")
    body.extend(f"<p>{line}</p>" for line in tail)
    return ("<details><summary>" + summary + "</summary>\n"
            + "\n".join(body) + "\n</details>")


def _gate_pages(lines: list, limit: int = GATE_NOTICE_PAGE) -> list:
    """Split the list into pages that fit one Telegram message each."""
    pages, current, size = [], [], 0
    for line in lines:
        if current and size + len(line) + 1 > limit:
            pages.append(current)
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        pages.append(current)
    return pages


# ── the daily re-check of the chats we serve ──────────────────────────────
# The owner reads «Перепроверка вступивших чатов» once a day: one collapsed
# block per chat, so a hundred chats cost one screen and each opens on its own
# name (owner's request, 29.11.2026). The numbers and the model's verdict are
# the ones the probe stored; re-reading every served chat daily would be a
# Telegram read plus a model call per chat per day, and that is the owner's
# decision, not a side effect of a report.
JOINED_REPORT_KEY = "outreach.joined_report_day"
JOINED_REPORT_WEEK_KEY = "outreach.joined_report_week"
JOINED_REPORT_SEEN_KEY = "outreach.joined_report_seen"


async def joined_report_tick(ops_channel, cfg, db, bot=None, force: bool = False) -> int:
    """Sends the daily re-check of served chats; returns how many are served.

    Once a day after `joined_report_hour` (MSK), idempotent through a day stamp.
    The full list goes out on the first report of each ISO week; the other days
    carry only the change set and the total (`joined_report_messages`). The
    report is cheap to build (no network, no model) but must not repeat.
    """
    owner_id = int(getattr(cfg, "outreach_owner_id", 0) or 0)
    if not owner_id:
        return 0
    from main import MSK

    moment = datetime.now(MSK)
    hour = int(getattr(cfg, "joined_report_hour", 11) or 0)
    if not force and moment.hour < hour:
        return 0
    today = moment.date().isoformat()
    if not force and str(await db.get_setting(JOINED_REPORT_KEY) or "") == today:
        return 0
    week = "%04d-W%02d" % tuple(moment.isocalendar()[:2])
    full = str(await db.get_setting(JOINED_REPORT_WEEK_KEY) or "") != week
    try:
        previous = json.loads(await db.get_setting(JOINED_REPORT_SEEN_KEY) or "{}")
    except ValueError:
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    rows = await db.list_outreach_targets(owner_id=owner_id)
    plan = report_plan(rows, previous)
    if not plan["served"] and not plan["gone"]:
        return 0
    rich, plain = joined_report_messages(rows, previous=previous, full=full)
    delivered = 0
    for index, chunk in enumerate(rich):
        if await ops_channel.send_rich("verify", chunk):
            delivered += 1
            continue
        if index == 0 and await ops_channel.send("verify", plain, parse_mode="HTML"):
            delivered += 1
        break
    if not delivered and bot is not None:
        try:
            await bot.send_message(owner_id, plain, parse_mode="HTML")
            delivered = 1
        except Exception as exc:                # noqa: BLE001
            ev(f"outreach joined report failed: {type(exc).__name__}")
    if delivered:
        # The stamps go in only after the message left: a group that is broken
        # for a minute must not cost the owner the whole day's report.
        await db.set_setting(JOINED_REPORT_KEY, today)
        await db.set_setting(JOINED_REPORT_WEEK_KEY, week)
        await db.set_setting(JOINED_REPORT_SEEN_KEY,
                             json.dumps(_probe_snapshot(rows),
                                        ensure_ascii=False, sort_keys=True))
        ev(f"outreach joined report: {len(plan['served'])} served, "
           f"new={len(plan['new'])} changed={len(plan['changed'])} "
           f"gone={len(plan['gone'])} full={full} messages={delivered}")
    return len(plan["served"])
