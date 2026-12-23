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
from service.rag_index import (RagIndexBusy, rag_state_needs_reindex,
                               run_index_job)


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
        self._wake = asyncio.Event()
        self._task = None
        self._stopping = False

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._worker())
        return self._task

    async def stop(self):
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
            self._task = None

    def enqueue(self, owner_id: int, chat_id: int) -> bool:
        """Queue one chat; a duplicate while waiting is coalesced."""
        key = (int(owner_id), int(chat_id))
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
        days = int(getattr(self.cfg, "rag_retention_days", 180) or 0)
        if days <= 0:
            return None
        return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
            "%Y-%m-%d %H:%M:%S")

    async def _enforce_chat_chunks(self, owner: int, chat: int) -> None:
        cap = int(getattr(self.cfg, "rag_max_chunks_per_chat", 1500) or 0)
        if cap <= 0:
            return
        dropped = await self.db.prune_rag_chat_max_chunks(owner, chat, cap)
        if dropped:
            ev(f"rag limit: chat owner={owner} chat={chat} "
               f"dropped_chunks={dropped} cap={cap}")

    def _db_file_size(self) -> int:
        path = getattr(self.db, "path", "") or ""
        if not path or path == ":memory:":
            return 0
        total = 0
        for name in (path, path + "-wal"):
            try:
                total += os.path.getsize(name)
            except OSError:
                pass
        return total

    async def _enforce_db_limit(self) -> None:
        max_mb = int(getattr(self.cfg, "rag_db_max_mb", 500) or 0)
        if max_mb <= 0 or not self._db_file_size():
            return
        max_bytes = max_mb * 1024 * 1024
        for _round in range(4):
            size = self._db_file_size()
            if size <= max_bytes:
                return
            total = await self.db.count_rag_chunks()
            if total <= 0:
                break
            excess = size - max_bytes
            drop = max(100, min(total, int(math.ceil(
                total * (excess / max(1, size)) * 1.2))))
            removed = await self.db.prune_rag_oldest_chunks(drop)
            if not removed["chunks"]:
                break
            # SQLite only returns pages to the OS after VACUUM; this is the
            # heavy low-frequency step and only runs when the cap is crossed.
            await self.db.vacuum_rag_db()
            ev(f"rag limit: db_size={size} max={max_bytes} "
               f"dropped_chunks={removed['chunks']} "
               f"dropped_messages={removed['messages']}")
        size = self._db_file_size()
        if size > max_bytes:
            ev(f"rag limit: db still above cap size={size} max={max_bytes} "
               f"(non-RAG data or no chunks left)")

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
            await self._enforce_db_limit()
        except Exception as exc:                  # noqa: BLE001
            ev(f"rag db limit startup failed: {type(exc).__name__}")
        while not self._stopping:
            await self._wake.wait()
            self._wake.clear()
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
                    if cutoff is not None:
                        pruned = await self.db.prune_rag_chat(
                            owner, chat, cutoff)
                        if pruned["chunks"] or pruned["messages"]:
                            ev(f"rag retention: chat owner={owner} "
                               f"chat={chat} messages={pruned['messages']} "
                               f"chunks={pruned['chunks']}")
                    await self._enforce_chat_chunks(owner, chat)
                    await self._enforce_db_limit()
                except RagIndexBusy:
                    ev(f"rag queue: busy owner={owner} chat={chat}")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:          # noqa: BLE001
                    ev(f"rag queue: failed owner={owner} chat={chat} "
                       f"error={type(exc).__name__}")
                finally:
                    self._current = None
