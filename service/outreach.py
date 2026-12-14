"""Outreach campaigns: apply a plan file, then dispatch and report.

A campaign is driven by **files**, not by bot screens (docs/chat_select.md): the
operator drops a plan file into a known path, this module turns it into DB rows,
a background loop joins the chats and runs one summary at a time, and a report
file comes back for the next iteration (docs/chat_select.md).

What is here now: the PLAN side — reading the file, noticing that it changed,
and writing the campaign's rows (`chat_base` is not a table: the input of a
campaign is the file, the state is the DB, the output is the report). The
resolve/join step, the dispatcher and the report are separate pieces; each one
is written so the loop can restart safely at any point.

Nothing here talks to Telegram: a plan row without a `chat_id` simply waits for
the resolve step, and every write is idempotent, so running `sync_plan` twice
changes nothing.
"""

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
from service.log import ev

# Reaches the file limit of the Bot API document download with room to spare:
# a plan file is a few hundred kilobytes per thousand chats.
PLAN_FILE_MAX_BYTES = 8 * 1024 * 1024

# States that mean "this chat did not work, a human may still want it". They are
# what the manual work list is built from — and what must never be deleted:
# a chat the campaign could not enter is still a chat the owner may enter by
# hand. `joined` is done, `new` has not been tried yet, and `checking` is not a
# failure either: the join just happened and the permission check is still
# pending, so naming it would send the owner a false «pass the captcha» notice.
MANUAL_STATES = ("verify", "gate", "pending", "failed", "rejected", "blocked",
                 "left", "dropped")

# The subset a HUMAN can push forward by hand (the panel's «куда не удалось
# вступить»): a captcha to pass, a request the chat's admins must approve, a
# join worth retrying, or one that failed. `rejected` (the content probe said a
# digest does not belong) and `dropped` (removed from the plan) are decisions,
# not failures — nobody joins those by hand. `left` is not a failure either: the
# owner walked out, and the list keeps it visible so he can see WHICH chats he
# gave up (and go back if the admins change their mind).
HUMAN_STATES = ("verify", "gate", "pending", "failed", "blocked", "left")

MANUAL_COLUMNS = ("campaign", "state", "action", "ref", "link", "chat_id",
                  # Which account refused (READERS.txt): with a pool the owner
                  # has to know WHICH account to retry or hand over, and the
                  # action line alone cannot say it.
                  "account",
                  "username", "title", "attempts", "last_error", "joined_at",
                  "updated_at")


def file_digest(data: bytes) -> str:
    """Short, stable content hash used to notice that a plan file changed."""
    return hashlib.sha256(data or b"").hexdigest()[:16]


def read_plan_file(path: str) -> Tuple[Optional[bytes], Optional[str]]:
    """Reads a plan file: `(bytes, None)` or `(None, reason)`.

    The reason is a short machine-ish string, never file content: a plan can
    hold chat titles, and this value ends up in a log line.
    """
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return None, f"unreadable ({type(exc).__name__})"
    if size > PLAN_FILE_MAX_BYTES:
        return None, f"too large ({size} bytes)"
    try:
        with open(path, "rb") as handle:
            return handle.read(), None
    except OSError as exc:
        return None, f"unreadable ({type(exc).__name__})"


def target_row(target: plan_mod.ChatTarget) -> Dict[str, Any]:
    """One `outreach_targets` row out of a validated plan entry."""
    return {
        "ref": target.identity,
        "chat_id": target.chat_id,
        "username": target.username or None,
        "title": target.title or None,
        "language": target.language or None,
        "cluster": target.cluster or None,
        "interval_hours": target.interval_hours,
        "period": target.period,
        "first_period": target.first_period,
        "max_messages": target.max_messages,
        "publish": target.publish,
        "publish_format": target.publish_format,
        "join_mode": target.join,
        "priority": target.priority or None,
        "spec_hash": target.spec_hash,
        "topics": int(target.topics or 0),
    }


async def sync_plan(db, plan: plan_mod.Plan, owner_id: int, digest: str,
                    source: str = "") -> Dict[str, Any]:
    """Applies a plan to the DB unless this exact file was applied already.

    Returns what happened: `applied` (False when the digest matched, so nothing
    was touched), how many targets were added/updated/removed, and how many
    targets already carry a `chat_id` (the rest wait for the resolve step).
    """
    stored = await db.outreach_plan_stamp(plan.campaign)
    if stored and stored == digest:
        return {"applied": False, "added": 0, "updated": 0, "removed": 0,
                "linked": 0, "campaign": plan.campaign}

    rows = [target_row(target) for target in plan.chats]
    result = await db.upsert_outreach_targets(plan.campaign, owner_id, rows,
                                              replace=plan.replace)

    # A forum refused for OUR reason (the plan said `topics: 0`, or the forum
    # had no open topic at that moment) is not a verdict about the chat: if the
    # file now asks for topics, look again. Without this, turning forums on in
    # the plan would leave every forum it had skipped in `rejected` for ever,
    # because the verify queue never picks that state up again.
    revived = 0
    for row in await db.list_outreach_targets(campaign=plan.campaign):
        if (row["join_state"] == "rejected"
                and int(row["topics"] or 0) > 0
                and (row["probe_verdict"] or "") == probe.VERDICT_TOPICS):
            await db.mark_outreach_join(row["id"], "checking",
                                        next_run_at=now_stamp(), count=False,
                                        why="plan:revive")
            revived += 1

    # A chat the plan lists again after it was dropped has to be joinable
    # again: `drop_outreach_target` keeps a failed target as `dropped` for the
    # manual list, and nothing used to move it back. So removing a chat from a
    # plan and putting it back later (the owner's own way of retrying a chat
    # with another reader account) left it in `dropped` for ever, and the plan
    # looked broken rather than the state. Only a target the file NAMES is
    # revived: an omission still means "leave it on the manual list".
    wanted_refs = {target.ref for target in plan.chats}
    revived_dropped = 0
    for row in await db.list_outreach_targets(campaign=plan.campaign):
        if row["join_state"] == "dropped" and row["ref"] in wanted_refs:
            await db.mark_outreach_join(row["id"], "new", count=False,
                                        why="plan:readd")
            revived_dropped += 1

    # A chat whose id the file already names can be attached to `chats` right
    # away; the rest are attached by the resolve step once Telegram answers.
    linked = 0
    for row in await db.list_outreach_targets(campaign=plan.campaign):
        if row["chat_id"] is None:
            continue
        await db.link_outreach_target(
            row["id"], int(row["chat_id"]), username=row["username"],
            title=row["title"], publish_source=bool(row["publish"]))
        linked += 1

    await db.save_outreach_campaign(plan.campaign, owner_id, digest, source)
    if revived:
        ev(f"outreach plan revived forums={revived} campaign={plan.campaign}")
    if revived_dropped:
        ev(f"outreach plan revived dropped={revived_dropped} "
           f"campaign={plan.campaign}")
    return {"applied": True, "added": result["added"],
            "updated": result["updated"], "removed": result["removed"],
            "dropped": result.get("dropped", 0),
            "linked": linked, "revived": revived,
            "revived_dropped": revived_dropped, "campaign": plan.campaign}


async def apply_plan_file(db, path: str, owner_id: int) -> Dict[str, Any]:
    """The whole file-side step: read, parse, apply.

    Raises `plan_mod.PlanError` for a bad file (the caller alerts the admin
    once, not per tick) and never touches the DB when the file is unreadable.
    """
    data, reason = read_plan_file(path)
    if data is None:
        return {"applied": False, "error": reason, "campaign": ""}
    plan = plan_mod.parse_plan(data)
    source = str((plan.tool or {}).get("source") or "")
    result = await sync_plan(db, plan, owner_id, file_digest(data), source=source)
    # Independent of the file hash: a forum the PRE-topic code refused must be
    # looked at once under the new rules, or it stays `rejected` for ever (the
    # plan that produced it was applied long ago).
    revived = await revive_legacy_forums(db, plan.campaign)
    if revived:
        result = dict(result)
        result["revived"] = int(result.get("revived") or 0) + revived
    return result


# The note the old probe wrote for every forum, before forums were served. It
# is matched once, to bring those refusals back into the verify queue: after a
# re-check the note is replaced by the topic's numbers (or by the new reason),
# so the same row can never match again. Safe to delete once no such row is
# left in the DB.
LEGACY_FORUM_NOTE = "смешал бы"


async def revive_legacy_forums(db, campaign: Optional[str] = None) -> int:
    """Returns forums refused by the PRE-topic code to the `checking` queue.

    One shot by construction: a revived target leaves `rejected`, and its
    `probe_note` is rewritten by the verify step. A forum refused under the
    new rules («нет открытой темы», `topics: 0`) is not touched here — only a
    NEW plan that asks for topics revives that one (`sync_plan`).
    """
    revived = 0
    for row in await db.list_outreach_targets(campaign=campaign,
                                              states=["rejected"]):
        if (int(row["topics"] or 0) > 0
                and (row["probe_verdict"] or "") == probe.VERDICT_TOPICS
                and LEGACY_FORUM_NOTE in (row["probe_note"] or "")):
            await db.mark_outreach_join(row["id"], "checking",
                                        next_run_at=now_stamp(), count=False,
                                        why="plan:revive")
            revived += 1
    if revived:
        ev(f"outreach legacy forums revived={revived} "
           f"campaign={campaign or '*'}")
    return revived


def summarize(result: Dict[str, Any]) -> str:
    """One line for the log / the alert about what an apply did."""
    if result.get("error"):
        return f"plan file: {result['error']}"
    if not result.get("applied"):
        return f"plan {result.get('campaign')}: unchanged"
    line = (f"plan {result['campaign']}: +{result['added']} "
            f"~{result['updated']} -{result['removed']} "
            f"chats={result['linked']}")
    if result.get("dropped"):
        # Not deleted: kept for the manual list, so the number is worth naming.
        line += f" dropped={result['dropped']}"
    return line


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

# How long a target waits after a run that failed for a reason that is NOT the
# chat's (the model, the provider, the network). A whole interval (18-22 h)
# parked a healthy chat for a day because of one bad answer; an hour passes a
# provider hiccup and costs nothing while the provider stays down (the
# dispatcher runs one summary at a time, so this cannot become a stampede).
# A topic-level refusal keeps the interval instead: the next attempt must not
# walk into the same closed topic a minute later.
RUN_RETRY_HOURS = 1.0

# Cooldown of one target after a TRANSIENT join failure. Such a failure spends
# no attempt on purpose (Telegram throttling a burst of username lookups is not
# the chat's fault), but retrying it on the next tick kept it at the head of the
# queue for as long as it failed — @example_names held the campaign for seven
# hours on 17.11 before its real cause (a free username, misread as transient)
# was fixed. The cooldown costs nothing: the campaign has other chats to enter.
JOIN_RETRY_HOURS = 1.0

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


async def campaign_tick(core, outreach_state, ops_channel, alert_service, runner_state, cfg, db, bot, readers,
                        publish_cache, inline_cache, engine_state=None) -> Dict[str, Any]:
    """One working pass: the joins, the checks, and ONE post.

    The single entry point of the campaign, so the pause cannot be forgotten in
    one of the steps: switched off, nothing is joined, checked or posted. The
    caller still writes the report and the manual list — the owner has to see
    WHAT the pause is holding back, or the switch is blind.
    """
    # The panel's overrides are re-read even while paused: the owner changes a
    # value, resumes, and the very next pass uses it.
    await load_runtime(outreach_state, db)
    # Chats the owner serves himself — a schedule, or a chat claimed by hand —
    # are out of the campaign, whatever the plan says: a target that entered
    # AFTER the claim (`add_chat` only detaches the rows it finds then) would
    # otherwise post beside the owner's own digest. Runs before the pause check:
    # the state must be right even while the campaign is switched off.
    owner_id = int(cfg.outreach_owner_id or 0)
    if owner_id:
        personal = await db.detach_personal_targets(owner_id)
        if personal:
            ev(f"outreach detached personal chats={personal} owner={owner_id}")
    if await paused(db):
        return {"paused": True, "joined": 0, "checked": 0, "rejected": 0,
                "left": 0, "gone": 0, "replies": 0, "posted": 0, "blocked": 0,
                "skipped": 0, "reason": "paused"}
    joined = await join_tick(outreach_state, alert_service, cfg, db, readers, engine_state=engine_state)
    ask = probe_asker(core, db, cfg)
    checked = await verify_tick(outreach_state, cfg, db, readers, ask=ask,
                                publish_cache=publish_cache)
    left = await leave_tick(outreach_state, cfg, db, readers)
    presence = await presence_tick(cfg, db, readers, publish_cache=publish_cache)
    await contacts_tick(cfg, db, readers)
    await score_tick(cfg, db, readers, ask=ask)
    posted = await dispatch_tick(core, outreach_state, ops_channel, alert_service, runner_state, cfg, db, bot, readers,
                                 publish_cache=publish_cache,
                                 inline_cache=inline_cache)
    replied = await replies_tick(ops_channel, cfg, db, readers)
    return {"paused": False, "joined": joined["joined"],
            "checked": checked["checked"], "rejected": checked["rejected"],
            "left": left["left"], "gone": presence["gone"],
            "replies": replied["reported"],
            "posted": posted["posted"], "blocked": posted["blocked"],
            "skipped": posted["skipped"], "reason": posted["reason"]}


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
        answer = await ask_model(core, prompt, max_tokens, usage_sink=usage)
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
    path = TOPICS_RESCAN_FILE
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
    is_forum, topic = await pick_topic(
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
    done = _rescan_done(PROBE_RESCAN_FILE)
    targets = [row for row in await db.list_outreach_targets(states=["joined"])
               if row["chat_id"] is not None and str(row["ref"]) not in done]
    targets.sort(key=lambda row: int(row["id"]))
    if not targets:
        await db.set_setting(PROBE_RESCAN_KEY, "done")
        ev(f"outreach probe rescan: done {len(done)} chat(s)")
        for chunk in reprobe_message(PROBE_RESCAN_FILE):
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
    verdict, note = await probe_chat(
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
    _rescan_append(PROBE_RESCAN_FILE,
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
    verdict, note = await probe_chat(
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
        is_forum, topic = await pick_topic(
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
        verdict, note = await probe_chat(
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


# ── выход из чатов, которые не подходят ────────────────────────────────────
# A chat the campaign refused — a language we do not serve, a listing board —
# is not ours to hold. The account gives the subscription slot back (500 per
# account, 1000 with Premium: the ceiling the joins run into) and stops being a
# stranger in somebody else's group. It is also what a human does: joined,
# looked, left. The step is separate from the refusal because leaving can fail
# (a flood limit, a hiccup) and has to be retried, not forgotten — the queue is
# `outreach_targets.left_at IS NULL`.
#
# Only our OWN reasons are left behind (`probe_verdict` is `foreign` or
# `board`). A forum with its topics switched off is a limit of OUR pipeline,
# not of the chat, and leaving it would throw away a chat the next release
# serves.
# The pause between two leavings. A person who joined, looked and left is
# normal; a metronome is a machine. 1–3 minutes, drawn fresh each time (the
# owner's rule, 22.11.2026).
LEAVE_PAUSE_MIN_SEC = 60.0
LEAVE_PAUSE_MAX_SEC = 180.0


def leave_pause() -> float:
    """How long this account waits before leaving the next chat, in seconds."""
    return random.uniform(LEAVE_PAUSE_MIN_SEC, LEAVE_PAUSE_MAX_SEC)
# Errors that mean «you are not in this chat»: the leaving already happened, or
# was never needed. Saying so keeps a stale target from looping for ever.
_LEAVE_DONE = ("UserNotParticipantError", "ChannelPrivateError",
               "PeerIdInvalidError", "ChatIdInvalidError")


async def leave_chat(client, target) -> Tuple[bool, str]:
    """Removes the account from one chat. `(done, note)`; never raises.

    A supergroup or channel is left with `LeaveChannelRequest`, a basic group
    (not migrated to a supergroup yet) with `DeleteChatUserRequest`. Being
    already out counts as done: there is no slot to give back, and a retry
    would only repeat the same answer.
    """
    chat_id = target["chat_id"]
    if chat_id is None:
        return True, "чата нет"
    try:
        entity = await engine.resolve_by_id(int(chat_id), client)
    except engine.ChatResolveError as exc:
        cause = exc.__cause__
        if publish.classify(cause) == publish.NETWORK:
            return False, f"сеть: {type(cause).__name__}"
        # Telegram hides a chat the account is no longer in, so «cannot
        # resolve» usually means we are already out — nothing to leave, and a
        # retry would loop for ever.
        return True, (f"не разрешается ({type(cause).__name__}), "
                      f"считаем, что вышли")
    try:
        if isinstance(entity, tl_types.Chat):
            me = await client.get_me()
            await client(functions.messages.DeleteChatUserRequest(
                chat_id=entity.id, user_id=me))
        else:
            await client(functions.channels.LeaveChannelRequest(channel=entity))
        return True, "вышли"
    except Exception as exc:
        name = type(exc).__name__
        if name in _LEAVE_DONE:
            return True, f"уже не в чате ({name})"
        return False, name


async def leave_tick(outreach_state, cfg, db, readers, limit: int = 1) -> Dict[str, Any]:
    """Gives back the slots of the refused chats, one at a time.

    One per pass, spaced by `leave_pause()` (1–3 minutes, random): a person who
    joined, looked and left is normal, but a metronome is what a script looks
    like. A failure keeps the target in the queue.
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if not owner_id:
        return {"left": 0, "failed": 0, "reason": "no owner configured"}
    # Same gate for the campaign owner's account as in `join_tick`: the pace is
    # what keeps a burst of join-leave cycles from looking like a script.
    owner_key = engine.reader_key(cfg, owner_id)
    wait = outreach_state.last_leave.get(owner_key, 0.0) - time.monotonic()
    if wait > 0:
        return {"left": 0, "failed": 0, "reason": "waiting",
                "wait": round(wait, 1)}
    targets = await db.list_outreach_to_leave(limit=limit)
    left = failed = 0
    waited = 0.0
    for target in targets:
        reader_key = target_reader(cfg, target)
        client = (readers or {}).get(reader_key)
        if client is None:
            ev(f"outreach leave skipped id={target['id']} "
               f"reader={reader_key} unavailable")
            continue
        # The pace is the ACCOUNT's: two accounts may leave two chats at once.
        wait = outreach_state.last_leave.get(reader_key, 0.0) - time.monotonic()
        if wait > 0:
            waited = max(waited, wait)
            continue
        done, note = await leave_chat(client, target)
        if not done:
            failed += 1
            await db.mark_outreach_left(target["id"], error=f"leave_failed:{note}")
            ev(f"outreach leave failed id={target['id']} ref={target['ref']} "
               f"note={note}")
            continue
        await db.mark_outreach_left(target["id"], left_at=now_stamp())
        # The base must stop saying we are a member of a chat we left: the run
        # path trusts exactly this record.
        if target["chat_id"] is not None:
            await db.upsert_membership(
                reader_key, int(target["chat_id"]), username=target["username"],
                title=target["title"], join_state="left")
        left += 1
        outreach_state.last_leave[reader_key] = time.monotonic() + leave_pause()
        ev(f"outreach left id={target['id']} ref={target['ref']} note={note}")
    if not left and not failed and waited:
        return {"left": 0, "failed": 0, "reason": "waiting",
                "wait": round(waited, 1)}
    return {"left": left, "failed": failed, "reason": None}


# ── присутствие в чате, который мы уже обслуживаем ──────────────────────────
# A joined target is not re-checked today: the next run would notice a missing
# membership, but only on its own slot — hours, sometimes a day later, and the
# reason reads «not a member» for BOTH «we were kicked» and «the owner left by
# hand». One permissions request per chat per day answers the question cheaply
# (it is the same request `publish.can_write` already makes) and separates the
# two cases: `has_left` means the owner walked out himself, the rest are a kick
# (Lols, admins) and keep the reason they already carry.
PRESENCE_CHECK_HOURS = 24.0
PRESENCE_PER_PASS = 5


async def presence_tick(cfg, db, readers, limit: int = PRESENCE_PER_PASS,
                        now: Optional[str] = None, *,
                        publish_cache) -> Dict[str, Any]:
    """One «is the account still inside?» check for joined chats.

    Runs once per chat per day, a few chats per pass: the request is free (no
    model, no messages) but it still goes to Telegram from the campaign
    account, so it keeps the campaign's own pace instead of a burst.

    A chat the account is no longer in becomes `blocked` with `left:by_owner`
    (the owner left it himself) or `left:<class>` (kicked, banned, deleted),
    the membership row becomes `left`, and `left_at` is stamped: the chat is
    off the rotation. Both are terminal — a chat the owner walked out of must
    not come back on its own, and a kick is retried with another account by
    hand (`tools/handover.py`). Anything unclear is «tomorrow».
    """
    now = now or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    next_stamp = ((datetime.fromisoformat(now)
                   + timedelta(hours=PRESENCE_CHECK_HOURS))
                  .replace(microsecond=0).isoformat())
    due = []
    for target in await db.list_outreach_targets(states=["joined"]):
        if target["chat_id"] is None:
            continue
        reader_key = target_reader(cfg, target)
        membership = await db.get_membership(reader_key, int(target["chat_id"]))
        stamp = (membership["next_check_at"]
                 if membership is not None else None) or ""
        if stamp and stamp > now:
            continue
        due.append((stamp, int(target["id"]), target, reader_key, membership))
    due.sort()
    checked = gone = 0
    for _, _, target, reader_key, membership in due[:max(1, int(limit))]:
        client = (readers or {}).get(reader_key)
        if client is None:
            continue
        status, note = await publish.can_write(client, int(target["chat_id"]),
                                               refresh=True, cache=publish_cache)
        if status == "left":
            # `note` names the cause: «left» is the participant's own exit
            # (`has_left`), everything else is a kick or a deleted chat. The
            # kick is written as `left:chat_banned` — the same reason the verify
            # step writes — so the manual list and `tools/handover.py` read one
            # vocabulary for «the chat threw us out».
            if note == "left":
                reason = "left:by_owner"
            elif note in ("kicked", "chat_banned"):
                reason = "left:chat_banned"
            else:
                reason = f"left:{note}"
            if note == "left":
                # The owner walked out himself (the admins asked him to, or the
                # chat is not worth it any more). Own state, own word on the
                # list, and the campaign never comes back on its own: a daily
                # look would put it back in the rotation if he returned.
                state = LEFT
                await db.mark_outreach_join(target["id"], LEFT, error=reason,
                                            count=False, why="presence")
            elif int(target["posts_ok"] or 0) == 0:
                # Thrown out before the first digest: the same verdict a chat
                # gives an account that has not passed its newbie gate, and the
                # pre-flight cannot tell it from a mute (`GATE`).
                state = GATE
                await db.mark_outreach_join(
                    target["id"], GATE, error=f"gate:{note}", count=False,
                    next_run_at=due_stamp(GATE_LOOK_HOURS), why="presence")
            else:
                state = "blocked"
                await db.mark_outreach_join(target["id"], "blocked",
                                            error=reason, count=False,
                                            why="presence")
            await db.upsert_membership(
                reader_key, int(target["chat_id"]),
                username=target["username"], title=target["title"],
                join_state="left")
            await db.mark_outreach_left(target["id"], left_at=now_stamp())
            gone += 1
            ev(f"outreach presence gone id={target['id']} ref={target['ref']} "
               f"reader={reader_key} reason={reason} state={state}")
            continue
        # Still inside (ok), muted (forbidden) or cannot tell (unknown): the
        # chat keeps its slot and is asked again tomorrow. A joined target with
        # no membership row gets one first — the schedule needs a row to live
        # in, or the chat would be asked on every pass.
        if membership is None:
            await db.upsert_membership(
                reader_key, int(target["chat_id"]),
                username=target["username"], title=target["title"],
                join_state="joined")
        await db.mark_presence_checked(reader_key, int(target["chat_id"]),
                                       next_stamp)
        checked += 1
    return {"checked": checked, "gone": gone}


async def chats_presence_tick(ops_channel, cfg, db, readers, limit: int = PRESENCE_PER_PASS,
                              now: Optional[str] = None, *,
                              publish_cache) -> Dict[str, Any]:
    """One «is the account still inside?» sweep over the OWNER's own chats.

    The campaign's sweep above covers the chats IT joined. These are the chats
    from the owner's list — the ones a schedule or the 📤 button publishes into
    — and a chat he walked out of by hand is exactly what must not receive
    another digest (26.11.2026: «админы просят уйти, я выхожу, а рассылка
    продолжает публиковать»). A chat is watched only while it is published
    into, so reading-only chats cost nothing.

    One permissions request per chat per day, a few chats per pass: the account
    is shared with the campaign, and a morning burst of two hundred checks is
    the pattern that gets an account restricted.

    Only the owner's OWN exit is acted on (`has_left`): a kick is the campaign's
    vocabulary and stays where it is — here the account may simply be muted, and
    a false «вы вышли» would switch a working chat off.
    """
    now = now or now_stamp()
    next_stamp = due_stamp(24.0)
    try:
        rows = await db.chats_to_watch(now)
    except Exception as exc:                       # noqa: BLE001
        ev(f"chats presence: lookup failed ({type(exc).__name__})")
        return {"checked": 0, "gone": 0, "reason": "lookup failed"}
    checked = gone = back = 0
    seen = set()
    for row in rows:
        key = (int(row["owner_id"]), int(row["chat_id"]))
        if key in seen:
            continue
        reader_key = await engine.reader_for_chat(
            cfg, db, int(row["owner_id"]), int(row["chat_id"]))
        if row["m_reader"] != reader_key:
            # The row of another account: this chat's answer comes from its own
            # reader, and a second row for the same chat must not double-ask.
            continue
        seen.add(key)
        if len(seen) > int(limit):
            break
        client = (readers or {}).get(reader_key)
        if client is None:
            continue
        status, note = await publish.can_write(client, int(row["chat_id"]),
                                               refresh=True, cache=publish_cache)
        if status == "left" and note == "left":
            if row["left_at"]:
                # Already marked: nothing changed, just keep it quiet.
                await db.mark_presence_checked(reader_key,
                                               int(row["chat_id"]),
                                               next_stamp, states=("left",))
                continue
            await db.mark_chat_left(int(row["owner_id"]), int(row["chat_id"]))
            await db.upsert_membership(reader_key, int(row["chat_id"]),
                                       username=row["username"],
                                       title=row["m_title"], join_state="left")
            # The next question is tomorrow, not on the next pass: a `left`
            # row is asked about once a day, like a joined one.
            await db.mark_presence_checked(reader_key, int(row["chat_id"]),
                                           next_stamp, states=("left",))
            await _notify_chat_left(ops_channel, cfg, row, reader_key, back=False)
            gone += 1
            ev(f"chats presence gone owner={row['owner_id']} "
               f"chat={row['chat_id']} reader={reader_key} reason=left:by_owner")
            continue
        if status == "ok" and row["left_at"]:
            # He walked back in (the admins changed their mind, or the chat is
            # worth it again): the mark goes away and the runs stop refusing.
            await db.clear_chat_left(int(row["owner_id"]), int(row["chat_id"]))
            await db.upsert_membership(reader_key, int(row["chat_id"]),
                                       username=row["username"],
                                       title=row["m_title"], join_state="joined")
            await _notify_chat_left(ops_channel, cfg, row, reader_key, back=True)
            back += 1
            ev(f"chats presence back owner={row['owner_id']} "
               f"chat={row['chat_id']} reader={reader_key}")
            await db.mark_presence_checked(reader_key, int(row["chat_id"]),
                                           next_stamp)
            continue
        await db.mark_presence_checked(reader_key, int(row["chat_id"]),
                                       next_stamp)
        checked += 1
    return {"checked": checked, "gone": gone, "back": back, "reason": None}


async def _notify_chat_left(ops_channel, cfg, row, reader_key: str, back: bool) -> None:
    """Tells the owner that his own exit stopped the publications into a chat.

    Silence would be worse than the message: the next scheduled run is refused,
    and an unexplained refusal looks like a bug. The reverse — he came back —
    is said for the same reason: the switch is still off, and only he can turn
    it on.
    """
    name = row["m_title"] or (f"@{row['username']}" if row["username"]
                              else str(row["chat_id"]))
    account = engine.reader_label(cfg, reader_key)
    if not await ops_channel.send("campaign", ops.chat_left_text(name, account, back),
                          parse_mode="HTML"):
        # The same rule as the captcha notice: an ops group that is missing
        # must not swallow the fact, so it falls back to the service log line
        # the caller already writes.
        ev(f"chats presence notice undelivered chat={row['chat_id']}")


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


async def promote_pending(db, reader_key: str, owner_key: str = "") -> int:
    """Targets whose join request the chat's admins approved meanwhile.

    The approval itself is discovered by the existing membership watcher
    (`service/membership.py`), which owns the growing re-check delay; this only
    follows it, so an approved chat returns to work. Pure DB, no network: safe
    to run on every tick.

    A join request HIDES the chat. Telegram answers «request sent» without the
    entity, so `join_target` stores such a target without a `chat_id` — while
    the membership row written by that same call already knows both the id and
    the username. Looking the target up by its own (absent) chat_id therefore
    never matched anything, and an approved chat stayed `pending` forever; the
    plan reference's username is the key that does match.

    The chat is attached (`link_outreach_target`) before the state changes: the
    run path reads `chats.publish_source`, and a campaign chat that is missing
    from that table would be summarised but never posted.

    The target goes to `checking`, not straight to `joined`: an approval says
    nothing about the account being allowed to write (the chat may still mute a
    new member) and nothing about what the chat is. Both the write-permission
    check and the content probe live in the verify step, so routing the approval
    through it is what keeps «`joined` means checked and probed» true.

    `owner_key` is the campaign owner's account, and it is what an UNPINNED
    target falls back to. Only the account that actually sent the request may
    read its answer: with a pool, a pass of account B must not close account A's
    pending chat as «nobody approved» — A's membership row is right there, B's
    does not exist (29.11.2026, found the same night: eight chats were set aside
    with a live membership).

    A request in a chat where we were already refused (`consent='refused'` on
    any row of the same chat) is closed instead of promoted: an approval would
    turn a «no» into a membership, and the leave step (`leave_tick`) then
    cancels the request itself.
    """
    targets = await db.list_outreach_targets(states=["pending"])
    if not targets:
        return 0
    fallback = owner_key or reader_key
    # The membership row is written under the account's own casing; the plan
    # reference is lower-cased by `refs.parse_chat_ref`.
    by_username = {}
    for row in await db.list_memberships(reader_key):
        if row["username"]:
            by_username.setdefault(str(row["username"]).lower(), row)
    moved = closed = 0
    for target in targets:
        # Whose request is this? The pin says it; an unpinned row is the
        # campaign owner's (the historical fallback). Another account's row is
        # not ours to close.
        belongs = (target["reader"] or "").strip() or fallback
        if belongs != reader_key:
            continue
        # The admin said no to us in this chat elsewhere: the request must not
        # become a membership, whatever this row's own `consent` says.
        reference = refs.parse_chat_ref(target["ref"])
        refused = await db.refused_chat_elsewhere(
            target["id"], chat_id=target["chat_id"],
            username=(reference.value if reference is not None
                      and reference.kind == "username" else target["username"]))
        if refused is not None or (target["consent"] or "") == "refused":
            await db.mark_outreach_join(
                target["id"], "blocked", error="chat_refused_elsewhere",
                count=False, why="approval:refused_elsewhere")
            ev(f"outreach pending refused id={target['id']} "
               f"ref={target['ref']} refused_in="
               f"{refused['campaign'] if refused is not None else 'self'}")
            closed += 1
            continue
        membership = None
        if target["chat_id"] is not None:
            membership = await db.get_membership(reader_key,
                                                 int(target["chat_id"]))
        else:
            reference = refs.parse_chat_ref(target["ref"])
            name = (reference.value
                    if reference is not None and reference.kind == "username"
                    else None)
            if name:
                membership = by_username.get(name)
        if membership is None:
            # Nothing will ever tell us this chat again: either the membership
            # watcher gave up (48 h) and dropped its row, or the reference was an
            # INVITE — and an invite keeps the chat hidden until the request is
            # approved, so there is no id to ask about. Closing the target is
            # honest: it lands on the manual work list with a reason, instead of
            # sitting in `pending` for ever where nobody looks.
            reference = refs.parse_chat_ref(target["ref"])
            reason = ("pending_invite" if reference is not None
                      and reference.kind == "invite" else "pending_gave_up")
            await db.mark_outreach_join(target["id"], "blocked", error=reason,
                                        count=False, why="approval-gone")
            ev(f"outreach pending closed id={target['id']} "
               f"ref={target['ref']} why={reason}")
            closed += 1
            continue
        if membership["join_state"] != "joined":
            continue
        if target["chat_id"] is None:
            await db.link_outreach_target(
                target["id"], int(membership["chat_id"]),
                username=membership["username"], title=membership["title"],
                publish_source=bool(target["publish"]))
        await db.mark_outreach_join(
            target["id"], "checking", joined_at=membership["joined_at"],
            next_run_at=due_stamp(VERIFY_FIRST_DELAY_SEC / 3600.0), count=False,
            why="approval")
        moved += 1
    if closed:
        ev(f"outreach pending: closed={closed} (see the manual list)")
    return moved


async def join_target(outreach_state, alert_service, cfg, db, client, reader_key: str, target,
                      engine_state=None) -> str:
    """Resolves and joins one target; returns its new join state.

    Every outcome is written to the target row, because the dispatcher and the
    report read it from there:

    * `verifying` — the join worked, but many chats mute a new member until an
      anti-spam captcha is passed, so the chat is not posted to until
      `verify_target` says the account may write (see the verify step below).
      The target is stored as `checking` (a check is pending, nothing is wrong
      yet) and becomes `verify` only when the check really reports a mute;
    * `pending` — the chat's admins must approve the request;
    * `failed` — retryable; `blocked` — enough attempts, or a reference that
      can never work;
    * `rejected` — a FORUM whose plan switched topics off (`topics: 0`) is
      refused BEFORE the join: the account never becomes a member, so there is
      nothing to leave later. The topic LIST itself cannot be read before the
      join (`channels.getForumTopics` answers CHANNEL_PRIVATE until we are in),
      so a forum with no live topic is judged after the join and left by the
      two-day rule. A chat whose admin already refused us in another campaign
      row is refused the same way: a refusal belongs to the CHAT, and a second
      account's knock is a second footprint that gets it banned too;
    * `cap` — the account's daily join budget is spent: a fault of the day, not
      of the chat, so it does not count as an attempt.

    The `chats` row is created as soon as the id is known (the run path needs
    it for `publish_source`), whichever way the join went.
    """
    reference = refs.parse_chat_ref(target["ref"])
    if reference is None:
        await db.mark_outreach_join(target["id"], "blocked", error="bad_ref")
        return "blocked"

    # An admin's refusal closes the CHAT, not the campaign row that heard it:
    # every pass reads all rows, so a duplicate row would look like a fresh,
    # never-refused chat. 2.12.2026: g2000000003 asked to join «Технические
    # писатели», where `consent='refused'` had stood since 20.11.
    refused = await db.refused_chat_elsewhere(
        target["id"], chat_id=target["chat_id"],
        username=(reference.value if reference.kind == "username"
                  else target["username"]))
    if refused is not None or (target["consent"] or "") == "refused":
        await db.mark_outreach_join(
            target["id"], "blocked", error="chat_refused_elsewhere",
            count=False, why="join:refused_elsewhere")
        ev(f"outreach prejoin refused id={target['id']} ref={target['ref']} "
           f"refused_in={refused['campaign'] if refused is not None else 'self'}")
        # `rejected`, not `blocked`: nothing was sent to Telegram, so the
        # account's daily join budget must not be charged (`join_tick`).
        return "rejected"

    entity = None
    try:
        if reference.kind == "invite":
            entity, state, detail = await engine.join_by_invite(
                reference.value, db, reader_key, cfg.max_joins_per_day, client,
                join_min_interval=cfg.join_min_interval, via="campaign",
                engine_state=engine_state)
        else:
            entity = await engine.resolve_username(reference.value, client)
            # One answer IS available before the join: the entity's `forum`
            # flag. The TOPIC LIST is not — `channels.getForumTopics` answers
            # CHANNEL_PRIVATE until the account is a member (checked on
            # core.telegram.org, 1.12.2026), so a forum can only be judged
            # after the join. The plan's `topics: 0` is the one refusal that
            # needs no list: a forum that must not be served is not worth a
            # join and a leave.
            if (getattr(entity, "forum", False)
                    and not int(target["topics"] or 0)):
                await db.mark_outreach_topic(target["id"], None, None,
                                             TOPIC_NONE)
                await db.mark_outreach_join(
                    target["id"], "rejected", error="topics_disabled",
                    count=False, why="join:topics_disabled")
                ev(f"outreach prejoin refused id={target['id']} "
                   f"ref={target['ref']} why=topics_disabled")
                return "rejected"
            state, detail = await engine.ensure_membership(
                entity, db, reader_key, cfg.max_joins_per_day, client,
                join_min_interval=cfg.join_min_interval, via="campaign",
                engine_state=engine_state)
    except engine.ChatResolveError as exc:
        entity, state = None, "failed"
        # Keep WHY: the bare code («failed») told us nothing while a chat was
        # failing twice in a row, and the cause had to be guessed at.
        detail = f"{exc.code}: {exc.detail}"[:160] if exc.detail else exc.code
        if exc.code not in PERMANENT_RESOLVE_CODES:
            wait = flood_seconds(exc.detail)
            if wait:
                # Back the whole account off: answering the same request sooner
                # only extends the pause.
                outreach_state.next_join[reader_key] = max(
                    outreach_state.next_join.get(reader_key, 0.0),
                    time.monotonic() + min(wait + 30, 3600))
            await db.mark_outreach_join(target["id"], "failed", error=detail,
                                        count=False,
                                        next_run_at=due_stamp(JOIN_RETRY_HOURS))
            ev(f"outreach join transient id={target['id']} "
               f"ref={target['ref']} reason={detail}")
            return "failed"

    if state == "joined":
        chat_id, username, title = engine._entity_fields(entity)
        await db.link_outreach_target(target["id"], chat_id, username=username,
                                      title=title,
                                      publish_source=bool(target["publish"]))
        # Not `joined` yet: a chat may mute a new member until a captcha is
        # passed, and posting during that window is exactly what its anti-spam
        # bot is watching for. `verify_tick` promotes it once the account may
        # write.
        await db.mark_outreach_join(
            target["id"], "checking", joined_at=now_stamp(),
            next_run_at=due_stamp(VERIFY_FIRST_DELAY_SEC / 3600.0),
            why="join")
        return "verifying"

    if state == "failed" and detail == "daily join cap reached":
        await db.mark_outreach_join(target["id"], "failed", error=detail,
                                    count=False)
        return "cap"

    if state == "failed" and detail == engine.ACCOUNT_RESTRICTED:
        # The ACCOUNT is restricted, not this chat: the target keeps its
        # attempts and returns to the queue, while every join of the account
        # stops for a day. One alert per account, not per target.
        until = await pause_joins(db, reader_key, detail)
        await db.mark_outreach_join(
            target["id"], "failed", error=detail, count=False,
            next_run_at=due_stamp(JOIN_RETRY_HOURS))
        ev(f"outreach join account restricted reader={reader_key} "
           f"until={until} ref={target['ref']}")
        await alert_service.notify(
            "join_account", user_id=int(cfg.outreach_owner_id or 0) or None,
            dedup_key=f"join_account:{reader_key}",
            fields={"reader": reader_key, "until": _msk_short(until)})
        return "restricted"

    attempts = int(target["join_attempts"] or 0) + 1
    limit = max(1, int(cfg.outreach_join_attempts or 1))
    if state == "pending":
        # Not a failure: only the chat's admins can let the account in. For a
        # PUBLIC NAME the entity is already in hand — it came from
        # `resolve_username`, not from the join — so the chat is attached right
        # away: the report shows it while the request waits, and the run path
        # has the row it needs the moment the request is approved. An INVITE
        # hides the chat (`entity is None`), which is why the target then has
        # neither id nor name.
        if entity is not None:
            chat_id, username, title = engine._entity_fields(entity)
            await db.link_outreach_target(
                target["id"], chat_id, username=username, title=title,
                publish_source=bool(target["publish"]))
        await db.mark_outreach_join(target["id"], "pending", error=detail,
                                    why="join:request")
        return "pending"
    if attempts >= limit:
        await db.mark_outreach_join(target["id"], "blocked", error=detail)
        return "blocked"
    await db.mark_outreach_join(target["id"], "failed", error=detail)
    return "failed"


def pick_join_account(keys, joins_today):
    """The account a NEW chat goes to: the one with the fewest joins today.

    Ties follow `keys` order (the campaign owner's account first), so two free
    accounts alternate instead of one taking the whole day: that split is what
    the pool exists for (owner's rule, 29.11.2026). Only the daily JOIN count
    decides — pacing, the daily cap and the subscription limit are per-account
    gates already, and mixing them in would let one account soak up a day.
    """
    best = ""
    best_count = None
    for key in keys:
        count = int(joins_today.get(key, 0) or 0)
        if best_count is None or count < best_count:
            best, best_count = key, count
    return best


def join_account_for(target, owner_key: str, available, joins_today) -> str:
    """The account that serves one queued target — "" when the chat must wait.

    Three rules, and only the first one distributes:

    * a pinned chat keeps its account (`available` or not — it is not moved);
    * a chat NOBODY has knocked at yet (`join_attempts == 0`, never joined) is
      the pool's to spread: `pick_join_account`;
    * everything else keeps the campaign owner's account. A chat that a previous
      account already tried and failed on is NOT a new chat: handing it to a
      fresh account is an automatic handover, and that is how a second account
      gets burned (docs/chat_select.md). The decision stays with a human.
    """
    pinned = (target["reader"] or "").strip()
    if pinned:
        return pinned if pinned in available else ""
    if int(target["join_attempts"] or 0) == 0 and not target["joined_at"]:
        return pick_join_account(available, joins_today)
    return owner_key if owner_key in available else ""


async def join_tick(outreach_state, alert_service, cfg, db, readers, max_joins: int = 1,
                    engine_state=None) -> Dict[str, Any]:
    """Joins a few queued chats of the campaign, one at a time.

    Two brakes, and they do different jobs:

    * the campaign's OWN pace (`outreach_join_min_sec`..`outreach_join_max_sec`,
      random): after every request to Telegram the next one is scheduled a
      random 1.5-15 minutes away, so a hundred joins spread over a day instead
      of arriving as a burst. Uneven pauses are the point: a metronome is a
      machine signature, and the account doing the joining is the one that
      sends everything;
    * the account's daily budget (`BOT_MAX_JOINS_PER_DAY`, shared with the
      guests who use the same reader). It is checked before every attempt, so
      a spent budget ends the tick without being counted as a failed join.

    Two more gates belong to the ACCOUNT, not the chat: a Telegram restriction
    (`joins_paused`) stops every join until it is lifted, and the first join of
    a new day is spread over the first hour (`first_join_wait`) instead of
    firing at 00:00:00.

    With more than one campaign account the NEW chats are split between them
    (`pick_join_account`: the fewest joins today wins, ties in campaign order),
    and the chosen account is pinned to the target before the join. A chat that
    already has an account is never moved by this: a working chat changes hands
    only by a human decision (`tools/handover.py`).

    `max_joins` is 1 by default: one Telegram join per call is enough, because
    the pace above is what limits the rate.
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if not owner_id:
        return {"joined": 0, "failed": 0, "reason": "no owner configured"}
    owner_key = engine.reader_key(cfg, owner_id)
    # Accounts that may take a NEW chat, in priority order: the campaign owner's
    # account first, then the pool (`campaign_keys`). The guest reader is never
    # here — `campaign_keys` leaves it out, and its cleanliness is the
    # protection that keeps guests' chats readable.
    keys = []
    for key in (owner_key,) + tuple(getattr(cfg, "campaign_keys", ()) or ()):
        if key and key not in keys:
            keys.append(key)
    clients = readers or {}
    day = quota.day_key()
    budget = int(cfg.max_joins_per_day)
    joins_today: Dict[str, int] = {}
    available: list = []
    # Why an account cannot take a chat now. Two wordings: the classic one (a
    # single-account campaign reads it as before) and one with the account named
    # (a pool has to say WHICH account waits).
    problems: list = []
    for key in keys:
        if clients.get(key) is None:
            problems.append((key, f"reader {key} unavailable",
                             f"reader {key} unavailable", 0.0))
            continue
        # Approvals and the pace belong to the ACCOUNT: a join request and a
        # pause are per account, never shared between them. `owner_key` tells
        # the pass which account an UNPINNED target belongs to.
        await promote_pending(db, key, owner_key)
        seed_join_pace(outreach_state, cfg, key, await db.last_join_stamp(key))
        paused = await joins_paused(db, key)
        if paused:
            problems.append((key, f"account restricted until {paused['until']}",
                             f"account {key} restricted", 0.0))
            continue
        wait = outreach_state.next_join.get(key, 0.0) - time.monotonic()
        if wait > 0:
            problems.append((key, "waiting", f"account {key} waiting", wait))
            continue
        if await db.count_joins_for_day(key, day) >= budget:
            problems.append((key, "daily join cap reached",
                             f"account {key} daily join cap reached", 0.0))
            continue
        spread = first_join_wait(key, spread_min=cfg.join_start_spread_min)
        if spread > 0:
            problems.append((key, "day start spread",
                             f"account {key} day start spread", spread))
            continue
        joins_today[key] = await db.count_joins_for_day(key, day)
        available.append(key)
    if not available:
        if len(keys) == 1:
            _, classic, _, wait = problems[0]
            out = {"joined": 0, "failed": 0, "reason": classic}
            if wait > 0:
                out["wait"] = round(wait, 1)
            return out
        return {"joined": 0, "failed": 0,
                "reason": "; ".join(row[2] for row in problems)
                or "no account free"}

    joined = failed = 0
    reason = None
    for _ in range(max(1, int(max_joins))):
        # One target per pass, but the QUEUE is scanned: the head may belong to
        # an account that is paced or out of budget while another account could
        # join right now.
        targets = await db.pending_outreach_joins(now_stamp(), limit=10)
        if not targets:
            break
        picked = None
        for target in targets:
            key = join_account_for(target, owner_key, available, joins_today)
            if not key:
                continue
            picked = (target, key)
            break
        if picked is None:
            break
        target, reader_key = picked
        if not (target["reader"] or "").strip():
            # The pin goes in BEFORE the join: verify and publish follow it, and
            # a chat must never be read by an account that did not enter it.
            await db.set_target_reader(target["id"], reader_key)
        client = clients[reader_key]
        state = await join_target(outreach_state, alert_service, cfg, db, client, reader_key, target,
                                  engine_state=engine_state)
        if state == "restricted":
            # The account is paused until tomorrow: continuing the pass would
            # only repeat the same refusal.
            reason = "account restricted"
            break
        # A request reached Telegram: the pace starts over, whatever it
        # answered. `pending` and `cap` need no waiting — nothing was spent.
        if state in ("verifying", "failed", "blocked", "rejected"):
            arm_join_pace(outreach_state, cfg, reader_key)
            if reader_key in available:
                available.remove(reader_key)
            # A refusal BEFORE the join spent reads, not a join: it must not
            # eat the account's daily join budget, but it does take the pace
            # slot, so the next chat is not looked at in the same minute.
            if state != "rejected":
                joins_today[reader_key] = joins_today.get(reader_key, 0) + 1
        if state == "verifying":
            joined += 1
        elif state == "pending":
            # The request is already in the admins' queue: immediate retries
            # would only repeat it.
            break
        elif state in ("failed", "blocked"):
            failed += 1
        elif state == "cap":
            reason = "daily join cap reached"
            break
    if joined or failed:
        ev(f"outreach join tick: joined={joined} failed={failed}")
    return {"joined": joined, "failed": failed, "reason": reason}


# ── an account Telegram itself restricted ───────────────────────────────
# `PEER_FLOOD` is not a verdict about the chat: Telegram has limited the whole
# ACCOUNT (spam reports, @SpamBot). Retrying the queue from it repeats the same
# refusal, so every join of that account stops for a day, while the chat keeps
# its attempts and goes back to the queue. The pause is stored, not kept in
# memory: a restart must not hand the account a fresh try.
JOIN_PAUSE_HOURS = 24.0
JOIN_PAUSE_KEY = "outreach.join_paused."


def _still_ahead(stamp: Optional[str]) -> bool:
    """True while an ISO timestamp is in the future (an account pause)."""
    if not stamp:
        return False
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment > datetime.now(timezone.utc)


def _msk_short(stamp: Optional[str]) -> str:
    """`28.11 12:58 МСК` — a pause the owner can read at a glance."""
    try:
        moment = datetime.fromisoformat(str(stamp))
    except ValueError:
        return str(stamp or "")
    return moment.strftime("%d.%m %H:%M") + " МСК"


def first_join_wait(reader: str, now: Optional[datetime] = None,
                    spread_min: int = 60) -> float:
    """Seconds left before this account's first join of the day may start.

    The daily budget resets at MSK midnight, and the campaign used to fire its
    first join in the same second every night: a metronome no person keeps. The
    start is spread over the first hour. The minute is derived from the account
    and the date, so it is stable across restarts (no free re-roll) and two
    accounts do not begin together.
    """
    spread = min(60, max(0, int(spread_min or 0)))
    if not spread:
        return 0.0
    now = now or datetime.now(main.MSK)
    if now.hour:
        return 0.0
    digest = hashlib.sha1(
        f"{reader}:{now.date().isoformat()}".encode()).digest()
    # 1..spread-1 when there is room: never the sharp 00:00:00 again.
    minute = (1 + digest[0] * (spread - 1) // 256) if spread > 1 else 0
    start = now.replace(minute=0, second=0, microsecond=0) + timedelta(
        minutes=minute)
    return max(0.0, (start - now).total_seconds())


async def joins_paused(db, reader: str) -> Optional[Dict[str, str]]:
    """This account's join pause, or None when it may join.

    Two sources: a refusal recorded here, and the publication path's own
    account pause (`account_state`). Both mean Telegram restricted the account,
    so neither may be ignored by the other kind of action.
    """
    raw = await db.get_setting(JOIN_PAUSE_KEY + reader)
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
        if _still_ahead(data.get("until")):
            return {"until": _msk_short(data.get("until")),
                    "reason": data.get("reason") or engine.ACCOUNT_RESTRICTED}
        await db.delete_setting(JOIN_PAUSE_KEY + reader)
    state = await db.get_account_state(reader)
    if state is not None and _still_ahead(state["until"]):
        return {"until": _msk_short(state["until"]),
                "reason": state["reason"] or engine.ACCOUNT_RESTRICTED}
    return None


async def pause_joins(db, reader: str, reason: str,
                      hours: float = JOIN_PAUSE_HOURS) -> str:
    """Stops every join of this account until `hours` from now; returns it."""
    until = due_stamp(hours)
    await db.set_setting(JOIN_PAUSE_KEY + reader,
                         json.dumps({"until": until, "reason": reason},
                                    ensure_ascii=False))
    return until


# The campaign's own pace, per reader account: when the next join may happen.
# In memory on purpose — a restart merely re-arms it, and nothing else reads it.


def join_pause(outreach_state, cfg) -> float:
    """How long to wait before the next join (seconds, random in the range).

    The range comes from the panel when it was set there, otherwise from
    BOT_CONFIG.txt (`_seconds`).
    """
    low = _seconds(outreach_state, cfg, JOIN_MIN_KEY, "outreach_join_min_sec")
    high = _seconds(outreach_state, cfg, JOIN_MAX_KEY, "outreach_join_max_sec")
    if high <= low:
        return low
    return random.uniform(low, high)


def arm_join_pace(outreach_state, cfg, reader_key: str) -> float:
    """Schedules the next join of this account; returns the pause in seconds.

    Never SHORTENS an existing wait: a flood back-off (`join_target` sets it
    from what Telegram asked for) would be cut back to a routine 1.5-15 minutes
    by the next call, and asking again too early only extends the pause.
    """
    pause = join_pause(outreach_state, cfg)
    deadline = time.monotonic() + pause
    outreach_state.next_join[reader_key] = max(outreach_state.next_join.get(reader_key, 0.0), deadline)
    return pause


# ── the manual work list ─────────────────────────────────────────────────────
# Chats the campaign could not enter are NOT thrown away: they go into a file
# the owner works through by hand, because a chat we could not enter is still a
# chat he may enter himself. Nothing here deletes a target — a failure leaves a
# record (`join_state`), and this file is that record, readable.

def manual_link(target) -> str:
    """A link the owner can open himself: `t.me/name`, or the invite back.

    A private chat is reached by the invite it was added with, so the invite is
    returned rather than an id: an id is not a key. A chat known only by its
    marked id (the plan named no username and no invite) gets no link — there
    is nothing openable about it, and a wrong link is worse than none.
    """
    reference = refs.parse_chat_ref(target["ref"])
    if reference is None:
        return ""
    if reference.kind == "invite":
        return f"https://t.me/+{reference.value}"
    return f"https://t.me/{reference.value}"


def manual_action(state: str, error: Optional[str]) -> str:
    """What the owner can do about this chat, in his own words."""
    text = str(error or "")
    if state == "verify":
        return ("зайти как @Campaignreader и пройти проверку чата (капчу), "
                "потом чат вернётся в работу сам")
    if state == GATE:
        return ("чат не пускает новых участников писать (анти-спам): проверяем "
                "его раз в сутки — если это была капча, пройдите её в своём "
                "клиенте под @Campaignreader")
    if state == LEFT:
        return ("вы сами вышли из этого чата (например, по просьбе админов) — "
                "сводка сюда не публикуется; вернётся, если снова войдёте")
    if state == "rejected":
        return ("не подходит: доска объявлений, чужая языковая аудитория или "
                "форум с темами — причина и цифры в отчёте, поле probe_note")
    if state == "pending":
        return "заявка ждёт одобрения админов чата — решают только они"
    if state == "dropped":
        return "убрано из текущего плана; вернётся, если добавить в файл-план"
    if state == "failed":
        return "попытки вступления ещё идут, делать ничего не нужно"
    if text.startswith("left:by_owner"):
        return ("вы сами вышли из этого чата — сводка сюда не публикуется; "
                "вернётся, если снова войдёте")
    if text.startswith("left:"):
        return "нас выгнали из чата (анти-спам или админы)"
    if text.startswith("verify_timeout:"):
        return ("капчу (проверку чата) так и не прошли — пройдите её в своём "
                "клиенте как @Campaignreader, и чат вернётся в работу сам")
    if text.startswith(restriction.PREFIX):
        ends = restriction.human(text)
        return ("анти-спам-бот чата заглушил наш аккаунт"
                + (f" {ends}" if ends else "")
                + " — публикация сюда остановлена; права проверяются раз в "
                  "сутки, и чат вернётся в работу, когда мьют кончится")
    if text.startswith(ANTISPAM_STOP):
        return ("анти-спам-бот чата заглушил наш аккаунт за спам — решили "
                "больше сюда не публиковать; вернуть можно только вручную "
                "(сбросом статуса)")
    if text.startswith("bad_ref"):
        return "ссылка в файле-плане не распознана"
    if text.startswith("publish_removing"):
        return ("чат удаляет опубликованные саммари — публикация сюда "
                "остановлена; вернуть можно сбросом в панели «📣 Публикации»")
    if text.startswith("publish_blocked"):
        return ("чат запретил публикацию (мьют, бан или нет прав) — "
                "публикация сюда остановлена")
    if text.startswith("not_member"):
        return ("аккаунта нет в чате: он вышел или его выгнали; вступить "
                "заново можно вручную")
    if text.startswith("entity_unresolved"):
        return ("аккаунт не может открыть чат — его выгнали, забанили или чат "
                "удалён; доступ проверяется раз в сутки, сам не вернётся")
    if text.startswith("pending_gave_up"):
        return "заявку так и не одобрили за 48 часов — решают только админы чата"
    if text.startswith("pending_invite"):
        return "заявка по ссылке-приглашению осталась без ответа"
    if text.startswith("forum_lookup"):
        return "не удалось получить список тем форума — попробуйте вручную"
    if text.startswith("run_failed") or text.startswith("topic_retry"):
        return "последний прогон не удался — чат вернётся в работу по расписанию"
    if "daily join cap" in text:
        return "не хватило суточного лимита вступлений — попадёт в следующие дни"
    return "вступление не удалось; можно попробовать вручную"


async def manual_rows(db, campaign: Optional[str] = None,
                      reader_key: Optional[str] = None) -> list:
    """Every target that did not end up joined, ready for the CSV.

    Ordered so the actionable ones come first (a passed check returns a chat to
    work), then the ones nobody can help, then the record-keeping rows.

    `reader_key` is the campaign owner's account, used only for a target written
    before the pool (`outreach_targets.reader` empty) — the same fallback the
    report uses, so the two files name the account the same way.
    """
    order = {state: index for index, state in enumerate(MANUAL_STATES)}
    targets = await db.list_outreach_targets(campaign=campaign,
                                             states=list(MANUAL_STATES))

    def priority(row):
        """Actionable first: a captcha can still be passed, a ban cannot.

        A chat that muted us until a captcha is passed becomes `blocked` when
        the wait is over (`verify_timeout:muted`), and it then sat among 137
        other dead chats — page 17 of the panel, where nobody looks. It is the
        one kind of `blocked` that a human can fix in a minute, so it goes to
        the top with the chats that are still in `verify`.
        """
        state = row["join_state"]
        error = str(row["last_join_error"] or "")
        fixable = (state in ("verify", GATE)
                   or (state == "blocked" and error.startswith(
                       ("verify_timeout", "gate_timeout"))))
        return (0 if fixable else 1, order.get(state, 99), row["id"])

    targets.sort(key=priority)
    rows = []
    for target in targets:
        rows.append({
            "campaign": target["campaign"],
            "state": target["join_state"],
            "action": manual_action(target["join_state"],
                                    target["last_join_error"]),
            "ref": target["ref"],
            "link": manual_link(target),
            "chat_id": target["chat_id"] if target["chat_id"] is not None else "",
            "account": (target["reader"] or "").strip() or (reader_key or ""),
            "username": target["username"] or "",
            "title": target["title"] or "",
            "attempts": target["join_attempts"],
            "last_error": target["last_join_error"] or "",
            "joined_at": target["joined_at"] or "",
            "updated_at": target["updated_at"] or "",
        })
    return rows


def _write_csv(path: str, columns, rows: list) -> int:
    """Writes a CSV through a temp file + `os.replace` (atomic).

    The temp file is opened plainly, not with `tempfile.mkstemp`: mkstemp always
    creates it 0600, and these two files are read by the OPERATOR (the report in
    a spreadsheet, the manual list by hand) — under a different user, like the
    rest of the repo. A plain `open` takes the process umask instead, which is
    what `service/backup.py` relies on too. Replacing needs write access to the
    directory, not to the file, so this also keeps working when the previous
    file belongs to someone else.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(list(columns))
            for row in rows:
                writer.writerow([row.get(name, "") for name in columns])
        os.replace(temporary, path)
    except BaseException:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise
    return len(rows)


async def write_manual(outreach_state, db, path: str, campaign: Optional[str] = None,
                       reader_key: Optional[str] = None) -> int:
    """Rewrites the manual work list; returns how many chats it holds.

    Rewritten from scratch every time on purpose: a chat that came back to life
    (the owner passed its check) must leave the list, or the list stops being
    trustworthy.
    """
    rows = await manual_rows(db, campaign=campaign, reader_key=reader_key)
    written = _write_csv(path, MANUAL_COLUMNS, rows)
    signature = _rows_signature(rows, MANUAL_COLUMNS)
    if outreach_state.last_manual_sig.get(path) != signature:
        outreach_state.last_manual_sig[path] = signature
        ev(f"outreach manual list: {written} chat(s) -> "
           f"{os.path.basename(path)}")
    return written


# ── the dispatcher: one summary at a time ────────────────────────────────────
# The campaign posts through `runner.run_for_owner` — the SAME path the buttons
# and the schedules use, so a campaign post is queued, charged, checked against
# the chat's health and journaled exactly like any other. Two differences:
# `origin="campaign"` (the owner is not told: he did not ask just now) and the
# pace below.
#
# Serial on purpose. `runner_state.active_summaries` allows one run per owner, and the
# owner of a campaign is the sending account: one summary at a time is what
# keeps the account's behaviour unremarkable. 1000 chats then take hours, which
# the owner accepted.

async def count_new(client, chat_id: int, limit: int, since: Optional[str],
                    topic_id: Optional[int] = None) -> Optional[int]:
    """How many of the newest `limit` messages are newer than `since`.

    One read and no tokens: these are the very messages the summary would be
    about, so the threshold costs nothing beyond the request itself. `None`
    means «unknown» (no stamp to compare with, or a read that failed) and the
    caller then runs without the minimum — a bar we cannot measure must never
    silence a chat.

    Dates are compared, not message ids: the only boundary a target keeps is the
    time of its last post (`last_post_at`), and an id watermark would need a new
    column for a precision nobody here needs.
    """
    if not since:
        return None
    try:
        moment = datetime.fromisoformat(str(since))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        entity = await client.get_entity(chat_id)
        messages = await client.get_messages(
            entity, limit=int(limit), reply_to=topic_id or None)
    except Exception as exc:
        ev(f"outreach count failed chat_id={chat_id}: {type(exc).__name__}")
        return None
    recent = 0
    for message in messages or []:
        date = getattr(message, "date", None)
        if date is None:
            continue
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        if date > moment:
            recent += 1
    return recent


async def dispatch_target(core, outreach_state, ops_channel, alert_service, runner_state, cfg, db, bot, readers, target,
                          publish_cache, inline_cache) -> str:
    """Runs one summary for one target; returns what happened to it.

    `posted` — the summary went out (or the run was refused before spending
    tokens, with the chat's health unchanged: that is a retry next interval).
    `blocked` — the target is off the rotation for good, with the reason
    written down: the chat refuses us (`publish_state`), it is gone, or the
    plan's period is unreadable. Failures are mirrored into the target because
    a chat that refuses us would otherwise be picked up and refused again on
    every interval, crowding out the chats that do work.
    """
    owner_id = int(target["owner_id"])
    reader_key = target_reader(cfg, target)
    reader = (readers or {}).get(reader_key)
    if target["chat_id"] is None:
        # A `joined` target always knows its chat; without one there is nothing
        # to post to, so this is bad data, not a chat to retry.
        await db.mark_outreach_join(target["id"], "blocked",
                                    error="no_chat_id", count=False)
        ev(f"outreach dispatch no chat id id={target['id']}")
        return "blocked"
    chat_id = int(target["chat_id"])
    # The run and the publisher read the account from the CHAT row
    # (`chats.reader`), so the row is kept in step with the target: a chat
    # handed over by `tools/handover.py` must be read and posted by its new
    # account, and one row disagreeing with the other is how a post goes out
    # from an account that is not in the chat.
    await db.pin_chat_reader(owner_id, chat_id, reader_key)

    # A forum is served by ONE topic (docs/chat_select.md). The topic is picked
    # at verify for a fresh join; this covers a target joined before the
    # feature, and a topic that was closed since. `topic_state == TOPIC_CHAT`
    # is the recorded answer "this is not a forum", so an ordinary chat pays
    # this lookup exactly once, never per post.
    forum_topic_id = target["topic_id"]
    topic_title = target["topic_title"] or ""
    topic_state = target["topic_state"] or ""
    topics_enabled = int(target["topics"] or 0) > 0
    if not topics_enabled and topic_state in (TOPIC_OK, TOPIC_NONE):
        # The plan switched forums off after the chat had been recognised as
        # one. Skipping is the point: a post without a topic would land in
        # «General». The target stays joined; nothing is deleted.
        await db.mark_outreach_post(
            target["id"], False, error_class="topics_disabled",
            next_run_at=due_stamp(target["interval_hours"]))
        ev(f"outreach dispatch topics disabled id={target['id']}")
        return "failed"
    if (not forum_topic_id and topic_state != TOPIC_CHAT
            and reader is not None):
        is_forum, topic = await pick_topic(reader, chat_id)
        if is_forum is None:
            # OUR look failed — the chat refused nothing. This is the same
            # «cannot find the chat» as a failed permission check, so it goes to
            # the verify step's counted retries instead of a whole interval of
            # silence (17.11: after a restart the reader could not resolve six
            # chats that had already posted, and the dispatcher parked each for
            # a day). One place decides when a failed look becomes a verdict.
            await db.mark_outreach_join(
                target["id"], "checking", error="entity_lookup",
                next_run_at=due_stamp(VERIFY_RETRY_SEC / 3600.0),
                count=False, why="dispatch:lookup",
                verify_attempts=int(target["verify_attempts"] or 0) + 1)
            ev(f"outreach dispatch lookup failed id={target['id']} "
               f"try={int(target['verify_attempts'] or 0) + 1}"
               f"/{ENTITY_GIVE_UP_ATTEMPTS}")
            return "failed"
        if is_forum and not topics_enabled:
            await db.mark_outreach_topic(target["id"], None, None, TOPIC_NONE)
            await db.mark_outreach_post(
                target["id"], False, error_class="topics_disabled",
                next_run_at=due_stamp(target["interval_hours"]))
            ev(f"outreach dispatch topics disabled id={target['id']}")
            return "failed"
        if is_forum and topic is None:
            # No suitable topic: not a failure of the chat and not a post. The
            # target stays joined and the choice is retried next interval — but
            # only for two days: a chat we cannot serve holds the subscription
            # slot and a place in the operator's list for ever otherwise
            # (owner's rule, 1.12.2026).
            waited = hours_since(target["topic_none_since"])
            if waited is not None and waited >= TOPIC_NONE_GIVE_UP_HOURS:
                await db.mark_outreach_topic(target["id"], None, None,
                                             TOPIC_NONE)
                await db.mark_outreach_join(
                    target["id"], "rejected", error="no_topic", count=False,
                    why="dispatch:no_topic")
                ev(f"outreach topic refused id={target['id']} "
                   f"ref={target['ref']} waited={waited:.0f}h — выходим")
                return "rejected"
            await db.mark_outreach_topic(target["id"], None, None, TOPIC_NONE)
            await db.start_topic_none(target["id"], now_stamp())
            await db.mark_outreach_skip(
                target["id"], next_run_at=due_stamp(target["interval_hours"]),
                error_class="no_suitable_topic")
            ev(f"outreach dispatch no suitable topic id={target['id']}")
            return "skipped"
        if topic is not None:
            forum_topic_id = topic["id"]
            topic_title = topic["title"]
            await db.mark_outreach_topic(target["id"], forum_topic_id,
                                         topic_title, TOPIC_OK)
            await db.clear_topic_none(target["id"])
            ev(f"outreach dispatch topic id={target['id']} "
               f"topic={forum_topic_id}")
        else:
            await db.mark_outreach_topic(target["id"], None, None, TOPIC_CHAT)

    # ONE number decides (see `window_size`): the digest covers the newest W
    # messages, and a later post happens only when W have accumulated since the
    # previous one, so the window never repeats the previous digest. The FIRST
    # post has no bar — the window itself is its size. A check that finds less
    # than W moves the target to the next check (2 h by default), not to the
    # next cadence slot: material is counted from the last post, so a quiet chat
    # simply takes longer to fill its window.
    limit = window_size(outreach_state, target)
    if not target["first_post"] and reader is not None:
        recent = await count_new(reader, chat_id, limit,
                                 target["last_post_at"], forum_topic_id)
        if recent is not None and recent < limit:
            await db.mark_outreach_skip(
                target["id"], next_run_at=due_stamp(check_hours(cfg)),
                note=f"мало новых: {recent} из {limit}")
            ev(f"outreach dispatch skipped id={target['id']} "
               f"new={recent} need={limit}")
            return "skipped"
    parsed = parse_limit(str(limit))

    # Side channel from the runner: the boolean says «the summary was made»,
    # which is not the same as «the chat got a post» (a refused send still ends
    # with `summary done ok=True`), and it cannot name why a run was refused.
    outcome: dict = {}
    ok = await runner.run_for_owner(
        core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, owner_id, chat_id, parsed,
        origin="campaign",
        # One number (`window_size`) is both the window read and the ceiling of
        # the post; the runner combines it with the owner's quota, and an admin
        # has none — without a ceiling the window alone decided the size of the
        # request (17.11: 2629 messages, 795k tokens, the provider's day).
        max_messages=limit,
        publish_cache=publish_cache,
        inline_cache=inline_cache,
        # `publish` in the plan is the campaign's own switch, not a hint: false
        # means "digest to the owner, no copy in the chat". Before, the value
        # was only honoured when the chat was first linked, so editing it in the
        # file changed nothing. True keeps the scheduled semantics (the chat's
        # switch plus the health pre-flight): passing True here would look like
        # a one-off run and skip the pre-flight.
        publish=(False if not target["publish"] else None),
        forum_topic_id=forum_topic_id,
        forum_topic_title=topic_title if forum_topic_id else None,
        # What the boolean cannot say: whether a copy into the chat really went
        # out, and — for a run denied before it started — why. See below.
        outcome=outcome)
    if ok:
        status = outcome.get("publish")
        if status is None or status == runner.PUBLISHED:
            # The next slot is measured from the moment this post went out, not
            # from a fixed clock: a campaign then spreads itself over the day
            # instead of bunching up at one minute.
            await db.mark_outreach_post(
                target["id"], True,
                next_run_at=due_stamp(target["interval_hours"]))
            return "posted"
        # The summary was made and delivered to the owner, but the chat got
        # nothing: a refusal by Telegram, a spent publication limit, the short-
        # post gate, a duplicate guard. Counting it as a post was the lie the
        # owner saw in the report (`posts_ok` 70 against 49 real deliveries),
        # and moving `last_post_at` would declare those messages covered in a
        # chat that never saw them — the next round would skip them.
        error_class = f"publish_{status}"
        if status in (runner.PUBLISH_FAILED, runner.PUBLISH_FORBIDDEN):
            await db.mark_outreach_post(
                target["id"], False, error_class=error_class,
                next_run_at=due_stamp(target["interval_hours"]))
            ev(f"outreach dispatch not published id={target['id']} "
               f"reason={status}")
            return "failed"
        await db.mark_outreach_skip(
            target["id"], next_run_at=due_stamp(target["interval_hours"]),
            error_class=error_class, note=f"не опубликовано: {status}")
        ev(f"outreach dispatch not published id={target['id']} "
           f"reason={status} (skipped, not a chat failure)")
        return "skipped"

    state_row = await db.get_publish_state(owner_id, chat_id)
    if state_row is not None and publish.blocks(state_row["state"]):
        await db.mark_outreach_join(
            target["id"], "blocked",
            error=f"publish_{state_row['state']}", count=False)
        ev(f"outreach dispatch blocked id={target['id']} "
           f"reason=publish_{state_row['state']}")
        return "blocked"

    membership = await db.get_membership(reader_key, chat_id)
    if membership is None or membership["join_state"] != "joined":
        # The run itself says why it stopped. A chat the reader cannot resolve
        # is not «we are not a member»: the account is inside (or was), and
        # Telegram refuses to build the peer — kicked, banned, deleted. That is
        # exactly what the verify retries and the daily look already cover, so
        # it is recorded under that reason; `not_member` sent the owner to the
        # generic «вступление не удалось» line while the real cause was the
        # network-wide ban.
        reason = ("entity_unresolved"
                  if outcome.get("denied") == "chat_unavailable"
                  else "not_member")
        await db.mark_outreach_join(target["id"], "blocked", error=reason,
                                    count=False)
        ev(f"outreach dispatch blocked id={target['id']} reason={reason}")
        return "blocked"

    # Something else went wrong (the model, a network hiccup, a topic closed
    # between the look and the send): keep the chat. A chosen topic is
    # forgotten, so the next attempt lists the forum again and picks the
    # liveliest OPEN one; the chat's own health is untouched by a topic-level
    # refusal (service/publish.py).
    if forum_topic_id:
        await db.mark_outreach_topic(target["id"], None, None, TOPIC_FAILED)
    # The delay depends on whose fault it was. A topic refusal waits a whole
    # interval: the next attempt must not walk into the same closed topic a
    # minute later. A failure that is not the chat's (the model, the provider,
    # the network) waits `RUN_RETRY_HOURS` instead — a whole interval parked a
    # healthy chat for a day over one bad answer, and the dispatcher is serial,
    # so an hourly retry cannot become a stampede.
    await db.mark_outreach_post(
        target["id"], False,
        error_class="topic_retry" if forum_topic_id else "run_failed",
        next_run_at=due_stamp(target["interval_hours"] if forum_topic_id
                              else RUN_RETRY_HOURS))
    return "failed"


async def dispatch_tick(core, outreach_state, ops_channel, alert_service, runner_state, cfg, db, bot, readers, limit: int = 1, *,
                        publish_cache, inline_cache) -> Dict[str, Any]:
    """Posts the oldest due target, if the account is free.

    A run already going means "not now", never "drop it": the target keeps its
    `next_run_at` in the past and is picked up by the next tick, so nothing is
    lost and nothing is posted twice.

    `skipped` counts a round postponed for lack of new material (a count window
    below `MIN_NEW_DIVISOR` of its size): it is neither a post nor a failure,
    and it moves the target to its next cadence slot.
    """
    owner_id = int(cfg.outreach_owner_id or 0)
    if not owner_id:
        return {"posted": 0, "failed": 0, "blocked": 0, "skipped": 0,
                "reason": "no owner configured"}
    if not readers:
        return {"posted": 0, "failed": 0, "blocked": 0, "skipped": 0,
                "reason": "no readers"}
    if owner_id in runner_state.active_summaries:
        return {"posted": 0, "failed": 0, "blocked": 0, "skipped": 0,
                "reason": "a run is already in progress"}

    posted = failed = blocked = skipped = 0
    require_consent = bool(int(getattr(cfg, "outreach_require_consent", 0) or 0))
    for target in await db.due_outreach_targets(now_stamp(), limit=limit,
                                                require_consent=require_consent):
        state = await dispatch_target(core, outreach_state, ops_channel, alert_service, runner_state, cfg, db, bot, readers, target,
                                      publish_cache=publish_cache,
                                      inline_cache=inline_cache)
        posted += state == "posted"
        failed += state == "failed"
        blocked += state == "blocked"
        skipped += state == "skipped"
        break
    return {"posted": posted, "failed": failed, "blocked": blocked,
            "skipped": skipped, "reason": None}


# ── the report ───────────────────────────────────────────────────────────────

REPORT_COLUMNS = ("campaign", "chat_id", "username", "title", "topics", "topic",
                  # Which account serves this chat (READERS.txt): the owner
                  # decides by this column whether a refused chat may be handed
                  # to another account, and «why one chat works while another
                  # does not» is unanswerable without it once there are several.
                  "account",
                  "state", "probe_verdict", "probe_note", "joined_at",
                  "left_at", "membership", "publish_state", "posts_ok",
                  "posts_failed",
                  "posts_skipped", "last_post_at", "last_error", "attempts",
                  # Consent and contacts: the owner works through this file, so
                  # «to whom do I write» and «did he answer» belong in it.
                  "admin_contact", "consent", "gate_bot", "fit_score",
                  # How many times a chat's anti-spam bot called our account
                  # spam (`restriction.PREFIX` / `antispam_stop`): the operator
                  # sees the number next to the reason, per chat and account.
                  "mutes",
                  "next_run_at", "updated_at")


def topic_cell(target) -> str:
    """The `topic` report cell: which thread a forum target serves.

    Empty for an ordinary chat (and for a target nobody has looked at yet),
    the topic's title and id for a forum, and a short reason when a forum has
    no topic to serve — the operator must see why a joined chat is not posting.
    """
    topic_id = target["topic_id"]
    state = target["topic_state"] or ""
    if topic_id:
        title = (target["topic_title"] or "").strip()
        return f"{title} #{int(topic_id)}".strip()
    if state == TOPIC_NONE:
        return "нет открытой темы"
    if state == TOPIC_FAILED:
        return "тема потеряна, выбор повторится"
    return ""


async def report_rows(db, reader_key: str, campaign: Optional[str] = None) -> list:
    """One row per target: what the campaign knows plus what the DB knows.

    The two halves are read from their own tables (`memberships`,
    `publish_state`) rather than copied into the target: the run path acts on
    those records, so a report built from a copy could calmly claim a chat
    works while the run path refuses it.
    """
    targets = await db.list_outreach_targets(campaign=campaign)
    targets.sort(key=lambda row: (row["campaign"], row["id"]))
    rows = []
    for target in targets:
        chat_id = target["chat_id"]
        # The account is the TARGET's (a handover changes it); the caller's key
        # is only the fallback for a target written before the pool.
        key = (target["reader"] or "").strip() or reader_key
        membership = (await db.get_membership(key, int(chat_id))
                      if chat_id is not None else None)
        state_row = (await db.get_publish_state(int(target["owner_id"]),
                                               int(chat_id))
                     if chat_id is not None else None)
        rows.append({
            "campaign": target["campaign"],
            "chat_id": chat_id if chat_id is not None else "",
            "username": target["username"] or "",
            "title": target["title"] or "",
            "topics": int(target["topics"] or 0),
            "topic": topic_cell(target),
            "account": key,
            "state": target["join_state"],
            "probe_verdict": target["probe_verdict"] or "",
            "probe_note": target["probe_note"] or "",
            "joined_at": target["joined_at"] or "",
            "admin_contact": target["admin_contact"] or "",
            "consent": target["consent"] or "",
            "gate_bot": target["gate_bot"] or "",
            "fit_score": target["fit_score"] if target["fit_score"] is not None else "",
            "mutes": int(target["mutes"] or 0),
            # When the account left a refused chat: the slot is free again, and
            # the operator sees that the leaving actually happened.
            "left_at": target["left_at"] or "",
            "membership": membership["join_state"] if membership else "",
            "publish_state": state_row["state"] if state_row else "",
            "posts_ok": target["posts_ok"],
            "posts_failed": target["posts_failed"],
            "posts_skipped": target["posts_skipped"],
            "last_post_at": target["last_post_at"] or "",
            "last_error": target["last_error_class"] or target["last_join_error"] or "",
            "attempts": target["join_attempts"],
            "next_run_at": target["next_run_at"] or "",
            "updated_at": target["updated_at"] or "",
        })
    return rows


async def report_summary(db, reader_key: str, campaign: Optional[str] = None) -> dict:
    """The counts a one-line digest is built from."""
    rows = await report_rows(db, reader_key, campaign=campaign)
    by_state: Dict[str, int] = {}
    posts_ok = posts_failed = posts_skipped = 0
    for row in rows:
        by_state[row["state"]] = by_state.get(row["state"], 0) + 1
        posts_ok += int(row["posts_ok"] or 0)
        posts_failed += int(row["posts_failed"] or 0)
        posts_skipped += int(row["posts_skipped"] or 0)
    return {"targets": len(rows), "by_state": by_state, "posts_ok": posts_ok,
            "posts_failed": posts_failed, "posts_skipped": posts_skipped}


# The loop rewrites the operator's files every minute on purpose (they must be
# fresh), but a log line per minute buried every other signal: 51% of a 30k-line
# log was these two lines repeated. The signature is the row content; an idle
# campaign logs nothing.


def _rows_signature(rows, columns) -> tuple:
    return tuple(tuple(str(row.get(name, "")) for name in columns)
                 for row in rows)


async def write_report(outreach_state, db, path: str, reader_key: str,
                       campaign: Optional[str] = None) -> int:
    """Rewrites the report CSV; returns how many rows it holds."""
    rows = await report_rows(db, reader_key, campaign=campaign)
    written = _write_csv(path, REPORT_COLUMNS, rows)
    signature = _rows_signature(rows, REPORT_COLUMNS)
    if outreach_state.last_report_sig.get(path) != signature:
        outreach_state.last_report_sig[path] = signature
        ev(f"outreach report: {written} row(s) -> {os.path.basename(path)}")
    return written


def seed_join_pace(outreach_state, cfg, reader_key: str, stamp: Optional[str]) -> None:
    """Restores the join pace after a restart from the DB.

    The pace lives in memory, so a restart used to grant one immediate join —
    and a restart moments after a join produced two joins a minute apart, which
    is exactly the burst the pace exists to prevent. The last join of the
    account is already recorded (`memberships.joined_at`), so the wait is
    rebuilt from it: whatever is left of a fresh pause.

    No stamp means the account has not joined anything yet — nothing to space
    from, so the first join may go ahead at once.
    """
    if reader_key in outreach_state.next_join or not stamp:
        return
    pause = join_pause(outreach_state, cfg)
    if pause <= 0:
        return
    elapsed = hours_since(stamp)
    remaining = pause - (float(elapsed or 0.0) * 3600.0)
    if remaining > 0:
        outreach_state.next_join[reader_key] = time.monotonic() + remaining
