"""Low-priority queue for incremental RAG archive refreshes.

Successful summaries enqueue their chat (when its RAG archive is enabled).
One worker drains the queue, coalesces repeated enqueues for the same chat
while it is waiting, and pauses before each batch while summaries are in
flight. It never starts a full rebuild: that stays an explicit admin action.
"""

from __future__ import annotations

import asyncio
import math
import os
from collections import deque
from datetime import datetime, timedelta, timezone

from service.log import ev
from service import rag_sync
from service.rag_index import (RagIndexBusy, rag_state_needs_reindex,
                               run_index_job)


def cutoff_for(cfg):
    days = int(getattr(cfg, "rag_retention_days", 180) or 0)
    if days <= 0:
        return None
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%d %H:%M:%S")


def _db_file_size(db) -> int:
    path = getattr(db, "path", "") or ""
    if not path or path == ":memory:":
        return 0
    total = 0
    for name in (path, path + "-wal"):
        try:
            total += os.path.getsize(name)
        except OSError:
            pass
    return total


async def enforce_chat_limits(db, cfg, owner: int, chat: int) -> dict:
    """Apply retention and per-chat chunk cap after an index run.

    Shared by the queue worker and the admin UI rebuild path so both paths
    enforce the same limits.
    """
    result = {"chunks": 0, "messages": 0, "chat_cap_trimmed": 0}
    cutoff = cutoff_for(cfg)
    if cutoff is not None:
        pruned = await db.prune_rag_chat(owner, chat, cutoff)
        result["chunks"] += int(pruned.get("chunks") or 0)
        result["messages"] += int(pruned.get("messages") or 0)
        if pruned.get("chunks") or pruned.get("messages"):
            ev(f"rag retention: chat owner={owner} chat={chat} "
               f"messages={pruned['messages']} chunks={pruned['chunks']}")
    cap = int(getattr(cfg, "rag_max_chunks_per_chat", 1500) or 0)
    if cap > 0:
        dropped = await db.prune_rag_chat_max_chunks(owner, chat, cap)
        result["chat_cap_trimmed"] = int(dropped or 0)
        if dropped:
            ev(f"rag limit: chat owner={owner} chat={chat} "
               f"dropped_chunks={dropped} cap={cap}")
    return result


async def enforce_db_limit(db, cfg, owner_id: int, *,
                           db_size_fn=None) -> None:
    """Owner-scoped DB-size cap: prune only `owner_id`'s oldest chunks."""
    max_mb = int(getattr(cfg, "rag_db_max_mb", 500) or 0)
    size_fn = db_size_fn or (lambda: _db_file_size(db))
    if max_mb <= 0 or not size_fn():
        return
    owner = int(owner_id)
    max_bytes = max_mb * 1024 * 1024
    for _round in range(64):
        size = size_fn()
        if size <= max_bytes:
            return
        owner_total = await db.count_rag_chunks(owner)
        if owner_total <= 0:
            break
        excess = size - max_bytes
        drop = max(1, min(
            100, owner_total,
            int(math.ceil(owner_total * (excess / max(1, size))))))
        removed = await db.prune_rag_oldest_chunks(drop, owner_id=owner)
        if not removed["chunks"]:
            break
        # SQLite only returns pages to the OS after VACUUM; this is the
        # heavy low-frequency step and only runs when the cap is crossed.
        await db.vacuum_rag_db()
        ev(f"rag limit: owner={owner} db_size={size} max={max_bytes} "
           f"dropped_chunks={removed['chunks']} "
           f"dropped_messages={removed['messages']}")
    size = size_fn()
    if size > max_bytes:
        ev(f"rag limit: db still above cap owner={owner} size={size} "
           f"max={max_bytes} (owner has no chunks left or non-RAG data)")


class RagIndexQueue:
    def __init__(self, *, core, cfg, db, readers, runner_state, embedder):
        self.core = core
        self.cfg = cfg
        self.db = db
        self.readers = readers
        self.runner_state = runner_state
        self.embedder = embedder
        self._pending = deque()
        self._pending_set = set()
        self._current = None
        self._rerun = set()
        self._wake = asyncio.Event()
        self._task = None
        self._stopping = False

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._worker())
        return self._task

    async def stop(self):
        """Stop the worker honestly: pending/current/rerun work is in memory only.

        Logs the keys that are dropped (ids/counts only, never message text).
        Task 2 recovery resets only interrupted `rag_chat_state.status='indexing'`
        rows, not queued keys; dropped chats refresh on the next summary or
        admin rebuild.
        """
        self._stopping = True
        self._wake.set()
        pending = list(self._pending)
        current = [self._current] if self._current is not None else []
        rerun = sorted(self._rerun)
        ev(f"rag queue: stopping pending={len(pending)} "
           f"current={len(current)} rerun={len(rerun)} "
           f"pending_keys={pending} current_keys={current} "
           f"rerun_keys={rerun}")
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
            self._task = None

    def enqueue(self, owner_id: int, chat_id: int) -> bool:
        """Queue one chat; duplicates while waiting or running are coalesced.

        A key whose job is currently running is remembered in `_rerun` so one
        follow-up run happens after the active job finishes; repeated enqueues
        during that job still produce exactly one follow-up.
        """
        key = (int(owner_id), int(chat_id))
        if key == self._current:
            self._rerun.add(key)
            return False
        if key in self._pending_set:
            return False
        self._pending_set.add(key)
        self._pending.append(key)
        self._wake.set()
        return True

    def pending_count(self) -> int:
        return len(self._pending)

    async def _wait_for_idle(self) -> None:
        while (not self._stopping
               and (getattr(self.runner_state, "in_flight", None)
                    or getattr(self.runner_state, "active_summaries", None))):
            await asyncio.sleep(1.0)

    async def _should_run(self, owner: int, chat: int) -> bool:
        row_id = await self.db.chat_row_id(owner, chat)
        chat_row = (await self.db.get_chat_for_owner(row_id, owner)
                    if row_id is not None else None)
        if chat_row is None or chat_row["campaign"]:
            return False
        state = await self.db.get_rag_state(owner, chat)
        if state is None or state["active_generation"] is None:
            # First summary of a chat creates its archive automatically.
            return True
        profile = getattr(self.embedder, "profile", None)
        if profile is not None and rag_state_needs_reindex(state, profile):
            # Model/chunker changes need the admin's full rebuild, not an
            # automatic append to a stale generation.
            return False
        return True

    def _cutoff(self):
        return cutoff_for(self.cfg)

    def _db_file_size(self) -> int:
        return _db_file_size(self.db)

    async def _check_db_limit_at_startup(self) -> None:
        """Log an over-cap DB at startup without deleting anything.

        At worker startup there is no owner context; the DB-size cap must never
        become a cross-owner deletion license. Owner-scoped pruning runs after
        that owner's indexing work.
        """
        max_mb = int(getattr(self.cfg, "rag_db_max_mb", 500) or 0)
        if max_mb <= 0 or not self._db_file_size():
            return
        max_bytes = max_mb * 1024 * 1024
        size = self._db_file_size()
        if size > max_bytes:
            ev(f"rag limit: db above cap at startup size={size} "
               f"max={max_bytes}; no owner context, no deletion")

    async def _enforce_db_limit(self, owner_id: int) -> None:
        await enforce_db_limit(self.db, self.cfg, owner_id,
                               db_size_fn=self._db_file_size)

    async def _run_sync_pass(self) -> dict:
        return await rag_sync.run_sync_pass(
            self.core, self.cfg, self.db, self.readers,
            self.runner_state, self.embedder,
            pause=self._wait_for_idle)

    async def _worker(self) -> None:
        cutoff = self._cutoff()
        if cutoff is not None:
            try:
                pruned = await self.db.prune_all_rag_archives(cutoff)
                if pruned["chunks"] or pruned["messages"]:
                    ev(f"rag retention: chats={pruned['chats']} "
                       f"messages={pruned['messages']} chunks={pruned['chunks']}")
            except Exception as exc:              # noqa: BLE001
                ev(f"rag retention startup failed: {type(exc).__name__}")
        try:
            await self._check_db_limit_at_startup()
        except Exception as exc:                  # noqa: BLE001
            ev(f"rag db limit startup failed: {type(exc).__name__}")
        while not self._stopping:
            while self._pending and not self._stopping:
                key = self._pending.popleft()
                self._pending_set.discard(key)
                self._current = key
                owner, chat = key
                try:
                    await self._wait_for_idle()
                    if self._stopping:
                        break
                    if not await self._should_run(owner, chat):
                        continue
                    outcome = await run_index_job(
                        self.core, self.cfg, self.db, self.readers,
                        self.runner_state, owner, chat,
                        embedder=self.embedder, reindex=False,
                        pause=self._wait_for_idle)
                    if outcome.ok and (outcome.messages or outcome.chunks):
                        ev(f"rag queue: updated owner={owner} chat={chat} "
                           f"messages={outcome.messages} "
                           f"chunks={outcome.chunks}")
                        # A batch hit the collector's ceiling: keep draining
                        # this chat in the same queue turn (still low priority)
                        # so a busy week does not leave a permanent backlog.
                        if (outcome.messages
                                >= int(self.cfg.rag_max_index_messages)):
                            self.enqueue(owner, chat)
                    elif not outcome.ok:
                        ev(f"rag queue: failed owner={owner} chat={chat} "
                           f"error={outcome.error[:120]}")
                    await enforce_chat_limits(
                        self.db, self.cfg, owner, chat)
                    await self._enforce_db_limit(owner)
                except RagIndexBusy:
                    ev(f"rag queue: busy owner={owner} chat={chat}")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:          # noqa: BLE001
                    ev(f"rag queue: failed owner={owner} chat={chat} "
                       f"error={type(exc).__name__}")
                finally:
                    self._current = None
                    if not self._stopping and key in self._rerun:
                        self._rerun.discard(key)
                        self.enqueue(owner, chat)
            if self._stopping:
                break
            await self._wait_for_idle()
            if self._stopping:
                break
            try:
                stats = await self._run_sync_pass()
                if stats.get("checked") or stats.get("rebuilt") or stats.get("failed"):
                    ev(f"rag sync pass checked={stats.get('checked', 0)} "
                       f"rebuilt={stats.get('rebuilt', 0)} "
                       f"failed={stats.get('failed', 0)} "
                       f"busy={stats.get('busy', 0)}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:              # noqa: BLE001
                ev(f"rag sync pass failed: {type(exc).__name__}")
            timeout = (300.0
                       if int(getattr(self.cfg, "rag_sync_interval_hours", 24)
                              or 0) > 0 else None)
            try:
                if timeout is None:
                    await self._wake.wait()
                else:
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
