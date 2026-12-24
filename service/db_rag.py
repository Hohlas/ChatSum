"""RAG archive queries (mixin for `service.db.Database`).

All reads and writes carry the Telegram owner id from the authenticated update:
there is no cross-owner lookup and no client-supplied owner id. Retrieval
candidate SQL filters by owner, the active generation and optionally chats and
a date range; ranking/fusion live in `core.rag.retrieval`.
"""

from __future__ import annotations

import json
from typing import Optional

from service.db_common import _utcnow_iso


class RagQueries:
    # ── FTS helper ─────────────────────────────────────────────────────────
    async def rag_fts_available(self) -> bool:
        if not bool(getattr(self, "rag_fts_enabled", False)):
            return False
        cur = await self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='rag_chunks_fts' LIMIT 1")
        return await cur.fetchone() is not None

    async def _rag_delete_fts(self, where_sql: str, params: tuple) -> None:
        if not await self.rag_fts_available():
            return
        # `where_sql` is an internal SQL fragment on rag_chunks (no user input).
        await self._db.execute(
            "DELETE FROM rag_chunks_fts WHERE rowid IN "
            f"(SELECT id FROM rag_chunks WHERE {where_sql})", params)

    # ── state ──────────────────────────────────────────────────────────────
    async def get_rag_state(self, owner_id: int, chat_id: int):
        cur = await self._db.execute(
            "SELECT * FROM rag_chat_state WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        return await cur.fetchone()

    async def list_rag_states(self, owner_id: int) -> list:
        cur = await self._db.execute(
            "SELECT * FROM rag_chat_state WHERE owner_id = ? ORDER BY chat_id",
            (int(owner_id),))
        return await cur.fetchall()

    async def list_enabled_rag_states(self) -> list:
        """All opted-in archives with an active generation (auto refresh)."""
        cur = await self._db.execute(
            "SELECT * FROM rag_chat_state "
            "WHERE enabled = 1 AND active_generation IS NOT NULL "
            "AND status != 'indexing' ORDER BY owner_id, chat_id")
        return await cur.fetchall()

    async def enable_rag_chat(self, owner_id: int, chat_id: int,
                              topic_id: Optional[int] = None) -> None:
        """Explicit opt-in: creates/updates the state row (does not build)."""
        await self._db.execute(
            "INSERT INTO rag_chat_state "
            "(owner_id, chat_id, topic_id, enabled, status) "
            "VALUES (?, ?, ?, 1, 'idle') "
            "ON CONFLICT(owner_id, chat_id) DO UPDATE SET "
            "  topic_id = excluded.topic_id, enabled = 1, "
            "  last_error = NULL, "
            "  status = CASE WHEN rag_chat_state.status = 'indexing' "
            "                THEN 'indexing' ELSE 'idle' END",
            (int(owner_id), int(chat_id),
             None if topic_id is None else int(topic_id)))
        await self._db.commit()

    async def set_rag_status(self, owner_id: int, chat_id: int,
                             status: str, error: Optional[str] = None) -> None:
        await self._db.execute(
            "INSERT INTO rag_chat_state "
            "(owner_id, chat_id, enabled, status, last_error) "
            "VALUES (?, ?, 1, ?, ?) "
            "ON CONFLICT(owner_id, chat_id) DO UPDATE SET "
            "  status = excluded.status, last_error = excluded.last_error",
            (int(owner_id), int(chat_id), status, error))
        await self._db.commit()

    async def delete_rag_archive(self, owner_id: int, chat_id: int) -> dict:
        """Delete state, messages, chunks and FTS rows in one transaction."""
        owner, chat = int(owner_id), int(chat_id)
        await self._rag_delete_fts("owner_id = ? AND chat_id = ?",
                                   (owner, chat))
        counts = {}
        for table in ("rag_chunks", "rag_messages", "rag_chat_state"):
            cur = await self._db.execute(
                f"DELETE FROM {table} WHERE owner_id = ? AND chat_id = ?",
                (owner, chat))
            counts[table] = max(int(cur.rowcount or 0), 0)
        await self._db.commit()
        return counts

    async def delete_rag_owner(self, owner_id: int) -> None:
        """Clear every archive of one owner (used by user deletion)."""
        owner = int(owner_id)
        await self._rag_delete_fts("owner_id = ?", (owner,))
        for table in ("rag_chunks", "rag_messages", "rag_chat_state"):
            await self._db.execute(
                f"DELETE FROM {table} WHERE owner_id = ?", (owner,))
        await self._db.commit()

    async def prune_rag_chat(self, owner_id: int, chat_id: int,
                             cutoff: str) -> dict:
        """Delete archive rows older than the retention cutoff.

        Chunks starting before the cutoff are removed with their FTS rows;
        messages older than the cutoff are removed too. The active generation
        and cursor stay valid: incremental indexing continues from the cursor.
        """
        owner, chat, cut = int(owner_id), int(chat_id), str(cutoff)
        await self._rag_delete_fts(
            "owner_id = ? AND chat_id = ? AND sent_from < ?",
            (owner, chat, cut))
        cur = await self._db.execute(
            "DELETE FROM rag_chunks WHERE owner_id = ? AND chat_id = ? "
            "AND sent_from < ?", (owner, chat, cut))
        chunks = max(int(cur.rowcount or 0), 0)
        cur = await self._db.execute(
            "DELETE FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
            "AND sent_at < ?", (owner, chat, cut))
        messages = max(int(cur.rowcount or 0), 0)
        await self._db.commit()
        return {"chunks": chunks, "messages": messages}

    async def _rag_delete_fts_ids(self, ids: list) -> None:
        if not ids or not await self.rag_fts_available():
            return
        marks = ", ".join("?" * len(ids))
        await self._db.execute(
            f"DELETE FROM rag_chunks_fts WHERE rowid IN ({marks})",
            [int(item) for item in ids])

    async def prune_rag_chat_max_chunks(self, owner_id: int, chat_id: int,
                                        max_chunks: int) -> int:
        """Keep only the newest ``max_chunks`` chunks of the active generation."""
        owner, chat = int(owner_id), int(chat_id)
        cap = max(1, int(max_chunks))
        state = await self.get_rag_state(owner, chat)
        if state is None or state["active_generation"] is None:
            return 0
        cur = await self._db.execute(
            "SELECT id, first_message_id FROM rag_chunks "
            "WHERE owner_id = ? AND chat_id = ? AND generation = ? "
            "ORDER BY COALESCE(sent_to, '') DESC, id DESC",
            (owner, chat, int(state["active_generation"])))
        rows = await cur.fetchall()
        if len(rows) <= cap:
            return 0
        keep = rows[:cap]
        drop = rows[cap:]
        drop_ids = [int(row["id"]) for row in drop]
        await self._rag_delete_fts_ids(drop_ids)
        marks = ", ".join("?" * len(drop_ids))
        await self._db.execute(
            f"DELETE FROM rag_chunks WHERE id IN ({marks})", drop_ids)
        cutoff = min(int(row["first_message_id"]) for row in keep)
        await self._db.execute(
            "DELETE FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
            "AND message_id < ?", (owner, chat, cutoff))
        await self._db.commit()
        return len(drop_ids)

    async def _prune_rag_orphan_messages(self, owner_id: int, chat_id: int,
                                         *, commit: bool = False) -> int:
        owner, chat = int(owner_id), int(chat_id)
        cur = await self._db.execute(
            "SELECT MIN(first_message_id) FROM rag_chunks "
            "WHERE owner_id = ? AND chat_id = ?", (owner, chat))
        row = await cur.fetchone()
        cutoff = row[0] if row else None
        if cutoff is None:
            cur = await self._db.execute(
                "DELETE FROM rag_messages WHERE owner_id = ? AND chat_id = ?",
                (owner, chat))
        else:
            cur = await self._db.execute(
                "DELETE FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
                "AND message_id < ?", (owner, chat, int(cutoff)))
        if commit:
            await self._db.commit()
        return max(int(cur.rowcount or 0), 0)

    async def count_rag_chunks(self) -> int:
        cur = await self._db.execute("SELECT COUNT(*) FROM rag_chunks")
        row = await cur.fetchone()
        return int(row[0] or 0) if row else 0

    async def prune_rag_oldest_chunks(self, limit: int) -> dict:
        """Delete globally oldest chunks (and orphan messages) for the DB cap."""
        count = max(1, int(limit))
        cur = await self._db.execute(
            "SELECT id, owner_id, chat_id FROM rag_chunks "
            "ORDER BY COALESCE(sent_to, '') ASC, id ASC LIMIT ?", (count,))
        rows = await cur.fetchall()
        if not rows:
            return {"chunks": 0, "messages": 0}
        ids = [int(row["id"]) for row in rows]
        await self._rag_delete_fts_ids(ids)
        marks = ", ".join("?" * len(ids))
        await self._db.execute(
            f"DELETE FROM rag_chunks WHERE id IN ({marks})", ids)
        affected = {(int(row["owner_id"]), int(row["chat_id"])) for row in rows}
        messages = 0
        for owner, chat in affected:
            messages += await self._prune_rag_orphan_messages(owner, chat)
        await self._db.commit()
        return {"chunks": len(ids), "messages": messages}

    async def vacuum_rag_db(self) -> None:
        """Reclaim free pages after a DB-limit prune (explicit, heavy)."""
        await self._db.commit()
        try:
            cur = await self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await cur.fetchall()
            await cur.close()
        except Exception:
            pass
        cur = await self._db.execute("VACUUM")
        await cur.close()
        await self._db.commit()

    async def prune_all_rag_archives(self, cutoff: str) -> dict:
        """Retention sweep over every archive; returns removed row counts."""
        total = {"chats": 0, "chunks": 0, "messages": 0}
        cur = await self._db.execute(
            "SELECT owner_id, chat_id FROM rag_chat_state")
        for row in await cur.fetchall():
            result = await self.prune_rag_chat(
                int(row["owner_id"]), int(row["chat_id"]), cutoff)
            if result["chunks"] or result["messages"]:
                total["chats"] += 1
                total["chunks"] += result["chunks"]
                total["messages"] += result["messages"]
        return total

    # ── messages / chunks / generations ────────────────────────────────────
    async def next_rag_generation(self, owner_id: int, chat_id: int) -> int:
        cur = await self._db.execute(
            "SELECT COALESCE(MAX(generation), 0) FROM rag_chunks "
            "WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        row = await cur.fetchone()
        max_gen = int(row[0] or 0) if row else 0
        state = await self.get_rag_state(owner_id, chat_id)
        if state is not None and state["active_generation"] is not None:
            max_gen = max(max_gen, int(state["active_generation"]))
        return max_gen + 1

    async def upsert_rag_messages(self, owner_id: int, chat_id: int,
                                  messages: list, *, commit: bool = True) -> int:
        if not messages:
            return 0
        owner, chat = int(owner_id), int(chat_id)
        rows = []
        for msg in messages:
            rows.append((
                owner, chat, int(msg["message_id"]), msg.get("topic_id"),
                msg.get("sent_at"), msg.get("sender_id"),
                msg.get("sender_name"), msg["text"], msg.get("reply_to"),
                msg.get("permalink"), msg["content_hash"],
                msg.get("indexed_at") or _utcnow_iso()))
        await self._db.executemany(
            "INSERT INTO rag_messages "
            "(owner_id, chat_id, message_id, topic_id, sent_at, sender_id, "
            " sender_name, text, reply_to, permalink, content_hash, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, chat_id, message_id) DO UPDATE SET "
            "  topic_id = excluded.topic_id, sent_at = excluded.sent_at, "
            "  sender_id = excluded.sender_id, sender_name = excluded.sender_name, "
            "  text = excluded.text, reply_to = excluded.reply_to, "
            "  permalink = excluded.permalink, content_hash = excluded.content_hash, "
            "  indexed_at = excluded.indexed_at",
            rows)
        if commit:
            await self._db.commit()
        return len(rows)

    async def store_rag_batch(self, owner_id: int, chat_id: int, generation: int,
                              messages: list, chunks: list, *,
                              cursor_message_id: Optional[int] = None,
                              status: Optional[str] = None,
                              error: Optional[str] = None,
                              commit: bool = True) -> dict:
        """Atomically upsert messages + chunks + FTS rows + cursor/state."""
        owner, chat, gen = int(owner_id), int(chat_id), int(generation)
        inserted = 0
        try:
            await self.upsert_rag_messages(owner, chat, messages, commit=False)
            fts = await self.rag_fts_available()
            for chunk in chunks:
                payload = (
                    gen, owner, chat, chunk.get("topic_id"),
                    str(chunk["chunker_version"]),
                    str(chunk["embedding_model"]),
                    str(chunk["embedding_fingerprint"]),
                    int(chunk["embedding_dim"]),
                    int(chunk["first_message_id"]),
                    int(chunk["last_message_id"]),
                    json.dumps(chunk["message_ids"], ensure_ascii=False),
                    chunk.get("sent_from"), chunk.get("sent_to"),
                    chunk["text"], chunk["content_hash"],
                    chunk.get("created_at") or _utcnow_iso(),
                    chunk["embedding"])
                cur = await self._db.execute(
                    "INSERT INTO rag_chunks "
                    "(generation, owner_id, chat_id, topic_id, chunker_version, "
                    " embedding_model, embedding_fingerprint, embedding_dim, "
                    " first_message_id, last_message_id, message_ids, sent_from, "
                    " sent_to, text, content_hash, created_at, embedding) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(owner_id, chat_id, generation, content_hash) "
                    "DO UPDATE SET text = excluded.text, "
                    "  embedding = excluded.embedding, "
                    "  embedding_model = excluded.embedding_model, "
                    "  embedding_fingerprint = excluded.embedding_fingerprint, "
                    "  embedding_dim = excluded.embedding_dim, "
                    "  chunker_version = excluded.chunker_version, "
                    "  message_ids = excluded.message_ids, "
                    "  first_message_id = excluded.first_message_id, "
                    "  last_message_id = excluded.last_message_id, "
                    "  sent_from = excluded.sent_from, sent_to = excluded.sent_to"
                    " RETURNING id", payload)
                row = await cur.fetchone()
                chunk_id = int(row[0])
                if fts:
                    await self._db.execute(
                        "DELETE FROM rag_chunks_fts WHERE rowid = ?", (chunk_id,))
                    await self._db.execute(
                        "INSERT INTO rag_chunks_fts(rowid, text) VALUES (?, ?)",
                        (chunk_id, chunk["text"]))
                inserted += 1
            if cursor_message_id is not None:
                await self._db.execute(
                    "UPDATE rag_chat_state SET "
                    "  last_message_id = MAX(COALESCE(last_message_id, 0), ?), "
                    "  last_indexed_at = ? "
                    "WHERE owner_id = ? AND chat_id = ?",
                    (int(cursor_message_id), _utcnow_iso(), owner, chat))
            if status is not None:
                await self._db.execute(
                    "UPDATE rag_chat_state SET status = ?, last_error = ? "
                    "WHERE owner_id = ? AND chat_id = ?",
                    (status, error, owner, chat))
            if commit:
                await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise
        return {"messages": len(messages), "chunks": inserted}

    async def swap_rag_generation(self, owner_id: int, chat_id: int,
                                  generation: int, *,
                                  embedding_model: str,
                                  embedding_fingerprint: str,
                                  chunker_version: str,
                                  last_message_id: Optional[int],
                                  indexed_at: Optional[str] = None,
                                  messages: Optional[list] = None) -> None:
        """Make a completed rebuild active and replace its message snapshot.

        All deletes/inserts/state changes are one transaction: a failure rolls
        back and leaves the previous generation and message rows untouched.
        ``messages`` is the complete normalized snapshot; a failed rebuild never
        writes it, so it cannot leak into the active archive.
        """
        owner, chat, gen = int(owner_id), int(chat_id), int(generation)
        try:
            old_state = await self.get_rag_state(owner, chat)
            old_gen = (old_state["active_generation"]
                       if old_state is not None else None)
            if old_gen is not None and int(old_gen) != gen:
                await self._delete_rag_generation_rows(owner, chat, int(old_gen))
            await self._delete_rag_generation_rows(owner, chat, gen,
                                                   keep=True)
            if messages is not None:
                await self._db.execute(
                    "DELETE FROM rag_messages WHERE owner_id = ? AND chat_id = ?",
                    (owner, chat))
                await self.upsert_rag_messages(
                    owner, chat, messages, commit=False)
            await self._db.execute(
                "INSERT INTO rag_chat_state "
                "(owner_id, chat_id, enabled, status, embedding_model, "
                " embedding_fingerprint, chunker_version, active_generation, "
                " last_message_id, last_indexed_at, last_error) "
                "VALUES (?, ?, 1, 'idle', ?, ?, ?, ?, ?, ?, NULL) "
                "ON CONFLICT(owner_id, chat_id) DO UPDATE SET "
                "  enabled = 1, status = 'idle', "
                "  embedding_model = excluded.embedding_model, "
                "  embedding_fingerprint = excluded.embedding_fingerprint, "
                "  chunker_version = excluded.chunker_version, "
                "  active_generation = excluded.active_generation, "
                "  last_message_id = excluded.last_message_id, "
                "  last_indexed_at = excluded.last_indexed_at, "
                "  last_error = NULL",
                (owner, chat, embedding_model, embedding_fingerprint,
                 str(chunker_version), gen,
                 None if last_message_id is None else int(last_message_id),
                 indexed_at or _utcnow_iso()))
            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise

    async def _delete_rag_generation_rows(self, owner_id: int, chat_id: int,
                                          generation: int, *,
                                          keep: bool = False) -> int:
        owner, chat, gen = int(owner_id), int(chat_id), int(generation)
        if not keep:
            await self._rag_delete_fts(
                "owner_id = ? AND chat_id = ? AND generation = ?",
                (owner, chat, gen))
            cur = await self._db.execute(
                "DELETE FROM rag_chunks WHERE owner_id = ? AND chat_id = ? "
                "AND generation = ?", (owner, chat, gen))
            return max(int(cur.rowcount or 0), 0)
        # Drop every generation except the one being activated.
        await self._rag_delete_fts(
            "owner_id = ? AND chat_id = ? AND generation != ?",
            (owner, chat, gen))
        await self._db.execute(
            "DELETE FROM rag_chunks WHERE owner_id = ? AND chat_id = ? "
            "AND generation != ?", (owner, chat, gen))
        return 0

    async def discard_rag_generation(self, owner_id: int, chat_id: int,
                                     generation: int) -> int:
        removed = await self._delete_rag_generation_rows(
            owner_id, chat_id, generation)
        await self._db.commit()
        return removed

    # ── retrieval ──────────────────────────────────────────────────────────
    @staticmethod
    def _rag_scope_sql(owner_id: int, chat_ids, date_from, date_to,
                       alias: str = "c"):
        where = [f"{alias}.owner_id = ?"]
        params = [int(owner_id)]
        if chat_ids is not None:
            ids = [int(item) for item in chat_ids]
            if not ids:
                return None, []
            where.append(f"{alias}.chat_id IN ({', '.join('?' * len(ids))})")
            params.extend(ids)
        if date_to is not None:
            where.append(f"{alias}.sent_from <= ?")
            params.append(str(date_to))
        if date_from is not None:
            where.append(f"{alias}.sent_to >= ?")
            params.append(str(date_from))
        return " AND ".join(where), params

    async def rag_lexical_candidates(self, owner_id: int, match_expr: str, *,
                                     chat_ids=None, date_from=None, date_to=None,
                                     limit: int = 50) -> list:
        """BM25 lexical candidates over the ACTIVE generation only."""
        if not match_expr or not await self.rag_fts_available():
            return []
        scope, params = self._rag_scope_sql(owner_id, chat_ids, date_from,
                                            date_to)
        if scope is None:
            return []
        sql = (
            "SELECT c.*, bm25(rag_chunks_fts) AS rank "
            "FROM rag_chunks_fts "
            "JOIN rag_chunks c ON c.id = rag_chunks_fts.rowid "
            "JOIN rag_chat_state s ON s.owner_id = c.owner_id "
            "  AND s.chat_id = c.chat_id "
            "  AND s.active_generation = c.generation "
            f"WHERE {scope} AND rag_chunks_fts MATCH ? "
            "ORDER BY rank LIMIT ?")
        cur = await self._db.execute(sql, tuple(params) + (match_expr,
                                                          int(limit)))
        return list(await cur.fetchall())

    async def rag_vector_candidates(self, owner_id: int, *,
                                    chat_ids=None, date_from=None,
                                    date_to=None, embedding_model=None,
                                    embedding_fingerprint=None,
                                    chunker_version=None,
                                    limit: Optional[int] = None) -> list:
        """Active-generation chunks whose model/chunker matches the config.

        Cosine ranking is done in `core.rag.retrieval` (pure function); this
        query only enforces owner/chat/date/generation/model isolation. Without
        `limit` every matching row is returned so the exact scan takes the true
        top N by similarity (not the first N by row id).
        """
        scope, params = self._rag_scope_sql(owner_id, chat_ids, date_from,
                                            date_to)
        if scope is None:
            return []
        where = [
            scope,
            "s.active_generation = c.generation",
            "s.embedding_model = c.embedding_model",
            "s.embedding_fingerprint = c.embedding_fingerprint",
            "s.chunker_version = c.chunker_version",
        ]
        if embedding_model is not None:
            where.append("c.embedding_model = ?")
            params.append(str(embedding_model))
        if embedding_fingerprint is not None:
            where.append("c.embedding_fingerprint = ?")
            params.append(str(embedding_fingerprint))
        if chunker_version is not None:
            where.append("c.chunker_version = ?")
            params.append(str(chunker_version))
        sql = (
            "SELECT c.* FROM rag_chunks c "
            "JOIN rag_chat_state s ON s.owner_id = c.owner_id "
            "  AND s.chat_id = c.chat_id "
            f"WHERE {' AND '.join(where)} ORDER BY c.id")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        cur = await self._db.execute(sql, tuple(params))
        return list(await cur.fetchall())

    async def rag_state_rows(self, owner_id: int) -> list:
        """Enabled/known states of one owner, joined with active coverage."""
        cur = await self._db.execute(
            "SELECT s.*, COALESCE((SELECT MIN(m.sent_at) FROM rag_messages m "
            "  WHERE m.owner_id = s.owner_id AND m.chat_id = s.chat_id), '') "
            "  AS coverage_from, "
            "COALESCE((SELECT MAX(m.sent_at) FROM rag_messages m "
            "  WHERE m.owner_id = s.owner_id AND m.chat_id = s.chat_id), '') "
            "  AS coverage_to, "
            "(SELECT COUNT(*) FROM rag_messages m "
            "  WHERE m.owner_id = s.owner_id AND m.chat_id = s.chat_id) "
            "  AS message_count "
            "FROM rag_chat_state s WHERE s.owner_id = ? ORDER BY s.chat_id",
            (int(owner_id),))
        return list(await cur.fetchall())

    async def rag_chat_labels(self, owner_id: int, chat_ids: list) -> dict:
        ids = [int(item) for item in chat_ids or ()]
        if not ids:
            return {}
        cur = await self._db.execute(
            "SELECT c.chat_id, c.username, "
            "  (SELECT m.title FROM memberships m WHERE m.chat_id = c.chat_id "
            "   AND m.reader = COALESCE(NULLIF(c.reader, ''), '') LIMIT 1) "
            "  AS member_title "
            "FROM chats c WHERE c.owner_id = ? "
            f"AND c.chat_id IN ({', '.join('?' * len(ids))})",
            (int(owner_id), *ids))
        labels = {}
        for row in await cur.fetchall():
            label = (row["member_title"] or row["username"]
                     or str(row["chat_id"]))
            labels[int(row["chat_id"])] = str(label)
        return labels

    async def rag_count_matching_chunks(self, owner_id: int, *,
                                        chat_ids=None, generation=None,
                                        embedding_model=None,
                                        embedding_fingerprint=None,
                                        chunker_version=None) -> int:
        where, params = self._rag_scope_sql(owner_id, chat_ids, None, None)
        if where is None:
            return 0
        if generation is not None:
            where += " AND c.generation = ?"
            params.append(int(generation))
        if embedding_model is not None:
            where += " AND c.embedding_model = ?"
            params.append(embedding_model)
        if embedding_fingerprint is not None:
            where += " AND c.embedding_fingerprint = ?"
            params.append(embedding_fingerprint)
        if chunker_version is not None:
            where += " AND c.chunker_version = ?"
            params.append(str(chunker_version))
        cur = await self._db.execute(
            "SELECT COUNT(*) FROM rag_chunks c WHERE " + where, tuple(params))
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def rag_chunk_by_id(self, owner_id: int, chunk_id: int):
        cur = await self._db.execute(
            "SELECT * FROM rag_chunks WHERE id = ? AND owner_id = ?",
            (int(chunk_id), int(owner_id)))
        return await cur.fetchone()

    async def rag_chunk_message_ids(self, owner_id: int, chunk_ids: list) -> dict:
        """Message ids of the supplied chunks, keyed by chunk id (owner-scoped)."""
        ids = [int(item) for item in chunk_ids or ()]
        if not ids:
            return {}
        cur = await self._db.execute(
            "SELECT id, message_ids FROM rag_chunks WHERE owner_id = ? "
            f"AND id IN ({', '.join('?' * len(ids))})",
            (int(owner_id), *ids))
        result = {}
        for row in await cur.fetchall():
            try:
                parsed = json.loads(row["message_ids"] or "[]")
            except (TypeError, ValueError):
                parsed = []
            result[int(row["id"])] = [int(value) for value in parsed
                                      if isinstance(value, int)]
        return result

    async def rag_messages_for_chunk(self, owner_id: int, chat_id: int,
                                     message_ids: list) -> list:
        ids = [int(item) for item in message_ids]
        if not ids:
            return []
        cur = await self._db.execute(
            "SELECT * FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
            f"AND message_id IN ({', '.join('?' * len(ids))}) "
            "ORDER BY message_id", (int(owner_id), int(chat_id), *ids))
        return list(await cur.fetchall())

    async def rag_context_messages(self, owner_id: int, chat_id: int,
                                   first_id: int, last_id: int,
                                   window: int = 2) -> list:
        """Small neighbouring window around a selected chunk."""
        owner, chat = int(owner_id), int(chat_id)
        rows = {}
        if window > 0:
            cur = await self._db.execute(
                "SELECT * FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
                "AND message_id < ? ORDER BY message_id DESC LIMIT ?",
                (owner, chat, int(first_id), int(window)))
            for row in await cur.fetchall():
                rows[int(row["message_id"])] = row
            cur = await self._db.execute(
                "SELECT * FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
                "AND message_id > ? ORDER BY message_id ASC LIMIT ?",
                (owner, chat, int(last_id), int(window)))
            for row in await cur.fetchall():
                rows[int(row["message_id"])] = row
        cur = await self._db.execute(
            "SELECT * FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
            "AND message_id >= ? AND message_id <= ? ORDER BY message_id",
            (owner, chat, int(first_id), int(last_id)))
        for row in await cur.fetchall():
            rows[int(row["message_id"])] = row
        return [rows[key] for key in sorted(rows)]

    async def rag_tail_messages(self, owner_id: int, chat_id: int,
                                before_message_id: int, limit: int = 2) -> list:
        cur = await self._db.execute(
            "SELECT * FROM rag_messages WHERE owner_id = ? AND chat_id = ? "
            "AND message_id < ? ORDER BY message_id DESC LIMIT ?",
            (int(owner_id), int(chat_id), int(before_message_id), int(limit)))
        rows = list(await cur.fetchall())
        rows.reverse()
        return rows

    async def rag_coverage(self, owner_id: int, chat_id: int) -> dict:
        """Coverage line data: message/chunk counts and indexed date range."""
        cur = await self._db.execute(
            "SELECT COUNT(*) AS messages, MIN(sent_at) AS sent_from, "
            "MAX(sent_at) AS sent_to FROM rag_messages "
            "WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        msg = await cur.fetchone()
        state = await self.get_rag_state(owner_id, chat_id)
        active = (state["active_generation"]
                  if state is not None else None)
        chunks = 0
        if active is not None:
            cur = await self._db.execute(
                "SELECT COUNT(*) FROM rag_chunks WHERE owner_id = ? "
                "AND chat_id = ? AND generation = ?",
                (int(owner_id), int(chat_id), int(active)))
            row = await cur.fetchone()
            chunks = int(row[0]) if row else 0
        return {
            "messages": int(msg["messages"] or 0) if msg else 0,
            "chunks": chunks,
            "sent_from": msg["sent_from"] if msg else None,
            "sent_to": msg["sent_to"] if msg else None,
            "active_generation": active,
        }
