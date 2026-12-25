"""Periodic freshness reconciliation for RAG archives (edits/deletes).

Pull-based: compare stored message content hashes with the same ids fetched
from Telegram via `get_messages(ids=...)`. Missing or changed messages trigger
one full paged rebuild (Task 3); unchanged chats only update sync state. Never
logs or persists message text.
"""

from __future__ import annotations

from datetime import datetime, timezone

from core.collect import archive_message_text
from core.embeddings import profile_from_core
from core.rag.chunking import message_content_hash
from service import engine
from service.log import ev
from service.rag_limits import enforce_chat_limits, enforce_db_limit
from service.rag_index import (RagIndexBusy, check_reader_access,
                               rag_state_needs_reindex, run_index_job)

BACKOFF_BASE_SEC = 15 * 60


def _coerce_now(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return (now.replace(tzinfo=timezone.utc)
                if now.tzinfo is None else now.astimezone(timezone.utc))
    text = str(now).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(timezone.utc)
    return (parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None else parsed.astimezone(timezone.utc))


def _now_iso(now=None) -> str:
    return _coerce_now(now).replace(microsecond=0).isoformat()


def _parse_time(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def retry_delay_seconds(interval_hours: int, failures: int) -> float:
    interval = max(0, int(interval_hours)) * 3600.0
    if interval <= 0:
        return 0.0
    failures = max(1, int(failures or 1))
    exponent = min(failures - 1, 20)
    delay = BACKOFF_BASE_SEC * (2 ** exponent)
    return min(interval, float(delay))


def is_due(state, now, interval_hours: int) -> bool:
    """Whether a sync state is due, including failure backoff."""
    interval_hours = int(interval_hours or 0)
    if interval_hours <= 0:
        return False
    last_raw = None
    try:
        last_raw = state["last_sync_at"]
    except Exception:
        last_raw = getattr(state, "last_sync_at", None)
    if not last_raw:
        try:
            last_raw = state["last_indexed_at"]
        except Exception:
            last_raw = getattr(state, "last_indexed_at", None)
    last = _parse_time(last_raw)
    if last is None:
        return True
    elapsed = (_coerce_now(now) - last).total_seconds()
    failures = 0
    try:
        failures = int(state["sync_failures"] or 0)
    except Exception:
        failures = int(getattr(state, "sync_failures", 0) or 0)
    wait = (retry_delay_seconds(interval_hours, failures)
            if failures > 0 else interval_hours * 3600.0)
    return elapsed >= wait


def hashes_are_fresh(stored_hashes: dict, fetched, *,
                     text_fn=archive_message_text,
                     hash_fn=message_content_hash) -> bool:
    """True when every stored message still exists with the same text hash."""
    if not stored_hashes:
        return True
    if fetched is None:
        fetched_list = []
    elif isinstance(fetched, (list, tuple)):
        fetched_list = list(fetched)
    else:
        fetched_list = [fetched]
    by_id = {}
    for message in fetched_list:
        if message is None:
            continue
        mid = getattr(message, "id", None)
        if mid is None:
            continue
        by_id[int(mid)] = message
    for mid, stored_hash in stored_hashes.items():
        message = by_id.get(int(mid))
        if message is None:
            return False
        if hash_fn(text_fn(message)) != str(stored_hash):
            return False
    return True


async def _fetch_batch(client, chat_id, ids):
    result = await client.get_messages(chat_id, ids=list(ids))
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    return [result]


async def _chat_hashes_fresh(db, cfg, client, owner: int, chat: int, *,
                             topic_id=None, pause=None) -> bool:
    stored = await db.rag_message_hashes(owner, chat, topic_id=topic_id)
    if not stored:
        return True
    batch_size = max(1, int(getattr(cfg, "rag_sync_batch_messages", 100) or 100))
    ids = sorted(stored)
    for offset in range(0, len(ids), batch_size):
        if pause is not None:
            await pause()
        batch = ids[offset:offset + batch_size]
        fetched = await _fetch_batch(client, chat, batch)
        batch_hashes = {mid: stored[mid] for mid in batch}
        if not hashes_are_fresh(batch_hashes, fetched):
            return False
    return True


async def run_sync_pass(core, cfg, db, readers, runner_state, embedder, *,
                        profile=None, now=None, client=None, client_for=None,
                        collector=None, pause=None) -> dict:
    """Check due archives and rebuild those with edits/deletes."""
    summary = {"checked": 0, "rebuilt": 0, "failed": 0, "busy": 0,
               "skipped": 0}
    interval = int(getattr(cfg, "rag_sync_interval_hours", 24) or 0)
    if interval <= 0:
        return summary
    profile = profile or profile_from_core(core)
    now_dt = _coerce_now(now)
    stamp = _now_iso(now_dt)
    limit = max(1, int(getattr(cfg, "rag_sync_chats_per_pass", 1) or 1))
    try:
        states = await db.list_rag_sync_states()
    except Exception as exc:                      # noqa: BLE001
        ev(f"rag sync: state lookup failed: {type(exc).__name__}")
        return summary
    for state in states:
        if summary["checked"] >= limit:
            break
        if pause is not None:
            await pause()
        owner, chat = int(state["owner_id"]), int(state["chat_id"])
        if rag_state_needs_reindex(state, profile):
            summary["skipped"] += 1
            continue
        if not is_due(state, now_dt, interval):
            continue
        try:
            chat_client = client
            if chat_client is None and client_for is not None:
                chat_client = client_for(owner, chat)
            if chat_client is None:
                reader_key = await engine.reader_for_chat(
                    cfg, db, owner, chat)
                chat_client = (readers or {}).get(reader_key)
            if chat_client is None:
                raise RuntimeError("reader_unavailable")
            allowed, access_error = await check_reader_access(
                db, owner, chat, chat_client)
            if not allowed:
                await db.rag_sync_failure(owner, chat, access_error, stamp)
                summary["failed"] += 1
                summary["checked"] += 1
                ev(f"rag sync: access failed owner={owner} chat={chat} "
                   f"error={access_error}")
                continue
            topic_id, _ = await db.get_chat_topic(owner, chat)
            fresh = await _chat_hashes_fresh(
                db, cfg, chat_client, owner, chat,
                topic_id=topic_id, pause=pause)
            if fresh:
                await db.rag_sync_success(owner, chat, stamp)
                summary["checked"] += 1
                continue
            outcome = await run_index_job(
                core, cfg, db, readers, runner_state, owner, chat,
                embedder=embedder, reindex=True, profile=profile,
                client=chat_client, collector=collector, pause=pause)
            if outcome.ok:
                await db.rag_sync_success(owner, chat, stamp)
                await enforce_chat_limits(db, cfg, owner, chat)
                await enforce_db_limit(db, cfg, owner)
                summary["rebuilt"] += 1
                summary["checked"] += 1
                ev(f"rag sync: rebuilt owner={owner} chat={chat} "
                   f"messages={outcome.messages} chunks={outcome.chunks}")
            else:
                await db.rag_sync_failure(
                    owner, chat, outcome.error or "index_failed", stamp)
                summary["failed"] += 1
                summary["checked"] += 1
                ev(f"rag sync: rebuild failed owner={owner} chat={chat} "
                   f"error={str(outcome.error or '')[:120]}")
        except RagIndexBusy:
            summary["busy"] += 1
            ev(f"rag sync: busy owner={owner} chat={chat}; retry next pass")
        except Exception as exc:                  # noqa: BLE001
            try:
                await db.rag_sync_failure(
                    owner, chat, type(exc).__name__, stamp)
            except Exception:
                pass
            summary["failed"] += 1
            summary["checked"] += 1
            ev(f"rag sync: failed owner={owner} chat={chat} "
               f"error={type(exc).__name__}")
    return summary
