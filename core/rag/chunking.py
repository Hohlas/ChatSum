"""Pure tokenizer-aware chunking for the RAG archive.

Decisions in this module are deterministic and free of I/O: the caller passes
the message rows, the token counter (from the model tokenizer) and the token
budgets. A chunk line carries a stable message id, date and author so an answer
can cite a specific message; a long message becomes continuation pieces with
the same message id. The chunk hash folds in the chunker version, message ids,
message content hashes and the rendered text, so re-runs are idempotent and a
chunking change produces a new generation.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

# Special tokens ([CLS], [SEP], padding) plus a small safety margin.
SPECIAL_TOKEN_OVERHEAD = 4


@dataclass(frozen=True)
class SourceMessage:
    message_id: int
    sent_at: str
    sender_id: Optional[int]
    sender_name: str
    text: str
    content_hash: str
    reply_to: Optional[int] = None
    permalink: Optional[str] = None
    topic_id: Optional[int] = None


@dataclass(frozen=True)
class RagChunk:
    message_ids: list
    first_message_id: int
    last_message_id: int
    sent_from: str
    sent_to: str
    text: str
    content_hash: str
    chunker_version: str


@dataclass
class _Unit:
    source_index: int
    message_id: int
    content_hash: str
    part_index: int
    sent_at: str
    line: str
    tokens: int = 0


def message_content_hash(text: str) -> str:
    """Stable hash of the normalized message text (never logged)."""
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def default_count_tokens(text: str) -> int:
    """Conservative fallback when no model tokenizer is available.

    Real indexing always passes the model's tokenizer counter; this fallback is
    only for pure tests/tools without a model (roughly 3 characters per token).
    """
    return max(1, (len(str(text or "")) + 2) // 3)


def apply_prefix(prefix: str, text: str) -> str:
    """Apply a model instruction prefix, adding the separating space once."""
    prefix = str(prefix or "")
    if not prefix:
        return str(text)
    if prefix.endswith((" ", "\t", "\n")):
        return prefix + str(text)
    return prefix + " " + str(text)


def _render_line(message: SourceMessage, part_index: int, text: str) -> str:
    author = (message.sender_name or "").strip()
    if not author and message.sender_id is not None:
        author = f"user:{message.sender_id}"
    author = author or "unknown"
    marker = (f"[{message.message_id}]" if part_index <= 0
              else f"[{message.message_id} p{part_index + 1}]")
    date = (message.sent_at or "").strip()
    head = f"{marker} {date} {author}:".replace("  ", " ")
    return f"{head} {text}" if text else head


def _split_words(text: str) -> list:
    return re.findall(r"\S+\s*", str(text or ""))


def _fit_piece(text: str, message: SourceMessage, part_index: int,
               max_tokens: int, count_tokens: Callable[[str], int]) -> str:
    """Largest prefix of `text` whose rendered line fits `max_tokens`."""
    def fits(candidate: str) -> bool:
        return count_tokens(_render_line(message, part_index, candidate)) <= max_tokens

    if fits(text):
        return text
    words = _split_words(text)
    if not words:
        return ""
    # Binary search over word boundaries.
    lo, hi = 0, len(words)
    best = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits("".join(words[:mid]).rstrip()):
            best = mid
            lo = mid
        else:
            hi = mid - 1
    if best > 0:
        piece = "".join(words[:best]).rstrip()
        return piece
    # A single over-long token: split by characters.
    raw = text
    lo, hi = 0, len(raw)
    best = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(raw[:mid]):
            best = mid
            lo = mid
        else:
            hi = mid - 1
    return raw[:max(1, best)]


def _message_units(message: SourceMessage, source_index: int,
                   max_line_tokens: int,
                   count_tokens: Callable[[str], int]) -> list:
    full_line = _render_line(message, 0, message.text)
    if count_tokens(full_line) <= max_line_tokens:
        return [_Unit(source_index, message.message_id, message.content_hash,
                      0, message.sent_at, full_line)]
    units = []
    rest = str(message.text or "")
    part = 0
    while rest:
        piece = _fit_piece(rest, message, part, max_line_tokens, count_tokens)
        if not piece:
            piece = rest[:1]
        line = _render_line(message, part, piece)
        units.append(_Unit(source_index, message.message_id,
                           message.content_hash, part, message.sent_at, line))
        rest = rest[len(piece):].lstrip()
        part += 1
    return units


def chunk_content_hash(chunker_version, parts: list, text: str) -> str:
    """Hash of chunker version + message ids + content hashes + rendered text."""
    payload = {
        "chunker_version": str(chunker_version),
        "parts": [[int(mid), str(h), int(part)]
                  for mid, h, part in parts],
        "text": text,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _chunk_from_units(units: list, chunker_version: str) -> RagChunk:
    text = "\n".join(unit.line for unit in units)
    ordered_ids = []
    seen = set()
    for unit in units:
        if unit.message_id not in seen:
            seen.add(unit.message_id)
            ordered_ids.append(int(unit.message_id))
    dates = [unit.sent_at for unit in units if unit.sent_at]
    parts = [(unit.message_id, unit.content_hash, unit.part_index)
             for unit in units]
    return RagChunk(
        message_ids=ordered_ids,
        first_message_id=min(ordered_ids),
        last_message_id=max(ordered_ids),
        sent_from=min(dates) if dates else "",
        sent_to=max(dates) if dates else "",
        text=text,
        content_hash=chunk_content_hash(chunker_version, parts, text),
        chunker_version=str(chunker_version),
    )


def chunk_messages(messages: Iterable[SourceMessage],
                   *,
                   count_tokens: Callable[[str], int] = default_count_tokens,
                   max_tokens: int = 512,
                   target_tokens: int = 375,
                   max_messages: int = 20,
                   overlap_messages: int = 2,
                   passage_prefix: str = "",
                   chunker_version: str = "1",
                   special_overhead: int = SPECIAL_TOKEN_OVERHEAD) -> list:
    """Cut ordered messages into overlapping, token-budgeted chunks.

    `max_tokens` is the model's hard limit (passed through the profile);
    `target_tokens` is the chunker's working size leaving room for the prefix
    and special tokens. Every piece of a long message fits `max_tokens`.
    """
    messages = list(messages or [])
    if not messages:
        return []
    max_tokens = max(16, int(max_tokens))
    target_tokens = max(16, min(int(target_tokens), max_tokens))
    max_messages = max(1, int(max_messages))
    overlap_messages = max(0, int(overlap_messages))

    prefix_tokens = count_tokens(apply_prefix(passage_prefix, ""))
    max_line_tokens = max(1, max_tokens - prefix_tokens - int(special_overhead))
    max_allowed = max_line_tokens
    target_allowed = max(1, min(max_line_tokens,
                                target_tokens - prefix_tokens
                                - int(special_overhead)))

    units = []
    for idx, message in enumerate(messages):
        units.extend(_message_units(message, idx, max_line_tokens,
                                    count_tokens))
    if not units:
        return []

    # For lines, `tokens` counts only the rendered line; the separator newline
    # and the instruction prefix are accounted for while packing.
    for unit in units:
        unit.tokens = count_tokens(unit.line)

    def line_count(acc: list) -> int:
        if not acc:
            return 0
        return sum(u.tokens for u in acc) + (len(acc) - 1)

    def unique_sources(acc: list) -> list:
        seen = set()
        ordered = []
        for unit in acc:
            if unit.source_index not in seen:
                seen.add(unit.source_index)
                ordered.append(unit.source_index)
        return ordered

    chunks = []
    current = []
    index = 0
    while index < len(units):
        unit = units[index]
        sources = unique_sources(current)
        adding_sources = sources if unit.source_index in sources else sources + [unit.source_index]
        too_big = (current and
                   line_count(current + [unit]) > target_allowed)
        too_many = current and len(adding_sources) > max_messages
        if too_big or too_many:
            chunks.append(_chunk_from_units(current, chunker_version))
            overlap = []
            if overlap_messages > 0:
                tail_sources = unique_sources(current)[-overlap_messages:]
                for prev in reversed(current):
                    if prev.source_index in tail_sources:
                        candidate = [prev] + overlap
                        if line_count(candidate + [unit]) <= max_allowed:
                            overlap = candidate
                # Keep original order and unique unit objects.
                overlap = [u for u in current if u in overlap]
            current = overlap
            if current and line_count(current + [unit]) > max_allowed:
                current = []
            if line_count(current + [unit]) > max_allowed and current:
                # Extremely defensive: start strictly from the new unit.
                current = []
        current.append(unit)
        index += 1
    if current:
        chunks.append(_chunk_from_units(current, chunker_version))
    return chunks
