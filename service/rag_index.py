"""Indexing orchestration for the RAG archive.

Flow: resolve the chat/reader/membership through `service.engine`, read the
forum topic from `chats.topic_id`, collect through the archive collector, apply
an explicit normalization/filter stage, chunk with the model tokenizer, embed
locally in batches and commit messages + chunks + FTS rows + cursor atomically.
A full rebuild writes a new generation and swaps it only after every batch
succeeds; a failed rebuild discards the new generation and leaves the old one
active. An incremental run advances `last_message_id` only on committed batches.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from service import engine
from service.log import ev
from core.collect import TOPIC_READ_LIMIT
from core.embeddings import EmbeddingError, pack_vector, profile_from_core
from core.rag.chunking import (SourceMessage, chunk_messages,
                               message_content_hash)


class RagIndexBusy(RuntimeError):
    """Another indexing job holds this chat or the reader account."""


@dataclass
class IndexOutcome:
    ok: bool
    mode: str = "incremental"       # rebuild | incremental
    generation: int = 0
    messages: int = 0
    chunks: int = 0
    error: str = ""
    last_message_id: int = 0
    pages: int = 0
    truncated: bool = False
    truncation_reason: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "mode": self.mode,
            "generation": self.generation, "messages": self.messages,
            "chunks": self.chunks, "error": self.error,
            "last_message_id": self.last_message_id,
            "pages": self.pages, "truncated": self.truncated,
            "truncation_reason": self.truncation_reason,
        }


def normalize_archive_messages(raw_messages: list, excluded_users=None) -> list:
    """Filter/normalize archive rows before they reach `rag_messages`.

    Excluded users are dropped by sender name (case-insensitive), matching the
    summary filter semantics; a referenced parent is never loaded or stored
    here (only its id stays in `reply_to`). The summary `is_noise_message`
    filter is deliberately NOT applied: the archive is raw evidence and short
    factual messages can matter.
    """
    excluded = {str(name).strip().casefold()
                for name in (excluded_users or ())
                if str(name).strip()}
    result = []
    for raw in raw_messages or ():
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        sender_name = str(raw.get("sender_name") or "").strip()
        if sender_name and sender_name.casefold() in excluded:
            continue
        message_id = int(raw["message_id"])
        result.append({
            "message_id": message_id,
            "topic_id": raw.get("topic_id"),
            "sent_at": raw.get("sent_at") or raw.get("date") or "",
            "sender_id": raw.get("sender_id"),
            "sender_name": sender_name or "Unknown",
            "text": text,
            "reply_to": raw.get("reply_to"),
            "permalink": raw.get("permalink"),
            "content_hash": message_content_hash(text),
        })
    return result


def _probe_has_indexable(items, *, cutoff=None, excluded=None) -> bool:
    """Whether an older-page probe contains at least one indexable message."""
    if not items:
        return False
    kept = []
    for item in items:
        if cutoff is not None:
            sent = str(item.get("sent_at") or item.get("date") or "")
            if sent and sent < cutoff:
                continue
        kept.append(item)
    return bool(normalize_archive_messages(kept, excluded))


async def load_excluded_users(core, db, owner_id: int, chat_id: int) -> list:
    """Per-chat excluded names from `filters`, falling back to the global list."""
    values = await db.list_filters(owner_id, chat_id, "excluded")
    if values:
        return list(values)
    return list(getattr(core, "excluded_users", None) or ())


async def check_reader_access(db, owner_id: int, chat_id: int, client):
    """Resolve the chat and verify reader membership with indexer rules.

    Returns `(allowed, error)`; the same check gates indexing and freshness
    sync so a chat the reader cannot access is not treated as a hash mismatch.
    """
    owner, chat = int(owner_id), int(chat_id)
    row_id = await db.chat_row_id(owner, chat)
    chat_row = (await db.get_chat_for_owner(row_id, owner)
                if row_id is not None else None)
    if chat_row is None:
        return False, "chat is not in the owner's list"
    username = chat_row["username"] if chat_row["username"] else None
    try:
        await engine.resolve_by_id(chat, client)
        member = await engine.check_membership(client, chat, username)
    except Exception:
        member = False
    if not member:
        return False, "reader is not in the chat"
    return True, ""


def rag_state_needs_reindex(state, profile) -> bool:
    """Derived, never stored: model/fingerprint/chunker mismatch = stale index."""
    if state is None:
        return True
    if state["active_generation"] is None:
        return True
    return (str(state["embedding_model"] or "") != str(profile.model_id)
            or str(state["embedding_fingerprint"] or "") != profile.fingerprint
            or str(state["chunker_version"] or "") != str(profile.chunker_version))


def _source_messages(rows: list) -> list:
    return [SourceMessage(
        message_id=int(row["message_id"]),
        sent_at=str(row.get("sent_at") or ""),
        sender_id=row.get("sender_id"),
        sender_name=str(row.get("sender_name") or "Unknown"),
        text=str(row["text"]),
        content_hash=str(row["content_hash"]),
        reply_to=row.get("reply_to"),
        permalink=row.get("permalink"),
        topic_id=row.get("topic_id")) for row in rows]


def _chunks_for_rows(rows: list, *, cfg, profile, embedder) -> list:
    source = _source_messages(rows)
    chunks = chunk_messages(
        source,
        count_tokens=embedder.count_tokens,
        max_tokens=profile.max_tokens,
        target_tokens=cfg.rag_chunk_target_tokens,
        max_messages=cfg.rag_chunk_max_messages,
        overlap_messages=cfg.rag_chunk_overlap_messages,
        passage_prefix=profile.passage_prefix,
        chunker_version=profile.chunker_version)
    return chunks


async def _chunks_for_rows_async(rows: list, *, cfg, profile, embedder) -> list:
    """Chunk on the embedder's worker: tokenization/lazy load stay off the loop."""
    run_blocking = getattr(embedder, "run_blocking", None)
    if callable(run_blocking):
        return await run_blocking(
            _chunks_for_rows, rows, cfg=cfg, profile=profile, embedder=embedder)
    return _chunks_for_rows(rows, cfg=cfg, profile=profile, embedder=embedder)


async def _embed_chunks(chunks: list, *, cfg, profile, embedder) -> list:
    if not chunks:
        return []
    vectors = []
    tokens = 0
    batches = 0
    duration = 0.0
    batch_size = max(1, int(cfg.rag_batch_size))
    # Embed outside the DB transaction, in bounded batches, yielding to the
    # event loop between them so Telegram stays responsive.
    for offset in range(0, len(chunks), batch_size):
        batch = chunks[offset:offset + batch_size]
        result = await embedder.embed_passages([chunk.text for chunk in batch])
        if len(result.vectors) != len(batch):
            raise EmbeddingError(
                f"vector count {len(result.vectors)} != chunk count {len(batch)}")
        for vector in result.vectors:
            if len(vector) != int(profile.dimension):
                raise EmbeddingError("embedding dimension mismatch")
        vectors.extend(result.vectors)
        tokens += int(result.tokens)
        batches += int(result.batches)
        duration += float(result.duration_sec)
        await asyncio.sleep(0)
    ev(f"rag embed model={profile.model_id} chunks={len(chunks)} "
       f"batches={batches} tokens={tokens} duration_s={duration:.2f}")
    return vectors


async def _store_batch(db, owner_id, chat_id, generation, rows, chunks,
                       vectors, *, profile, topic_id=None,
                       cursor_message_id=None, commit_cursor: bool = True):
    stored_chunks = []
    for chunk, vector in zip(chunks, vectors):
        stored_chunks.append({
            "topic_id": (rows[0].get("topic_id") if rows
                         else topic_id),
            "chunker_version": profile.chunker_version,
            "embedding_model": profile.model_id,
            "embedding_fingerprint": profile.fingerprint,
            "embedding_dim": profile.dimension,
            "first_message_id": chunk.first_message_id,
            "last_message_id": chunk.last_message_id,
            "message_ids": chunk.message_ids,
            "sent_from": chunk.sent_from,
            "sent_to": chunk.sent_to,
            "text": chunk.text,
            "content_hash": chunk.content_hash,
            "embedding": pack_vector(vector),
        })
    return await db.store_rag_batch(
        owner_id, chat_id, generation, rows, stored_chunks,
        cursor_message_id=(cursor_message_id if commit_cursor else None))


async def run_index_job(core, cfg, db, readers, runner_state, owner_id: int,
                        chat_id: int, *, embedder, reindex: bool = False,
                        profile=None, client=None, collector=None,
                        period: dict = None, progress=None,
                        pause=None, now=None) -> IndexOutcome:
    """Build or extend one chat's RAG archive. Never logs message text."""
    owner, chat = int(owner_id), int(chat_id)
    key = (owner, chat)
    profile = profile or profile_from_core(core)
    if embedder is None:
        return IndexOutcome(False, error="embedding model is not available")
    embedder_profile = getattr(embedder, "profile", None)
    if embedder_profile is not None and embedder_profile != profile:
        return IndexOutcome(
            False, error="embedding model profile changed; restart the service")
    locks = getattr(runner_state, "index_reader_locks", None)
    in_flight = getattr(runner_state, "index_in_flight", None)
    if in_flight is not None and key in in_flight:
        raise RagIndexBusy("chat is already indexing")
    if in_flight is not None:
        in_flight.add(key)
    reader_key = ""
    reader_lock = None
    acquired_reader_lock = False
    try:
        row_id = await db.chat_row_id(owner, chat)
        chat_row = (await db.get_chat_for_owner(row_id, owner)
                    if row_id is not None else None)
        if chat_row is None:
            return IndexOutcome(False, error="chat is not in the owner's list")
        if chat_row["campaign"]:
            # Outreach/campaign chats are service targets, not the user's own
            # archive: no messages, chunks or vectors are kept for them.
            return IndexOutcome(False, error="campaign chats are not archived")
        username = chat_row["username"] if chat_row["username"] else None
        topic_id, _ = await db.get_chat_topic(owner, chat)
        reader_key = await engine.reader_for_chat(cfg, db, owner, chat)
        if locks is not None:
            reader_lock = locks.setdefault(reader_key, asyncio.Lock())
            if reader_lock.locked():
                raise RagIndexBusy("reader is already indexing")
            await reader_lock.acquire()
            acquired_reader_lock = True
        if client is None:
            client = (readers or {}).get(reader_key)
        if client is None:
            return _fail_status(db, owner, chat, "reader account is unavailable")
        allowed, access_error = await check_reader_access(
            db, owner, chat, client)
        if not allowed:
            return _fail_status(db, owner, chat, access_error)

        state = await db.get_rag_state(owner, chat)
        stale = rag_state_needs_reindex(state, profile)
        full = bool(reindex or stale or state is None
                    or (state is not None
                        and not state["enabled"]))
        mode = "rebuild" if full else "incremental"
        await db.enable_rag_chat(owner, chat, topic_id)
        await db.set_rag_status(owner, chat, "indexing",
                                error=None)
        state = await db.get_rag_state(owner, chat)

        if full:
            generation = await db.next_rag_generation(owner, chat)
            last_committed = 0
            total_messages = 0
            total_chunks = 0
            pages = 0
            truncated = False
            truncation_reason = ""
            dropped_by_cap = False
            try:
                excluded = await load_excluded_users(core, db, owner, chat)
                collect_fn = collector or _default_collector()
                period_args = dict(period or {})
                page_limit = max(1, int(cfg.rag_max_index_messages))
                rebuild_cap = max(0, int(
                    getattr(cfg, "rag_rebuild_max_messages", 0) or 0))
                retention_days = max(0, int(
                    getattr(cfg, "rag_retention_days", 0) or 0))
                cutoff = None
                if retention_days > 0:
                    base_now = now or datetime.now(timezone.utc)
                    if base_now.tzinfo is None:
                        base_now = base_now.replace(tzinfo=timezone.utc)
                    cutoff = (base_now - timedelta(days=retention_days)).strftime(
                        "%Y-%m-%d %H:%M:%S")
                max_raw_id = 0
                max_id = None
                while True:
                    if pause is not None:
                        await pause()
                    page_args = dict(period_args)
                    if retention_days > 0:
                        page_args.setdefault("days", retention_days)
                    if topic_id is not None:
                        # A forum topic is one bounded newest-500 read,
                        # independent of the page limit configured for chats.
                        raw = await collect_fn(
                            core, chat, client=client,
                            forum_topic_id=topic_id,
                            limit=TOPIC_READ_LIMIT, **page_args)
                    else:
                        raw = await collect_fn(
                            core, chat, client=client,
                            forum_topic_id=topic_id, limit=page_limit,
                            max_id=max_id, **page_args)
                    pages += 1
                    raw_ids = [int(item["message_id"]) for item in raw
                               if item.get("message_id") is not None]
                    if raw_ids:
                        max_raw_id = max(max_raw_id, max(raw_ids))
                    hit_cutoff = False
                    if cutoff is not None and raw:
                        kept_raw = []
                        for item in raw:
                            sent = str(item.get("sent_at")
                                       or item.get("date") or "")
                            if sent and sent < cutoff:
                                hit_cutoff = True
                                continue
                            kept_raw.append(item)
                        raw = kept_raw
                    normalized = normalize_archive_messages(raw, excluded)
                    if rebuild_cap > 0:
                        remaining = max(0, rebuild_cap - total_messages)
                        if len(normalized) > remaining:
                            # Pages are oldest-to-newest: keep the newest
                            # messages of the boundary page, never the oldest.
                            normalized = (normalized[-remaining:]
                                          if remaining > 0 else [])
                            dropped_by_cap = True
                    if normalized:
                        await db.append_rag_rebuild_messages(
                            owner, chat, generation, normalized)
                        total_messages += len(normalized)
                        last_committed = max(
                            last_committed,
                            max(int(row["message_id"]) for row in normalized))
                    _notify_progress(progress, pages, None, total_messages, 0,
                                     phase="collect", pages=pages)
                    if rebuild_cap > 0 and total_messages >= rebuild_cap:
                        has_older = False
                        # Exact-cap history must not be labelled truncated:
                        # only a dropped row or an older indexable page counts.
                        topic_at_cap = (topic_id is not None
                                        and len(raw) >= TOPIC_READ_LIMIT)
                        chat_at_cap = (topic_id is None
                                       and len(raw) >= page_limit)
                        if (not dropped_by_cap and not hit_cutoff and raw_ids
                                and (topic_at_cap or chat_at_cap)):
                            probe_args = dict(period_args)
                            if retention_days > 0:
                                probe_args.setdefault("days", retention_days)
                            older = await collect_fn(
                                core, chat, client=client,
                                forum_topic_id=topic_id, limit=1,
                                max_id=min(raw_ids),
                                excluded_users=excluded, **probe_args)
                            has_older = _probe_has_indexable(
                                older, cutoff=cutoff, excluded=excluded)
                        if dropped_by_cap or has_older:
                            truncated = True
                            truncation_reason = (
                                f"TOPIC_READ_LIMIT={TOPIC_READ_LIMIT}"
                                if (not dropped_by_cap
                                    and topic_id is not None)
                                else
                                f"BOT_RAG_REBUILD_MAX_MESSAGES={rebuild_cap}")
                        break
                    if topic_id is not None:
                        # A topic read is one bounded newest-N page; probe one
                        # older message to distinguish a real cap cut from an
                        # exact-length topic.
                        if (not hit_cutoff and raw_ids
                                and len(raw) >= TOPIC_READ_LIMIT):
                            probe_args = dict(period_args)
                            if retention_days > 0:
                                probe_args.setdefault("days", retention_days)
                            older = await collect_fn(
                                core, chat, client=client,
                                forum_topic_id=topic_id, limit=1,
                                max_id=min(raw_ids),
                                excluded_users=excluded, **probe_args)
                            if _probe_has_indexable(
                                    older, cutoff=cutoff, excluded=excluded):
                                truncated = True
                                truncation_reason = (
                                    f"TOPIC_READ_LIMIT={TOPIC_READ_LIMIT}")
                        break
                    if hit_cutoff:
                        break
                    if not raw or len(raw) < page_limit:
                        break
                    if not raw_ids:
                        break
                    next_max = min(raw_ids)
                    if max_id is not None and next_max >= int(max_id):
                        break
                    max_id = next_max
                batch_size = max(1, int(cfg.rag_index_batch_size))
                total_batches = (math.ceil(total_messages / batch_size)
                                 if total_messages else 0)
                after = 0
                batch_index = 0
                while True:
                    rows = await db.rag_rebuild_messages_page(
                        owner, chat, generation, after_message_id=after,
                        limit=batch_size)
                    if not rows:
                        break
                    if pause is not None:
                        await pause()
                    after = int(rows[-1]["message_id"])
                    chunks = await _chunks_for_rows_async(
                        rows, cfg=cfg, profile=profile, embedder=embedder)
                    vectors = await _embed_chunks(
                        chunks, cfg=cfg, profile=profile, embedder=embedder)
                    await _store_batch(
                        db, owner, chat, generation, [], chunks, vectors,
                        profile=profile, topic_id=topic_id,
                        cursor_message_id=None, commit_cursor=False)
                    total_chunks += len(chunks)
                    batch_index += 1
                    _notify_progress(progress, batch_index, total_batches,
                                     total_messages, total_chunks,
                                     phase="index", pages=pages)
                if not total_messages and max_raw_id:
                    last_committed = max_raw_id
                await db.swap_rag_generation(
                    owner, chat, generation,
                    embedding_model=profile.model_id,
                    embedding_fingerprint=profile.fingerprint,
                    chunker_version=profile.chunker_version,
                    last_message_id=max_raw_id or last_committed,
                    indexed_at=None,
                    messages=None, from_staging=True)
                ev(f"rag index done mode=rebuild owner={owner} chat={chat} "
                   f"gen={generation} messages={total_messages} "
                   f"chunks={total_chunks} pages={pages} "
                   f"truncated={int(truncated)}")
                return IndexOutcome(
                    True, mode, generation, total_messages, total_chunks, "",
                    max_raw_id or last_committed, pages=pages,
                    truncated=truncated, truncation_reason=truncation_reason)
            except Exception as exc:
                await db.discard_rag_generation(owner, chat, generation)
                return await _fail_status(
                    db, owner, chat, _short_error(exc),
                    generation=generation, mode=mode)
        # ── incremental: append to the active generation ───────────────────
        generation = int(state["active_generation"])
        cursor = int(state["last_message_id"] or 0)
        try:
            excluded = await load_excluded_users(core, db, owner, chat)
            collect_fn = collector or _default_collector()
            period_args = dict(period or {})
            new_raw = await collect_fn(
                core, chat, client=client, forum_topic_id=topic_id,
                min_id=cursor, limit=cfg.rag_max_index_messages,
                oldest_first=True, **period_args)
        except Exception as exc:
            return await _fail_status(
                db, owner, chat, _short_error(exc), generation=generation,
                mode=mode)
        if not new_raw:
            await db.set_rag_status(owner, chat, "idle", error=None)
            return IndexOutcome(True, mode, generation, 0, 0, "", cursor)
        normalized = normalize_archive_messages(new_raw, excluded)
        max_raw_id = max((int(item["message_id"]) for item in new_raw),
                         default=cursor)
        if not normalized:
            await db.store_rag_batch(
                owner, chat, generation, [], [],
                cursor_message_id=max_raw_id, status="idle", error=None)
            return IndexOutcome(True, mode, generation, 0, 0, "",
                                max_raw_id)
        total_messages = 0
        total_chunks = 0
        batches = _split_batches(normalized, cfg.rag_index_batch_size)
        try:
            for index, batch in enumerate(batches):
                if pause is not None:
                    await pause()
                chunks = await _chunks_for_rows_async(
                    batch, cfg=cfg, profile=profile, embedder=embedder)
                vectors = await _embed_chunks(
                    chunks, cfg=cfg, profile=profile, embedder=embedder)
                cursor_batch = max(int(row["message_id"]) for row in batch)
                await _store_batch(
                    db, owner, chat, generation, batch, chunks, vectors,
                    profile=profile, topic_id=topic_id,
                    cursor_message_id=cursor_batch, commit_cursor=True)
                total_messages += len(batch)
                total_chunks += len(chunks)
                cursor = max(cursor, cursor_batch)
                _notify_progress(progress, index + 1, len(batches),
                                 total_messages, total_chunks,
                                 phase="index", pages=0)
            if max_raw_id > cursor:
                await db.store_rag_batch(
                    owner, chat, generation, [], [],
                    cursor_message_id=max_raw_id, status="idle", error=None)
                cursor = max_raw_id
            else:
                await db.set_rag_status(owner, chat, "idle", error=None)
            ev(f"rag index done mode=incremental owner={owner} chat={chat} "
               f"gen={generation} messages={total_messages} "
               f"chunks={total_chunks}")
            return IndexOutcome(True, mode, generation, total_messages,
                                total_chunks, "", cursor)
        except Exception as exc:
            return await _fail_status(
                db, owner, chat, _short_error(exc), generation=generation,
                mode=mode)
    except RagIndexBusy:
        raise
    finally:
        if in_flight is not None:
            in_flight.discard(key)
        if (reader_lock is not None and acquired_reader_lock
                and reader_lock.locked()):
            reader_lock.release()


def _default_collector():
    from core.collect import collect_archive_messages

    async def _collect(core, chat_id, *, client=None, forum_topic_id=None,
                       min_id=None, limit=None, oldest_first=False, **period):
        return await collect_archive_messages(
            core, chat_id, min_id=min_id, limit=limit, client=client,
            forum_topic_id=forum_topic_id, topic_id=forum_topic_id,
            oldest_first=oldest_first, **period)
    return _collect


def _split_batches(rows: list, size: int) -> list:
    size = max(1, int(size or 1))
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def _short_error(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {text}"[:240]


async def _fail_status(db, owner, chat, error, *, generation=0, mode="index"):
    try:
        await db.set_rag_status(owner, chat, "failed", error=error)
    except Exception:
        pass
    ev(f"rag index failed owner={owner} chat={chat} error={error[:120]}")
    return IndexOutcome(False, mode, generation, 0, 0, error)


class ProgressThrottle:
    """Rate-limit UI progress callbacks for a long indexing job."""

    def __init__(self, callback=None, min_interval: float = 5.0):
        self.callback = callback
        self.min_interval = float(min_interval)
        self._last = 0.0

    async def maybe(self, payload: dict) -> None:
        if self.callback is None:
            return
        now = time.monotonic()
        if now - self._last < self.min_interval:
            return
        self._last = now
        await self.callback(payload)


def _notify_progress(progress, done, total, messages, chunks, *,
                     phase: str = "index", pages: int = 0):
    if progress is None:
        return
    payload = {"phase": phase, "pages": int(pages),
               "done": done, "total": total,
               "messages": messages, "chunks": chunks}
    try:
        result = progress.maybe(payload) if hasattr(progress, "maybe") else progress(payload)
        if asyncio.iscoroutine(result):
            asyncio.create_task(result)
    except Exception:
        pass
