"""Publication health: pre-flight and the read-back of the previous post.

Extracted from `service.runner` (step 5): the cheap gates before a publication
(account pause, the chat's own flag, the read-back of the last post, one
permission request) and the failure classifier's application to state. The
runner re-imports these names, so callers are unchanged.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from service import alerts, engine, publish
from service.log import ev
from service.publish_status import PUBLISH_BLOCKED, PUBLISH_PAUSED


def _in_future(stamp: Optional[str]) -> bool:
    """True when an ISO timestamp is still ahead (an account pause)."""
    if not stamp:
        return False
    try:
        until = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > datetime.now(timezone.utc)


async def _publish_blocked_reason(alert_service, cfg, db, reader, reader_key, owner_id,
                                  chat_id, chat_name,
                                  publish_cache) -> str:
    """'' when a publication may go ahead, else PUBLISH_PAUSED / PUBLISH_BLOCKED.

    Three cheap gates before the actual send: a paused ACCOUNT (Telegram
    restricted it), the CHAT's own state from an earlier failure, and the
    read-back of the previous post («перед следующей отправкой», the owner's
    rule: a post deleted by the chat's filter is a failure too). An old
    `blocked` state is ignored for one attempt (`publish.block_retry_due`): the
    summary is already made, so the try costs nothing, and rights do come back.
    """
    paused = await db.get_account_state(reader_key)
    if paused and _in_future(paused["until"]):
        return PUBLISH_PAUSED
    state_row = await db.get_publish_state(owner_id, chat_id)
    if state_row and publish.blocks(state_row["state"]):
        if not publish.block_retry_due(state_row["state"],
                                       state_row["updated_at"]):
            return PUBLISH_BLOCKED
        # The block is old enough for ONE attempt. Rights come back (a mute
        # expires), and the panel that could clear the flag does not list a
        # guest's chats at all — the try costs nothing extra, the summary is
        # already made (see `publish.BLOCK_RETRY_HOURS`). A failure below writes
        # a fresh stamp, so the retry happens at most once a day. The scheduled
        # pre-flight stays strict: there the attempt would cost a whole summary.
        ev(f"publish block retry owner={owner_id} chat_id={chat_id} "
           f"state={state_row['state']} since={state_row['updated_at']}")
    if not publish.verified_recently(owner_id, chat_id, publish_cache):
        verdict = await _check_previous_post(alert_service, cfg, db, reader, owner_id, chat_id,
                                            reader_key, chat_name,
                                            publish_cache=publish_cache)
        if verdict == "blocked":
            return PUBLISH_BLOCKED
    return ""


async def _check_previous_post(alert_service, cfg, db, reader, owner_id, chat_id, reader_key,
                               chat_name, publish_cache) -> str:
    """Reads the previous post back: '' (fine), 'removed' or 'blocked'.

    Telegram reports nothing when a chat's anti-spam filter deletes our message
    a second after it went out, so the only honest check is asking for the very
    ids that were sent. Runs before the next publication (a daily broadcast
    means a daily check, no extra timers) and before a scheduled run, so a chat
    that quietly removes everything stops costing tokens.

    A post whose deletion is ALREADY on record (`publications.removed_at`) is
    not read back again: that failure has been counted, and the chat has no
    live post of ours to look at. Otherwise the one old deletion is found
    afresh on every check, and the «🔓 Снять блокировку» button cannot help —
    the owner lifted the flag, the next run re-detected the same deletion. A
    chat where the owner posts the digest himself (inline, no message id of
    ours) stays silent forever that way (21.11.2026, @example_startup).
    """
    previous = await db.last_delivered_publication(owner_id, chat_id)
    if previous is None or previous["removed_at"]:
        publish.mark_verified(owner_id, chat_id, publish_cache)
        return ""
    status, note = await publish.previous_gone(
        reader, chat_id, str(previous["msg_ids"] or "").split(","))
    publish.mark_verified(owner_id, chat_id, publish_cache)
    if status == "error":
        if note in (publish.PEER_FLOOD, publish.AUTH):
            # Not a deletion: the account cannot even look. Treated exactly as
            # a failed send of that class.
            await _apply_publish_failure(
                alert_service, cfg, db, owner_id, chat_id, reader_key, chat_name,
                publish.decide(note, 0), error_class=note,
                reason=f"read-back {note}",
                diagnostics=_diagnostics([("chat", chat_name),
                                          ("chat_id", chat_id),
                                          ("reader", reader_key),
                                          ("class", note)]))
        return ""
    if status != "gone":
        return ""
    await db.mark_publication_removed(int(previous["id"]))
    state_row = await db.get_publish_state(owner_id, chat_id)
    streak = int(state_row["fail_streak"]) if state_row else 0
    failure = publish.removal(streak)
    await _apply_publish_failure(
        alert_service, cfg, db, owner_id, chat_id, reader_key, chat_name, failure,
        error_class="removed",
        reason=f"previous post {previous['id']} is gone",
        diagnostics=_diagnostics([
            ("chat", chat_name),
            ("chat_id", chat_id),
            ("reader", reader_key),
            ("publication", previous["id"]),
            ("deleted after", previous["ts"]),
            ("streak", failure.streak),
        ]))
    ev(f"source publish removed user_id={owner_id} chat_id={chat_id} "
       f"publication={previous['id']} streak={failure.streak}")
    return "blocked" if failure.state == publish.STATE_REMOVING else "removed"


def _private_link(chat_id, msg_ids) -> str:
    """`https://t.me/c/<id>/<message>` for a supergroup, '' otherwise.

    Telegram's own link format requires a message id (core.telegram.org, API
    docs, «Message links»), so the newest published message is the anchor; a
    basic group has no message links at all.
    """
    raw = str(chat_id)
    if not raw.startswith("-100"):
        return ""
    anchor = str(msg_ids or "").split(",")[0].strip()
    if not anchor.isdigit():
        return ""
    return f"https://t.me/c/{raw[4:]}/{anchor}"


async def _chat_link(db, owner_id, chat_id, reader_key,
                     username=None) -> str:
    """A clickable address of the chat for an alert header, or ''.

    Why: a failure notice is read in order to open the chat and look at it.
    A public chat is addressed by `@username`, and that link works for anybody,
    including an operator who is not a member. A private supergroup has only
    the internal `t.me/c/…/…` form, which opens for members only — still
    useful for the owner's own chats, served by his account — and it needs a
    published message to point at, so with none there is no link. Never raises:
    a missing link must not cost the alert.
    """
    name = (username or "").strip().lstrip("@")
    if name:
        return f"https://t.me/{name}"
    try:
        row = await db.get_membership(reader_key, int(chat_id))
    except Exception:
        row = None
    if row is not None:
        name = (row["username"] or "").strip().lstrip("@")
        if name:
            return f"https://t.me/{name}"
    try:
        previous = await db.last_delivered_publication(owner_id, chat_id)
    except Exception:
        previous = None
    return _private_link(chat_id, previous["msg_ids"] if previous else "")


async def _apply_publish_failure(alert_service, cfg, db, owner_id, chat_id, reader_key,
                                 chat_name, failure, *, error_class=None,
                                 reason="", diagnostics="") -> None:
    """Writes one failure's consequences: chat state, account pause, one alert.

    Exactly one alert per event: a specific kind when the class says what
    happened (the chat refuses us, the account is restricted, the post was
    deleted), the generic «не ушла» only for the rest. A routine Telegram pause
    (`FLOOD_WAIT`) alerts nobody — it is expected and self-explanatory.
    """
    state_row = await db.get_publish_state(owner_id, chat_id)
    current = state_row["state"] if state_row else publish.STATE_OK
    state = failure.state or current
    await db.save_publish_state(owner_id, chat_id, state, failure.streak,
                                last_class=error_class)
    if failure.state == publish.STATE_BLOCKED:
        ev(f"publish state blocked user_id={owner_id} chat_id={chat_id} "
           f"class={error_class or '-'}")
    if failure.state == publish.STATE_REMOVING:
        ev(f"publish state removing user_id={owner_id} chat_id={chat_id}")
    until = ""
    if failure.account_pause:
        hours = max(1, int(cfg.publish_account_pause_hours or 24))
        until = (datetime.now(timezone.utc) + timedelta(hours=hours)
                 ).replace(microsecond=0).isoformat()
        await db.set_account_state(reader_key, error_class or "restricted", until)
        ev(f"publish account paused reader={reader_key} until={until} "
           f"class={error_class or '-'}")
    subject = await _subject_label(db, owner_id)
    # The operator opens the chat straight from the notice (`alerts._compose`
    # prints it under the title), so every chat-bearing kind carries one.
    link = await _chat_link(db, owner_id, chat_id, reader_key)
    if failure.alert == "publish_forbidden":
        await alert_service.notify(
            "publish_forbidden", user_id=owner_id, user_label=subject,
            dedup_key=f"publish_forbidden:{owner_id}:{chat_id}",
            fields={"chat": chat_name,
                    "reader": engine.reader_label(cfg, reader_key),
                    "class": error_class or "-", "reason": reason[:300],
                    "link": link},
            diagnostics=diagnostics)
    elif failure.alert == "publish_account_restricted":
        await alert_service.notify(
            "publish_account_restricted", user_id=owner_id, user_label=subject,
            dedup_key=f"publish_account:{reader_key}",
            fields={"reader": reader_key, "class": error_class or "-",
                    "until": _fmt_utc(until)},
            diagnostics=diagnostics)
    elif failure.alert == "publish_removed":
        await alert_service.notify(
            "publish_removed", user_id=owner_id, user_label=subject,
            dedup_key=f"publish_removed:{owner_id}:{chat_id}",
            fields={"chat": chat_name, "streak": failure.streak,
                    "link": link},
            diagnostics=diagnostics)
    elif failure.notify:
        await alert_service.notify(
            "publish_failed", user_id=owner_id, user_label=subject,
            dedup_key=f"publish_failed:{owner_id}:{chat_id}",
            fields={"chat": chat_name, "reason": reason, "link": link},
            diagnostics=diagnostics)


async def _publish_preflight(alert_service, cfg, db, reader, reader_key, owner_id, chat_id,
                             chat_name, publish_cache) -> tuple:
    """`(allowed, reason)` before a SCHEDULED run that will publish.

    Cheapest checks first: a paused account, the chat's own flag, the read-back
    of the previous post, and only then ONE Telegram request for the posting
    rights (cached for hours, see `service/publish.py`). `unknown` never blocks
    a run: a stale verdict must not cost a legitimate publication.
    """
    paused = await db.get_account_state(reader_key)
    if paused and _in_future(paused["until"]):
        return False, f"account_paused:{paused['reason'] or '-'}"
    state_row = await db.get_publish_state(owner_id, chat_id)
    if state_row and publish.blocks(state_row["state"]):
        # No retry window here on purpose (`publish.block_retry_due` is used for
        # an owner-requested publication only): this gate exists to keep a
        # blocked chat from costing a whole summary, and the summary has not
        # been made yet at this point.
        return False, f"state_{state_row['state']}"
    if not publish.verified_recently(owner_id, chat_id, publish_cache):
        verdict = await _check_previous_post(alert_service, cfg, db, reader, owner_id, chat_id,
                                             reader_key, chat_name,
                                             publish_cache=publish_cache)
        if verdict == "blocked":
            return False, "removed"
    status, note = await publish.can_write(reader, chat_id, cache=publish_cache)
    if status in ("forbidden", "left"):
        error_class = (publish.CHAT_FORBIDDEN if status == "forbidden"
                       else publish.CHAT_BANNED)
        state_row = await db.get_publish_state(owner_id, chat_id)
        streak = int(state_row["fail_streak"]) if state_row else 0
        await _apply_publish_failure(
            alert_service, cfg, db, owner_id, chat_id, reader_key, chat_name,
            publish.decide(error_class, streak), error_class=error_class,
            reason=f"pre-flight {status}: {note}",
            diagnostics=_diagnostics([
                ("chat", chat_name), ("chat_id", chat_id),
                ("reader", reader_key), ("status", status), ("note", note)]))
        return False, f"preflight_{status}"
    return True, ""


def _fmt_utc(stamp: str) -> str:
    """An ISO pause deadline for an alert: «15.11 18:40 MSK», or '-'."""
    if not stamp:
        return "-"
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone(timedelta(hours=3))).strftime(
        "%d.%m %H:%M MSK")


async def _subject_label(db, user_id: int) -> str:
    """'@name (id N)' / 'Name (id N)' / 'id N' — how an alert names the user.

    Raw text: the alert channel is sent with `parse_mode=None`
    (`service/alerts.py`), so no escaping is wanted here. The name Telegram
    shows is the fallback for a guest with no @username (07.12.2026).
    """
    name = None
    display = None
    try:
        row = await db.get_user(user_id)
        if row is not None:
            name = row["username"]
            keys = row.keys() if hasattr(row, "keys") else ()
            display = row["display_name"] if "display_name" in keys else None
    except Exception:
        name = None
    if name:
        return f"@{name} (id {user_id})"
    display = (display or "").strip()
    return f"{display} (id {user_id})" if display else f"id {user_id}"


def _diagnostics(rows) -> str:
    """Multi-line diagnostics block for an alert ('key: value' per line)."""
    return "\n".join(f"{key}: {value}" for key, value in rows
                     if value not in (None, ""))
