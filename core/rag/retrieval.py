"""Pure ranking and selection helpers for hybrid RAG retrieval.

The database layer (`service.db_rag.RagQueries`) enforces owner/chat/date/
generation/model isolation in SQL. This module owns the deterministic CPU-side
decisions: FTS query sanitization, vector cosine ranking, reciprocal rank
fusion (RRF), overlap dedupe and chat/date diversification.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

import numpy as np

RRF_K = 60


def query_terms(question: str, max_terms: int = 24) -> list:
    """User terms as plain words/numbers; FTS syntax characters are dropped."""
    terms = []
    seen = set()
    for word in re.findall(r"[^\W_]+", str(question or ""), flags=re.UNICODE):
        token = word.strip()
        if not token:
            continue
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        terms.append(token)
        if len(terms) >= max_terms:
            break
    return terms


def build_fts_query(question: str, max_terms: int = 24) -> str:
    """FTS5 MATCH expression built only from quoted terms (never raw input)."""
    quoted = []
    for term in query_terms(question, max_terms=max_terms):
        quoted.append('"' + term.replace('"', '""') + '"')
    return " OR ".join(quoted)


def rank_vectors(rows: list, query_vector, top_k: int = 50) -> list:
    """Exact cosine similarity over candidate rows, highest first.

    `rows` are DB rows (mappings or attribute objects) with `id`, `embedding`
    and optionally `chat_id`; `embedding` is packed float32. The query vector is
    expected normalized (the encoder normalizes), but is normalized again so a
    custom test vector cannot skew ranking.
    """
    if not rows:
        return []
    query = np.asarray(query_vector, dtype=np.float32).reshape(-1)
    qnorm = float(np.linalg.norm(query))
    if not np.isfinite(qnorm) or qnorm <= 0:
        return []
    query = query / qnorm
    scored = []
    for row in rows:
        try:
            blob = row["embedding"] if _has_key(row, "embedding") else row.embedding
            vector = np.frombuffer(bytes(blob), dtype=np.float32)
        except Exception:
            continue
        if vector.shape[0] != query.shape[0] or not np.all(np.isfinite(vector)):
            continue
        norm = float(np.linalg.norm(vector))
        if norm <= 0:
            continue
        similarity = float(np.dot(vector, query) / norm)
        if not math.isfinite(similarity):
            continue
        row_id = int(row["id"] if _has_key(row, "id") else row.id)
        scored.append((row, similarity, row_id))
    scored.sort(key=lambda item: (-item[1], item[2]))
    limit = max(1, int(top_k))
    return [(row, score) for row, score, _ in scored[:limit]]


def reciprocal_rank_fusion(ranked_id_lists: list, k: int = RRF_K) -> list:
    """Merge ranked id lists: sum 1/(k + rank), rank starting at 1.

    Returns `[(id, score), ...]` sorted by descending score, then id ascending
    for deterministic ties.
    """
    scores = {}
    for ids in ranked_id_lists:
        for rank, item in enumerate(ids or (), start=1):
            if item is None:
                continue
            scores[item] = scores.get(item, 0.0) + 1.0 / (float(k) + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def chunk_message_ids(chunk_row) -> set:
    raw = chunk_row["message_ids"] if _has_key(chunk_row, "message_ids") else chunk_row.message_ids
    try:
        if isinstance(raw, str):
            values = json.loads(raw)
        elif isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            values = json.loads(str(raw))
    except Exception:
        return set()
    result = set()
    for value in values or ():
        try:
            result.add(int(value))
        except (TypeError, ValueError):
            continue
    return result


def _has_key(row, key: str) -> bool:
    try:
        return key in row.keys()
    except Exception:
        return hasattr(row, key)


def _get(row, key, default=None):
    try:
        value = row[key]
        return default if value is None else value
    except Exception:
        return getattr(row, key, default)


def dedupe_overlapping(ranked_ids: list, rows_by_id: dict, *,
                       threshold: float = 0.8) -> list:
    """Drop a lower-ranked chunk that shares most message ids with a kept one."""
    kept = []
    kept_sets = []
    for chunk_id in ranked_ids:
        row = rows_by_id.get(chunk_id)
        ids = chunk_message_ids(row) if row is not None else set()
        duplicate = False
        for existing in kept_sets:
            if not ids or not existing:
                continue
            overlap = len(ids & existing)
            if overlap / max(1, min(len(ids), len(existing))) >= float(threshold):
                duplicate = True
                break
        if not duplicate:
            kept.append(chunk_id)
            kept_sets.append(ids)
    return kept


def diversify_by_chat(ranked_ids: list, rows_by_id: dict, final_count: int,
                      *, max_per_chat: int = None) -> list:
    """Keep the top `final_count` chunks without one chat filling everything."""
    final_count = max(1, int(final_count))
    chats = []
    for chunk_id in ranked_ids:
        row = rows_by_id.get(chunk_id)
        chat = _get(row, "chat_id") if row is not None else None
        if chat not in chats:
            chats.append(chat)
    if len(chats) <= 1:
        return list(ranked_ids[:final_count])
    if max_per_chat is None:
        max_per_chat = max(2, int(math.ceil(final_count / 2.0)))
    selected = []
    per_chat = {}
    leftovers = []
    for chunk_id in ranked_ids:
        row = rows_by_id.get(chunk_id)
        chat = _get(row, "chat_id") if row is not None else None
        if per_chat.get(chat, 0) < max_per_chat:
            selected.append(chunk_id)
            per_chat[chat] = per_chat.get(chat, 0) + 1
        else:
            leftovers.append(chunk_id)
        if len(selected) >= final_count:
            break
    if len(selected) < final_count:
        for chunk_id in leftovers:
            if chunk_id not in selected:
                selected.append(chunk_id)
            if len(selected) >= final_count:
                break
    # Re-sort selected by original rank so the prompt keeps the fused order.
    order = {chunk_id: index for index, chunk_id in enumerate(ranked_ids)}
    selected.sort(key=lambda chunk_id: order.get(chunk_id, 10 ** 9))
    return selected[:final_count]


@dataclass
class Evidence:
    number: int
    chunk: object
    messages: list


def cap_context_messages(messages: list, max_chars: int) -> list:
    """Keep messages in order while the rendered context stays under the cap."""
    if max_chars <= 0:
        return []
    kept = []
    used = 0
    for row in messages:
        text = str(_get(row, "text", "") or "")
        cost = len(text) + 80  # header + separators
        if kept and used + cost > max_chars:
            break
        kept.append(row)
        used += cost
    return kept
