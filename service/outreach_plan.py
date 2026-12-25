"""Outreach plan file sync, manual work list and CSV writers."""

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
from service.outreach_common import ev, now_stamp
from service.outreach_probe import ANTISPAM_STOP, GATE, LEFT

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


# The loop rewrites the operator's files every minute on purpose (they must be
# fresh), but a log line per minute buried every other signal: 51% of a 30k-line
# log was these two lines repeated. The signature is the row content; an idle
# campaign logs nothing.


def _rows_signature(rows, columns) -> tuple:
    return tuple(tuple(str(row.get(name, "")) for name in columns)
                 for row in rows)
