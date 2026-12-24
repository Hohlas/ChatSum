#!/usr/bin/env python3
"""Offline evaluation harness for RAG retrieval and grounded answers.

Reads a versioned evaluation dataset (schema_version == 1, items [...]) stored
OUTSIDE the repository/production DB, validates its structure and database
ownership/index invariants, runs selected retrieval modes over one owner's
indexed chats and writes a JSON report. Run it against a COPY of
bot_service.db inside an explicit private run directory: answer mode writes
token usage rows.

Metrics per mode:
- recall@10: fraction of gold message ids present in the top-10 retrieved
  chunks (each chunk is matched by its stored message_ids);
- hit@10: 1.0 if at least one gold message id is in those top-10 chunks;
- MRR: reciprocal rank of the first top-10 chunk containing a gold id;
- context_recall: fraction of gold ids present anywhere in the expanded
  evidence passed to the model;
- retrieval latency p50/p95 from diagnostics["retrieval_elapsed_sec"] and
  answer latency p50/p95 from total tool wall time; missing timings are None,
  never zero;
- answer_rate_answerable, valid_citation_rate_answerable,
  rows_with_removed_markers, removed_markers_total,
  refusal_rate_unanswerable, no_evidence_count, provider error rates and
  judge_error_rate with explicit denominators;
- factual correctness and whether a cited source actually supports a claim
  still require manual or judge review of the recorded answer and sources.

Usage:
    ./venv/bin/python tools/rag_eval.py --eval /path/dataset.json \
        --owner 123 --db /path/run/copy.db --run-dir /path/run \
        --modes hybrid,lexical,vector --retrieval-only \
        --out /path/run/report.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
import unicodedata
from datetime import date
from pathlib import Path

_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_TOOLS_DIR)
for _path in (_REPO_ROOT, _TOOLS_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import main  # noqa: E402
from rag_eval_common import REPO_ROOT, write_private_json  # noqa: E402
from service import i18n  # noqa: E402
from service.config import Config  # noqa: E402
from service.db import Database  # noqa: E402
from service.rag_index import rag_state_needs_reindex  # noqa: E402
from service.rag_query import AskOutcome, ask_archive  # noqa: E402
from core.embeddings import (EmbeddingProfile, LocalEmbedder,  # noqa: E402
                             profile_from_core)

REFUSED_STATUSES = ("refused", "refused_uncited", "no_evidence")
VALID_SPLITS = ("dev", "test")
VALID_STRATA = ("direct", "paraphrase", "unanswerable")
VALID_LANGS = ("ru", "en")
VALID_MODES = ("hybrid", "lexical", "vector")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ── path guards ────────────────────────────────────────────────────────────

def _symlink_in_path(path: str):
    """Return the first symlink component of an absolute path, if any."""
    absolute = os.path.abspath(os.path.expanduser(str(path)))
    parts = Path(absolute).parts
    if not parts:
        return None
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        if os.path.islink(current):
            return str(current)
    return None


def _resolve_arg_path(raw, name: str) -> tuple:
    text = str(raw or "").strip()
    if not text:
        raise ValueError(f"{name} is required")
    absolute = os.path.abspath(os.path.expanduser(text))
    link = _symlink_in_path(absolute)
    if link:
        raise ValueError(f"{name} path contains a symlink: {link}")
    return absolute, os.path.realpath(absolute)


def _path_inside(child: str, root: str) -> bool:
    try:
        return os.path.commonpath([child, root]) == root
    except ValueError:
        return False


def _production_db_candidates(cfg=None, repo_root=None) -> list:
    cfg = cfg if cfg is not None else Config.from_env()
    raw = str(getattr(cfg, "db_path", "") or "").strip()
    if not raw:
        return []
    raw = os.path.expanduser(raw)
    if os.path.isabs(raw):
        return [raw]
    root = str(repo_root if repo_root is not None else REPO_ROOT)
    candidates = [os.path.join(root, raw)]
    cwd_candidate = os.path.abspath(raw)
    known = {os.path.normcase(os.path.abspath(item)) for item in candidates}
    if os.path.normcase(cwd_candidate) not in known:
        candidates.append(cwd_candidate)
    return candidates


def _same_file_or_path(left: str, right: str) -> bool:
    right_abs = os.path.abspath(os.path.expanduser(str(right)))
    if os.path.exists(left) and os.path.exists(right_abs):
        try:
            if os.path.samefile(left, right_abs):
                return True
        except OSError:
            pass
    try:
        if (os.path.normcase(os.path.realpath(left))
                == os.path.normcase(os.path.realpath(right_abs))):
            return True
    except OSError:
        pass
    return (os.path.normcase(os.path.normpath(left))
            == os.path.normcase(os.path.normpath(right_abs)))


def _ensure_private_dir(path: str) -> None:
    path = os.path.abspath(path)
    if os.path.isdir(path):
        return
    if os.path.lexists(path):
        raise ValueError(f"run path is not a directory: {path}")
    parent = os.path.dirname(path)
    if parent and parent != path and not os.path.exists(parent):
        _ensure_private_dir(parent)
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)


def validate_run_paths(db_path, out_path, run_dir, *,
                       production_db_path=None, repo_root=None,
                       cfg=None) -> tuple:
    """Validate --db, --out and --run-dir; return resolved paths.

    The run directory must be absent or a real directory containing at most the
    explicit DB copy (with SQLite sidecars) and the run marker. Both --db and
    --out must resolve inside it, contain no symlink components, and --db must
    not be the configured production database (same inode/device or path).
    """
    run_abs, run_real = _resolve_arg_path(run_dir, "--run-dir")
    if os.path.exists(run_abs) and not os.path.isdir(run_abs):
        raise ValueError(f"--run-dir is not a directory: {run_abs}")

    db_abs, db_real = _resolve_arg_path(db_path, "--db")
    if production_db_path is not None:
        if isinstance(production_db_path, (list, tuple, set)):
            candidates = [str(item) for item in production_db_path]
        else:
            candidates = [str(production_db_path)]
    else:
        candidates = _production_db_candidates(cfg=cfg, repo_root=repo_root)
    for candidate in candidates:
        if candidate and _same_file_or_path(db_real, candidate):
            raise ValueError(
                "--db must not point to the production database")
    if not _path_inside(db_real, run_real) or db_real == run_real:
        raise ValueError("--db must resolve inside --run-dir")
    if not os.path.isfile(db_real):
        raise ValueError(f"--db is not an existing file: {db_real}")

    out_abs, out_real = _resolve_arg_path(out_path, "--out")
    if not _path_inside(out_real, run_real) or out_real == run_real:
        raise ValueError("--out must resolve inside --run-dir")
    if out_real == db_real:
        raise ValueError("--out must not be the same path as --db")
    if os.path.exists(out_real) and os.path.isdir(out_real):
        raise ValueError(f"--out is a directory: {out_real}")

    if os.path.isdir(run_abs):
        try:
            entries = os.listdir(run_abs)
        except OSError as exc:
            raise ValueError(
                f"--run-dir cannot be inspected: {type(exc).__name__}") from exc
        # The explicit DB copy (plus SQLite sidecars and the run marker) is
        # the only permitted pre-existing content: an empty run directory
        # cannot contain the required existing --db file.
        db_name = os.path.basename(db_real)
        allowed_entries = {
            db_name, db_name + "-wal", db_name + "-shm",
            db_name + "-journal", ".rag_verify_run",
        }
        for target in (db_real, out_real):
            rel = os.path.relpath(target, run_real)
            if rel and not rel.startswith(".."):
                allowed_entries.add(rel.split(os.sep, 1)[0])
        unexpected = [name for name in entries
                      if name not in allowed_entries]
        if unexpected:
            raise ValueError(
                "--run-dir must be new or contain only the explicit DB copy")

    _ensure_private_dir(run_real)
    os.chmod(run_real, 0o700)
    out_parent = os.path.dirname(out_real)
    if out_parent:
        _ensure_private_dir(out_parent)
    return run_real, db_real, out_real


# ── dataset contract ───────────────────────────────────────────────────────

def _normalize_question(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = value.replace("ё", "е")
    tokens = re.findall(r"[^\W_]+", value, flags=re.UNICODE)
    return " ".join(tokens)


def _item_label(index: int, raw) -> str:
    if (isinstance(raw, dict) and isinstance(raw.get("id"), str)
            and raw["id"].strip()):
        return f"items[{index}] (id={raw['id'].strip()!r})"
    return f"items[{index}]"


def _fail(label: str, field: str, detail: str):
    raise ValueError(f"{label}: field {field!r}: {detail}")


def _parse_date_bound(value, label: str, field: str):
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE_RE.match(value):
        _fail(label, field, f"must be null or ISO YYYY-MM-DD, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        _fail(label, field, f"invalid calendar date {value!r}")


def validate_dataset_structure(data) -> list:
    """Validate the versioned benchmark JSON structure; return its items.

    Raises ValueError naming the offending item id/index and field. Database
    ownership and index rules are checked separately by
    validate_dataset_against_db().
    """
    if not isinstance(data, dict):
        raise ValueError(
            "dataset: expected an object with schema_version and items")
    if "schema_version" not in data:
        raise ValueError("dataset: field 'schema_version': is required")
    version = data.get("schema_version")
    if type(version) is not int or version != 1:
        raise ValueError(
            f"dataset: field 'schema_version': must be integer 1, got {version!r}")
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("dataset: field 'items': must be a list")

    items = []
    seen_ids = set()
    seen_questions = {}
    for index, raw in enumerate(raw_items):
        label = _item_label(index, raw)
        if not isinstance(raw, dict):
            raise ValueError(f"{label}: expected an object")
        item_id = raw.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            _fail(label, "id", "must be a non-empty string")
        item_id = item_id.strip()
        if item_id in seen_ids:
            _fail(label, "id", f"duplicate id {item_id!r}")
        seen_ids.add(item_id)

        split = raw.get("split")
        if split not in VALID_SPLITS:
            _fail(label, "split", f"must be one of {VALID_SPLITS}, got {split!r}")
        stratum = raw.get("stratum")
        if stratum not in VALID_STRATA:
            _fail(label, "stratum",
                  f"must be one of {VALID_STRATA}, got {stratum!r}")
        answerable = raw.get("answerable")
        if type(answerable) is not bool:
            _fail(label, "answerable", "must be a boolean")
        expected_answerable = stratum != "unanswerable"
        if answerable != expected_answerable:
            _fail(label, "answerable",
                  f"must be {expected_answerable!r} for stratum {stratum!r}")

        question = raw.get("question")
        if not isinstance(question, str) or not question.strip():
            _fail(label, "question", "must be a non-empty string")
        normalized = _normalize_question(question)
        if not normalized:
            _fail(label, "question", "has no normalized content")
        if normalized in seen_questions:
            _fail(label, "question",
                  f"duplicate normalized question of item "
                  f"{seen_questions[normalized]!r}")
        seen_questions[normalized] = item_id

        lang = raw.get("lang")
        if not isinstance(lang, str) or lang not in VALID_LANGS:
            _fail(label, "lang", f"must be one of {VALID_LANGS}, got {lang!r}")
        refusal = i18n.text(lang, "rag.refusal")
        if not isinstance(refusal, str) or not refusal.strip():
            _fail(label, "lang",
                  f"expected refusal text is missing for language {lang!r}")

        if "gold_message_ids" not in raw:
            _fail(label, "gold_message_ids", "is required")
        raw_gold_ids = raw.get("gold_message_ids")
        if not isinstance(raw_gold_ids, list):
            _fail(label, "gold_message_ids", "must be a list of integers")
        gold_ids = []
        for gold_id in raw_gold_ids:
            if type(gold_id) is not int:
                _fail(label, "gold_message_ids",
                      f"must contain integers, got {gold_id!r}")
            gold_ids.append(gold_id)
        if "gold_text" not in raw:
            _fail(label, "gold_text", "is required")
        gold_text = raw.get("gold_text")
        if not isinstance(gold_text, str):
            _fail(label, "gold_text", "must be a string")
        if answerable:
            if not gold_ids:
                _fail(label, "gold_message_ids",
                      "must be non-empty for answerable items")
            if not gold_text.strip():
                _fail(label, "gold_text",
                      "must be non-empty for answerable items")
        else:
            if gold_ids:
                _fail(label, "gold_message_ids",
                      "must be empty for unanswerable items")
            if gold_text.strip():
                _fail(label, "gold_text",
                      "must be empty for unanswerable items")

        if "chat_ids" not in raw:
            _fail(label, "chat_ids", "is required")
        raw_chat_ids = raw.get("chat_ids")
        if not isinstance(raw_chat_ids, list) or not raw_chat_ids:
            _fail(label, "chat_ids", "must be a non-empty list of integers")
        for chat_id in raw_chat_ids:
            if type(chat_id) is not int:
                _fail(label, "chat_ids",
                      f"must contain integers, got {chat_id!r}")

        parsed_from = _parse_date_bound(
            raw.get("date_from"), label, "date_from")
        parsed_to = _parse_date_bound(raw.get("date_to"), label, "date_to")
        if (parsed_from is not None and parsed_to is not None
                and parsed_from > parsed_to):
            _fail(label, "date_to",
                  "date_from must be less than or equal to date_to")
        items.append(raw)
    return items


def load_dataset(path: str) -> list:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return validate_dataset_structure(data)


def _row_value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


async def validate_dataset_against_db(db, items, owner, profile) -> None:
    """Validate owner ownership and active-generation gold evidence in DB."""
    owner = int(owner)
    if isinstance(items, dict):
        items = validate_dataset_structure(items)
    elif not isinstance(items, (list, tuple)):
        raise ValueError("items must be a list or a dataset object")
    if profile is None:
        raise ValueError("embedding profile is required for dataset validation")

    cur = await db._db.execute(
        "SELECT chat_id FROM chats WHERE owner_id = ?", (owner,))
    owned = {int(_row_value(row, "chat_id")) for row in await cur.fetchall()}
    states = await db.rag_state_rows(owner)
    state_by_chat = {int(_row_value(row, "chat_id")): row
                     for row in (states or ())}
    valid_generation = {}
    for chat_id, state in state_by_chat.items():
        active = _row_value(state, "active_generation")
        if (bool(_row_value(state, "enabled"))
                and active is not None
                and not rag_state_needs_reindex(state, profile)):
            valid_generation[chat_id] = int(active)

    chunk_messages_cache = {}

    async def _active_chunk_message_ids(chat_id: int, generation: int) -> set:
        key = (chat_id, generation)
        if key in chunk_messages_cache:
            return chunk_messages_cache[key]
        cur_local = await db._db.execute(
            "SELECT message_ids FROM rag_chunks WHERE owner_id = ? "
            "AND chat_id = ? AND generation = ?",
            (owner, chat_id, generation))
        result = set()
        for chunk_row in await cur_local.fetchall():
            raw = _row_value(chunk_row, "message_ids")
            try:
                parsed = json.loads(raw or "[]")
            except (TypeError, ValueError):
                parsed = []
            for value in parsed:
                if type(value) is int:
                    result.add(value)
        chunk_messages_cache[key] = result
        return result

    for index, item in enumerate(items):
        label = _item_label(index, item)
        if not isinstance(item, dict):
            raise ValueError(f"{label}: expected an object")
        chat_ids = [int(value) for value in (item.get("chat_ids") or ())]
        if not chat_ids:
            _fail(label, "chat_ids", "must be a non-empty list")
        missing_owned = [chat_id for chat_id in chat_ids
                         if chat_id not in owned]
        if missing_owned:
            _fail(label, "chat_ids",
                  f"not owned by owner {owner}: {missing_owned}")
        if not bool(item.get("answerable")):
            continue
        gold_ids = [int(value)
                    for value in (item.get("gold_message_ids") or ())]
        if not gold_ids:
            _fail(label, "gold_message_ids",
                  "must be non-empty for answerable items")

        message_present = set()
        gold_found = set()
        item_valid_chats = [chat_id for chat_id in chat_ids
                            if chat_id in valid_generation]
        for chat_id in item_valid_chats:
            generation = valid_generation[chat_id]
            chunk_ids = await _active_chunk_message_ids(chat_id, generation)
            message_rows = await db.rag_messages_for_chunk(
                owner, chat_id, gold_ids)
            message_ids = {int(_row_value(row, "message_id"))
                           for row in message_rows}
            message_present |= message_ids
            gold_found |= (message_ids & chunk_ids)
        for gold_id in gold_ids:
            if gold_id in gold_found:
                continue
            if gold_id not in message_present:
                # It may exist in a chat whose state is disabled/stale: look
                # there too so the error names the actual failure reason.
                for chat_id in chat_ids:
                    if chat_id in item_valid_chats:
                        continue
                    rows = await db.rag_messages_for_chunk(
                        owner, chat_id, [gold_id])
                    if rows:
                        message_present.add(gold_id)
                        break
            if gold_id not in message_present:
                reason = (
                    "gold message id not found in rag_messages for "
                    "owner/chat")
            elif not item_valid_chats:
                reason = (
                    "chat has no enabled, non-stale rag_chat_state with "
                    "active_generation")
            else:
                reason = (
                    "gold message id not included in message_ids of an "
                    "active-generation rag_chunks row")
            _fail(label, "gold_message_ids", f"{gold_id}: {reason}")


# ── metrics ────────────────────────────────────────────────────────────────

def _percentile(values: list, share: float):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1,
                max(0, int(round((len(ordered) - 1) * share))))
    return float(ordered[index])


def _mean(values: list):
    return statistics.mean(values) if values else None


def _numeric_or_none(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _removed_markers(row: dict) -> int:
    value = row.get("removed_markers")
    if value is None:
        diagnostics = row.get("diagnostics") or {}
        if isinstance(diagnostics, dict):
            value = diagnostics.get("removed_markers")
    if value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _row_judge_error(row: dict) -> bool:
    if row.get("judge_error"):
        return True
    if row.get("status") == "judge_error":
        return True
    diagnostics = row.get("diagnostics") or {}
    return bool(isinstance(diagnostics, dict)
                and diagnostics.get("judge_error"))


def _row_answer_latency(row: dict):
    value = _numeric_or_none(row.get("answer_latency_sec"))
    if value is not None:
        return value
    return _numeric_or_none(row.get("latency_sec"))


def _source_payload(source, cited_numbers: set) -> dict:
    number = int(source.number)
    return {
        "number": number,
        "chat_id": int(source.chat_id),
        "message_id": int(source.message_id),
        "sent_at": str(source.sent_at or ""),
        "sender_name": str(source.sender_name or ""),
        "permalink": str(source.permalink or ""),
        "text": str(source.text or ""),
        "cited": number in cited_numbers,
    }


def _metrics_for_item(item: dict, outcome, chunk_messages: dict,
                      retrieval_only: bool, *,
                      answer_latency_sec=None) -> dict:
    question = str(item.get("question") or "")
    gold = {int(value) for value in item.get("gold_message_ids") or ()}
    sources = list(outcome.sources or ())
    diagnostics = dict(outcome.diagnostics or {})
    cited_numbers = {int(value) for value in
                     diagnostics.get("valid_citations") or ()}
    selected_ids = [int(value) for value in
                    diagnostics.get("selected_chunk_ids") or ()]
    top_chunks = [{
        "chunk_id": int(chunk_id),
        "message_ids": [int(value) for value in
                        chunk_messages.get(int(chunk_id), ())],
    } for chunk_id in selected_ids[:10]]
    chunk_sets = [set(chunk["message_ids"]) for chunk in top_chunks]
    hit_rank = next(
        (rank for rank, ids in enumerate(chunk_sets, start=1) if ids & gold),
        None)
    top_ids = set().union(*chunk_sets) if chunk_sets else set()
    context_ids = {int(source.message_id) for source in sources}
    retrieved = [int(source.message_id) for source in sources][:10]
    answer = "" if retrieval_only else str(outcome.answer or "")

    retrieval_latency = _numeric_or_none(
        diagnostics.get("retrieval_elapsed_sec"))
    timing_errors = []
    if retrieval_latency is None:
        timing_errors.append("missing_retrieval_elapsed_sec")
        diagnostics["timing_error"] = "missing_retrieval_elapsed_sec"
    if retrieval_only:
        answer_latency = None
    else:
        answer_latency = _numeric_or_none(answer_latency_sec)
        if answer_latency is None:
            answer_latency = _numeric_or_none(
                diagnostics.get("elapsed_sec"))
        if answer_latency is None:
            timing_errors.append("missing_answer_latency_sec")
            diagnostics["timing_error"] = "missing_answer_latency_sec"

    removed_markers = 0
    try:
        removed_markers = max(0, int(diagnostics.get("removed_markers") or 0))
    except (TypeError, ValueError):
        removed_markers = 0

    return {
        "id": item.get("id"),
        "question": question,
        "split": item.get("split"),
        "stratum": item.get("stratum"),
        "answerable": bool(item.get("answerable", True)),
        "lang": item.get("lang"),
        "gold_message_ids": sorted(gold),
        "status": getattr(outcome, "status", "error"),
        "answer": answer,
        "model": str(getattr(outcome, "model", "") or ""),
        "provider": str(getattr(outcome, "provider", "") or ""),
        "error": str(getattr(outcome, "error", "") or ""),
        "usage": getattr(outcome, "usage", {}) or {},
        "retrieved": retrieved,
        "top_chunks": top_chunks,
        "hit_rank": hit_rank,
        "hit@10": (hit_rank is not None) if gold else None,
        "recall@10": (len(gold & top_ids) / len(gold) if gold else None),
        "mrr": (1.0 / hit_rank if hit_rank else 0.0),
        "context_recall": (len(gold & context_ids) / len(gold)
                           if gold else None),
        "removed_markers": removed_markers,
        "timing_error": "; ".join(timing_errors) if timing_errors else None,
        "sources": [_source_payload(source, cited_numbers)
                    for source in sources],
        "retrieval_latency_sec": retrieval_latency,
        "answer_latency_sec": answer_latency,
        "latency_sec": answer_latency,
        "diagnostics": diagnostics,
    }


def summarize_rows(rows: list, retrieval_only: bool = False) -> dict:
    gold_rows = [row for row in rows
                 if row.get("recall@10") is not None]
    answerable = [row for row in rows if row.get("answerable")]
    unanswerable = [row for row in rows if not row.get("answerable")]
    retrieval_latencies = [
        value for value in
        (_numeric_or_none(row.get("retrieval_latency_sec")) for row in rows)
        if value is not None]
    answer_latencies = [
        value for value in
        (_row_answer_latency(row) for row in rows)
        if value is not None]

    summary = {
        "questions": len(rows),
        "gold_questions": len(gold_rows),
        "recall@10": _mean([row.get("recall@10") for row in gold_rows]),
        "hit@10": _mean([
            float(row.get("hit@10")) for row in gold_rows
            if row.get("hit@10") is not None]),
        "mrr": _mean([
            row.get("mrr") for row in gold_rows
            if row.get("mrr") is not None]),
        "context_recall": _mean([
            row.get("context_recall") for row in gold_rows
            if row.get("context_recall") is not None]),
        "retrieval_latency_p50_sec": _percentile(retrieval_latencies, 0.50),
        "retrieval_latency_p95_sec": _percentile(retrieval_latencies, 0.95),
        "answerable_questions": len(answerable),
    }

    if retrieval_only:
        answer_keys = (
            "answer_rate_answerable", "valid_citation_rate_answerable",
            "rows_with_removed_markers", "removed_markers_total",
            "refusal_rate_unanswerable", "no_evidence_count",
            "provider_error_rate_all", "provider_error_rate_answerable",
            "judge_error_rate", "answer_latency_p50_sec",
            "answer_latency_p95_sec",
        )
        for key in answer_keys:
            summary[key] = None
        return summary

    answered_answerable = sum(
        1 for row in answerable if row.get("status") == "answered")
    valid_citations = sum(
        1 for row in answerable
        if row.get("status") == "answered" and _removed_markers(row) == 0)
    removed_rows = sum(1 for row in rows if _removed_markers(row) > 0)
    removed_total = sum(_removed_markers(row) for row in rows)
    refused_unanswerable = sum(
        1 for row in unanswerable
        if row.get("status") in REFUSED_STATUSES)
    no_evidence = sum(
        1 for row in rows if row.get("status") == "no_evidence")
    provider_errors_all = sum(
        1 for row in rows if row.get("status") == "error")
    provider_errors_answerable = sum(
        1 for row in answerable if row.get("status") == "error")
    judge_errors = sum(1 for row in rows if _row_judge_error(row))

    summary.update({
        "answer_rate_answerable": (
            answered_answerable / len(answerable) if answerable else None),
        "valid_citation_rate_answerable": (
            valid_citations / len(answerable) if answerable else None),
        "rows_with_removed_markers": removed_rows,
        "removed_markers_total": removed_total,
        "refusal_rate_unanswerable": (
            refused_unanswerable / len(unanswerable)
            if unanswerable else None),
        "no_evidence_count": no_evidence,
        "provider_error_rate_all": (
            provider_errors_all / len(rows) if rows else None),
        "provider_error_rate_answerable": (
            provider_errors_answerable / len(answerable)
            if answerable else None),
        "judge_error_rate": (
            judge_errors / len(rows) if rows else None),
        "answer_latency_p50_sec": _percentile(answer_latencies, 0.50),
        "answer_latency_p95_sec": _percentile(answer_latencies, 0.95),
    })
    return summary


# ── evaluation runner ──────────────────────────────────────────────────────

def _normalize_modes(modes) -> list:
    if isinstance(modes, str):
        raw = [part.strip() for part in modes.split(",")]
    else:
        raw = [str(part).strip() for part in (modes or ())]
    result = []
    for mode in raw:
        if mode and mode not in result:
            result.append(mode)
    return result


def _filter_splits(items: list, splits) -> list:
    if splits is None:
        return list(items)
    if isinstance(splits, str):
        wanted = {part.strip() for part in splits.split(",") if part.strip()}
    else:
        wanted = {str(part).strip() for part in splits if str(part).strip()}
    unknown = wanted - set(VALID_SPLITS)
    if unknown:
        raise ValueError(f"unknown split(s): {', '.join(sorted(unknown))}")
    if not wanted:
        return list(items)
    return [item for item in items if item.get("split") in wanted]


async def evaluate_dataset(db_path, items, owner, profile, model_dir,
                           modes, retrieval_only=False, *,
                           cfg=None, core=None, splits=None,
                           validate_db=True, embedder=None,
                           answer_call=None, warmup=True) -> dict:
    """Run retrieval/answer evaluation over validated items on a DB copy."""
    if isinstance(items, dict):
        items = validate_dataset_structure(items)
    elif isinstance(items, (list, tuple)):
        items = validate_dataset_structure(
            {"schema_version": 1, "items": list(items)})
    else:
        raise ValueError("items must be a list or a dataset object")

    mode_list = _normalize_modes(modes)
    if not mode_list:
        raise ValueError("at least one retrieval mode is required")
    unknown = [mode for mode in mode_list if mode not in VALID_MODES]
    if unknown:
        raise ValueError(
            f"unknown retrieval mode(s): {', '.join(unknown)}")

    cfg = cfg if cfg is not None else Config.from_env()
    if profile is None:
        core = core if core is not None else main.new_core()
        profile = profile_from_core(core)
    if core is None and not retrieval_only:
        core = main.new_core()

    selected_items = _filter_splits(items, splits)
    owner = int(owner)
    db = Database(str(db_path))
    await db.connect()
    created_embedder = None
    try:
        if validate_db:
            await validate_dataset_against_db(db, items, owner, profile)
        if embedder is None:
            created_embedder = LocalEmbedder(
                profile, model_dir, threads=cfg.rag_threads,
                batch_size=cfg.rag_batch_size)
            embedder = created_embedder

        report = {
            "owner": owner,
            "model": profile.model_id,
            "revision": profile.revision,
            "variant": profile.onnx_variant,
            "fingerprint": profile.fingerprint,
            "retrieval_only": bool(retrieval_only),
            "splits": (sorted({item.get("split") for item in selected_items})
                       if splits is not None else None),
            "items": len(selected_items),
            "modes": {},
        }
        if (warmup and embedder is not None
                and any(mode in ("hybrid", "vector") for mode in mode_list)):
            try:
                await embedder.embed_query("warmup query")
            except Exception as exc:          # noqa: BLE001
                report["embedder_warmup_error"] = type(exc).__name__
                print(f"embedder warmup failed: {type(exc).__name__}",
                      file=sys.stderr)

        for mode in mode_list:
            rows = []
            for item in selected_items:
                question = str(item.get("question") or "")
                started = time.monotonic()
                try:
                    outcome = await ask_archive(
                        core, cfg, db, embedder, owner, question,
                        chat_ids=item.get("chat_ids"),
                        date_from=item.get("date_from"),
                        date_to=item.get("date_to"),
                        lang=item.get("lang") or "en",
                        retrieval_mode=mode,
                        answer=not bool(retrieval_only),
                        profile=profile,
                        answer_call=answer_call)
                except Exception as exc:      # noqa: BLE001
                    outcome = AskOutcome(
                        False, "error", error=type(exc).__name__,
                        diagnostics={"mode": mode})
                elapsed = round(time.monotonic() - started, 4)
                diagnostics = dict(getattr(outcome, "diagnostics", {}) or {})
                selected_ids = [
                    int(value) for value in
                    diagnostics.get("selected_chunk_ids") or ()]
                chunk_messages = await db.rag_chunk_message_ids(
                    owner, selected_ids)
                row = _metrics_for_item(
                    item, outcome, chunk_messages, bool(retrieval_only),
                    answer_latency_sec=(None if retrieval_only else elapsed))
                row["latency_sec"] = elapsed
                rows.append(row)
            report["modes"][mode] = {
                **summarize_rows(rows, retrieval_only=bool(retrieval_only)),
                "rows": rows,
            }
        return report
    finally:
        if created_embedder is not None:
            try:
                created_embedder.close()
            except Exception:                 # noqa: BLE001
                pass
        try:
            await db.close()
        except Exception:                     # noqa: BLE001
            pass


def _build_profile(base_core, args) -> EmbeddingProfile:
    profile = profile_from_core(base_core)
    if any(value is not None for value in (
            args.model_id, args.revision, args.variant, args.dimension,
            args.max_tokens, args.query_prefix, args.passage_prefix)):
        profile = EmbeddingProfile(
            model_id=args.model_id or profile.model_id,
            revision=args.revision or profile.revision,
            onnx_variant=args.variant or profile.onnx_variant,
            dimension=args.dimension or profile.dimension,
            max_tokens=args.max_tokens or profile.max_tokens,
            query_prefix=(profile.query_prefix if args.query_prefix is None
                          else args.query_prefix),
            passage_prefix=(profile.passage_prefix if args.passage_prefix is None
                            else args.passage_prefix),
            pooling=profile.pooling, normalize=profile.normalize,
            chunker_version=profile.chunker_version)
    return profile


def main_entry(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval", required=True, help="dataset JSON path")
    parser.add_argument("--owner", type=int, required=True)
    parser.add_argument("--db", required=True, help="DB copy inside --run-dir")
    parser.add_argument("--run-dir", required=True,
                        help="new or empty private run directory")
    parser.add_argument("--out", required=True,
                        help="report JSON path inside --run-dir")
    parser.add_argument("--model-dir", default="models/multilingual-e5-small")
    parser.add_argument("--model-id", default=None)
    parser.add_argument("--revision", default=None)
    parser.add_argument("--variant", default=None)
    parser.add_argument("--dimension", type=int, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--query-prefix", default=None)
    parser.add_argument("--passage-prefix", default=None)
    parser.add_argument("--modes", default="hybrid,lexical,vector")
    parser.add_argument("--split", default=None,
                        help="optional comma-separated split filter: dev,test")
    parser.add_argument("--retrieval-only", action="store_true")
    args = parser.parse_args(argv)

    try:
        _run_dir, db_path, out_path = validate_run_paths(
            args.db, args.out, args.run_dir)
        items = load_dataset(args.eval)
        base_core = main.new_core()
        profile = _build_profile(base_core, args)
        report = asyncio.run(evaluate_dataset(
            db_path, items, args.owner, profile, args.model_dir,
            args.modes, bool(args.retrieval_only), splits=args.split))
        write_private_json(out_path, report)
        return 0
    except Exception as exc:                  # noqa: BLE001
        print(f"rag_eval: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main_entry())
