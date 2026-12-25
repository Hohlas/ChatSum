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


_CYRILLIC_WORD_RE = re.compile(r"^[А-Яа-яЁё]+$")

# Ordered inflectional suffixes for a deterministic, bounded prefix heuristic.
# -ия/-ие/-иями are deliberately not stripped as whole suffixes: they include
# the stem vowel (сообщение/сообщения -> сообщени), matching the documented
# examples and the actual noun stems.
_RU_INFLECTION_SUFFIXES = (
    "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими", "ая", "яя",
    "ое", "ее", "ые", "ую", "юю", "ой", "ей", "ый", "ий", "ах", "ях",
    "ов", "ев", "ам", "ям", "ом", "ем", "ью", "а", "я", "о", "е", "ы", "и",
    "у", "ю", "ь",
)
_RU_SUFFIXES_BY_LENGTH = tuple(sorted(_RU_INFLECTION_SUFFIXES,
                                      key=len, reverse=True))


def normalize_query_term(term: str) -> str:
    """Bounded Russian prefix normalization for one FTS query term.

    This is a documented heuristic, not a full Russian stemmer: Cyrillic words
    of length >= 5 lose the longest matching inflectional suffix while the
    remaining prefix stays >= 4 characters. Shorter/non-Cyrillic tokens are
    returned unchanged.
    """
    raw = str(term or "")
    if len(raw) < 5 or not _CYRILLIC_WORD_RE.match(raw):
        return raw
    lower = raw.lower()
    for suffix in _RU_SUFFIXES_BY_LENGTH:
        if lower.endswith(suffix):
            prefix = lower[:-len(suffix)]
            if len(prefix) >= 4:
                return prefix
            break
    return raw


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
        normalized = normalize_query_term(term)
        safe = normalized.replace('"', '""')
        if (_CYRILLIC_WORD_RE.match(normalized)
                and len(term) >= 5 and len(normalized) >= 3):
            quoted.append('"' + safe + '"*')
        else:
            quoted.append('"' + safe + '"')
    return " OR ".join(quoted)


def rank_vector_ids(rows: list, query_vector, top_k: int = 50) -> list:
    """Vectorized exact cosine ranking; returns [(id, score)] highest first.

    Preserves the old per-row skip semantics (wrong dimension, non-finite
    values, zero norm, non-finite similarity) with one validation pass, then
    computes one float32 matrix product instead of a Python cosine loop.
    Deterministic ties: descending score, then id ascending.
    """
    if not rows:
        return []
    query = np.asarray(query_vector, dtype=np.float32).reshape(-1)
    qnorm = float(np.linalg.norm(query))
    if not np.isfinite(qnorm) or qnorm <= 0:
        return []
    query = query / qnorm
    expected = query.shape[0]
    valid_ids = []
    vectors = []
    for row in rows:
        try:
            blob = (row["embedding"] if _has_key(row, "embedding")
                    else row.embedding)
            vector = np.frombuffer(bytes(blob), dtype=np.float32)
        except Exception:
            continue
        if vector.shape[0] != expected or not np.all(np.isfinite(vector)):
            continue
        norm = float(np.linalg.norm(vector))
        if norm <= 0:
            continue
        try:
            row_id = int(row["id"] if _has_key(row, "id") else row.id)
        except Exception:
            continue
        valid_ids.append(row_id)
        vectors.append(vector)
    if not vectors:
        return []
    matrix = np.ascontiguousarray(np.stack(vectors), dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        scores = (matrix @ query) / norms
    finite = np.isfinite(scores) & (norms > 0)
    if not np.any(finite):
        return []
    ids_arr = np.asarray(valid_ids, dtype=np.int64)
    valid_idx = np.nonzero(finite)[0]
    scores_arr = scores[valid_idx]
    ids_valid = ids_arr[valid_idx]
    order = np.lexsort((ids_valid, -scores_arr))
    limit = max(1, int(top_k))
    picked = order[:limit]
    return [(int(ids_valid[index]), float(scores_arr[index]))
            for index in picked]


def rank_vectors(rows: list, query_vector, top_k: int = 50) -> list:
    """Exact cosine similarity over candidate rows, highest first.

    Compatibility wrapper around `rank_vector_ids`; returns `(row, score)`.
    """
    if not rows:
        return []
    row_by_id = {}
    for row in rows:
        try:
            row_id = int(row["id"] if _has_key(row, "id") else row.id)
        except Exception:
            continue
        row_by_id.setdefault(row_id, row)
    ranked = rank_vector_ids(rows, query_vector, top_k=top_k)
    return [(row_by_id[row_id], score) for row_id, score in ranked
            if row_id in row_by_id]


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
