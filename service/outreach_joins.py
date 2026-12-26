"""Outreach joins, leaves, presence and account pacing."""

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
from service.outreach_common import (ev, due_stamp, flood_seconds,
                                     hours_since, now_stamp, paused, _seconds,
                                     JOIN_MAX_KEY, JOIN_MIN_KEY)
from service.outreach_probe import (GATE, GATE_LOOK_HOURS, LEFT,
                                    PERMANENT_RESOLVE_CODES, TOPIC_NONE,
                                    VERIFY_FIRST_DELAY_SEC, target_reader)

# Cooldown of one target after a TRANSIENT join failure. Such a failure spends
# no attempt on purpose (Telegram throttling a burst of username lookups is not
# the chat's fault), but retrying it on the next tick kept it at the head of the
# queue for as long as it failed — @example_names held the campaign for seven
# hours on 17.11 before its real cause (a free username, misread as transient)
# was fixed. The cooldown costs nothing: the campaign has other chats to enter.
JOIN_RETRY_HOURS = 1.0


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
        pause_row = await joins_paused(db, key)
        if pause_row:
            problems.append((key, f"account restricted until {pause_row['until']}",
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
