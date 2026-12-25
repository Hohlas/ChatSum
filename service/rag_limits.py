"""Shared post-index limits for RAG archives.

Used by the queue worker, the admin UI rebuild path and freshness-sync
rebuilds, so every indexing path enforces the same retention, per-chat chunk
cap and owner-scoped DB-size cap without an import cycle between
`rag_queue` and `rag_sync`.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone

from service.log import ev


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

    Shared by the queue worker, the admin UI rebuild path and sync rebuilds
    so all paths enforce the same limits.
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
    """Owner-scoped DB-size cap: prune only `owner_id`'s oldest active chunks."""
    max_mb = int(getattr(cfg, "rag_db_max_mb", 500) or 0)
    size_fn = db_size_fn or (lambda: _db_file_size(db))
    if max_mb <= 0 or not size_fn():
        return
    owner = int(owner_id)
    max_bytes = max_mb * 1024 * 1024
    batch_cap = 100
    reason = ""
    while True:
        size = size_fn()
        if size <= max_bytes:
            return
        owner_total = await db.count_active_rag_chunks(owner)
        if owner_total <= 0:
            reason = "owner has no active chunks left"
            break
        excess = size - max_bytes
        drop = max(1, min(
            batch_cap, owner_total,
            int(math.ceil(owner_total * (excess / max(1, size))))))
        removed = await db.prune_rag_oldest_chunks(drop, owner_id=owner)
        removed_chunks = int(removed.get("chunks") or 0)
        if removed_chunks <= 0:
            reason = "prune made no progress"
            break
        # SQLite only returns pages to the OS after VACUUM; this is the
        # heavy low-frequency step and only runs when the cap is crossed.
        await db.vacuum_rag_db()
        ev(f"rag limit: owner={owner} db_size={size} max={max_bytes} "
           f"dropped_chunks={removed_chunks} "
           f"dropped_messages={removed['messages']}")
    size = size_fn()
    if size > max_bytes:
        ev(f"rag limit: db still above cap owner={owner} size={size} "
           f"max={max_bytes} reason={reason or 'non-RAG data'}")
