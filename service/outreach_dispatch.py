"""Outreach campaign tick, target dispatch and report rows."""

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
from service.outreach_common import (ev, facade_attr, check_hours, due_stamp,
                                     hours_since, load_runtime, now_stamp,
                                     paused, window_size)
from service.outreach_probe import (ENTITY_GIVE_UP_ATTEMPTS, TOPIC_CHAT,
                                    TOPIC_FAILED, TOPIC_NONE,
                                    TOPIC_NONE_GIVE_UP_HOURS, TOPIC_OK,
                                    VERIFY_RETRY_SEC, contacts_tick, pick_topic,
                                    probe_asker, replies_tick, score_tick,
                                    target_reader, verify_tick)
from service.outreach_joins import join_tick, leave_tick, presence_tick
from service.outreach_plan import _rows_signature, _write_csv

# How long a target waits after a run that failed for a reason that is NOT the
# chat's (the model, the provider, the network). A whole interval (18-22 h)
# parked a healthy chat for a day because of one bad answer; an hour passes a
# provider hiccup and costs nothing while the provider stays down (the
# dispatcher runs one summary at a time, so this cannot become a stampede).
# A topic-level refusal keeps the interval instead: the next attempt must not
# walk into the same closed topic a minute later.
RUN_RETRY_HOURS = 1.0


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
    joined = await facade_attr("join_tick", join_tick)(outreach_state, alert_service, cfg, db, readers, engine_state=engine_state)
    ask = facade_attr("probe_asker", probe_asker)(core, db, cfg)
    checked = await facade_attr("verify_tick", verify_tick)(outreach_state, cfg, db, readers, ask=ask,
                                publish_cache=publish_cache)
    left = await facade_attr("leave_tick", leave_tick)(outreach_state, cfg, db, readers)
    presence = await facade_attr("presence_tick", presence_tick)(cfg, db, readers, publish_cache=publish_cache)
    await facade_attr("contacts_tick", contacts_tick)(cfg, db, readers)
    await facade_attr("score_tick", score_tick)(cfg, db, readers, ask=ask)
    posted = await facade_attr("dispatch_tick", dispatch_tick)(core, outreach_state, ops_channel, alert_service, runner_state, cfg, db, bot, readers,
                                 publish_cache=publish_cache,
                                 inline_cache=inline_cache)
    replied = await facade_attr("replies_tick", replies_tick)(ops_channel, cfg, db, readers)
    return {"paused": False, "joined": joined["joined"],
            "checked": checked["checked"], "rejected": checked["rejected"],
            "left": left["left"], "gone": presence["gone"],
            "replies": replied["reported"],
            "posted": posted["posted"], "blocked": posted["blocked"],
            "skipped": posted["skipped"], "reason": posted["reason"]}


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
        sent_at = getattr(message, "date", None)
        if sent_at is None:
            continue
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=timezone.utc)
        if sent_at > moment:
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
        is_forum, topic = await facade_attr("pick_topic", pick_topic)(reader, chat_id)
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
        recent = await facade_attr("count_new", count_new)(reader, chat_id, limit,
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
