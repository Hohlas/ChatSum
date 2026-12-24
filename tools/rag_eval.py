#!/usr/bin/env python3
"""Offline evaluation harness for RAG retrieval and grounded answers.

Reads an evaluation set stored OUTSIDE the repository/production DB (JSON:
[{question, gold_message_ids, answerable, chat_ids?, lang?, kind?}]), runs
selected retrieval modes over one owner's indexed chats and writes a JSON
report. Run it against a COPY of bot_service.db: answer mode writes token
usage rows.

Metrics per mode:
- recall@10: fraction of gold message ids present in the top-10 retrieved
  chunks (each chunk is matched by its stored message_ids);
- hit@10: 1.0 if at least one gold message id is in those top-10 chunks;
- MRR: reciprocal rank of the first top-10 chunk containing a gold id;
- context_recall: fraction of gold ids present anywhere in the expanded
  evidence passed to the model;
- latency p50/p95 (total) and retrieval-only p50/p95;
- answers_with_valid_citation (the deterministic citation check guarantees a
  valid [S#] for status="answered"; factual correctness and whether the cited
  source actually supports the claim still require manual review of the
  recorded answer and cited sources);
- refusal_rate_unanswerable.

Usage:
    ./venv/bin/python tools/rag_eval.py --eval /path/eval.json \
        --owner 123 --db /path/copy-of-bot_service.db \
        --modes hybrid,lexical,vector --retrieval-only \
        --out /tmp/rag_eval.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
from service.config import Config  # noqa: E402
from service.db import Database  # noqa: E402
from core.embeddings import (EmbeddingProfile, LocalEmbedder,  # noqa: E402
                             profile_from_core)
from service.rag_query import ask_archive  # noqa: E402

REFUSED_STATUSES = ("refused", "refused_uncited", "no_evidence")


def _percentile(values: list, share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1,
                max(0, int(round((len(ordered) - 1) * share))))
    return float(ordered[index])


def _mean(values: list):
    return statistics.mean(values) if values else None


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


def _metrics_for_item(item: dict, outcome,
                      chunk_messages: dict, retrieval_only: bool) -> dict:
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
    return {
        "question": question,
        "answerable": bool(item.get("answerable", True)),
        "lang": item.get("lang"),
        "kind": item.get("kind"),
        "gold_message_ids": sorted(gold),
        "status": outcome.status,
        "answer": answer,
        "retrieved": retrieved,
        "top_chunks": top_chunks,
        "hit_rank": hit_rank,
        "hit@10": (hit_rank is not None) if gold else None,
        "recall@10": (len(gold & top_ids) / len(gold) if gold else None),
        "mrr": (1.0 / hit_rank if hit_rank else 0.0),
        "context_recall": (len(gold & context_ids) / len(gold)
                           if gold else None),
        "sources": [_source_payload(source, cited_numbers)
                    for source in sources],
        "latency_sec": None,
        "retrieval_latency_sec": diagnostics.get("elapsed_sec"),
        "usage": outcome.usage,
        "diagnostics": diagnostics,
    }


def summarize_rows(rows: list, *, retrieval_only: bool) -> dict:
    gold_rows = [row for row in rows if row["recall@10"] is not None]
    answerable = [row for row in rows if row["answerable"]]
    unanswerable = [row for row in rows if not row["answerable"]]
    latencies = [row["latency_sec"] for row in rows
                 if row["latency_sec"] is not None]
    retrieval_latencies = [row["retrieval_latency_sec"] for row in rows
                           if row["retrieval_latency_sec"] is not None]
    return {
        "questions": len(rows),
        "gold_questions": len(gold_rows),
        "recall@10": _mean([row["recall@10"] for row in gold_rows]),
        "hit@10": _mean([float(row["hit@10"]) for row in gold_rows
                         if row["hit@10"] is not None]),
        "mrr": _mean([row["mrr"] for row in gold_rows]),
        "context_recall": _mean([
            row["context_recall"] for row in gold_rows
            if row["context_recall"] is not None]),
        "latency_p50_sec": _percentile(latencies, 0.50),
        "latency_p95_sec": _percentile(latencies, 0.95),
        "retrieval_latency_p50_sec": _percentile(retrieval_latencies, 0.50),
        "retrieval_latency_p95_sec": _percentile(retrieval_latencies, 0.95),
        "answerable_questions": len(answerable),
        "answers_with_valid_citation": (
            None if retrieval_only else
            sum(1 for row in answerable if row["status"] == "answered")),
        "refusal_rate_unanswerable": (
            None if retrieval_only else
            (sum(1 for row in unanswerable
                 if row["status"] in REFUSED_STATUSES) / len(unanswerable)
             if unanswerable else None)),
    }


async def _evaluate(args, items: list, profile: EmbeddingProfile) -> dict:
    cfg = Config.from_env()
    db = await Database(args.db).connect()
    embedder = LocalEmbedder(profile, args.model_dir, threads=cfg.rag_threads,
                             batch_size=cfg.rag_batch_size)
    report = {"owner": args.owner, "model": profile.model_id,
              "revision": profile.revision,
              "variant": profile.onnx_variant,
              "fingerprint": profile.fingerprint,
              "retrieval_only": bool(args.retrieval_only), "modes": {}}
    modes = [item.strip() for item in args.modes.split(",") if item.strip()]
    if any(mode in ("hybrid", "vector") for mode in modes):
        try:
            await embedder.embed_query("warmup query")
        except Exception as exc:              # noqa: BLE001
            report["embedder_warmup_error"] = type(exc).__name__
            print(f"embedder warmup failed: {type(exc).__name__}",
                  file=sys.stderr)
    core = main.new_core()
    try:
        for mode in modes:
            rows = []
            for item in items:
                question = str(item.get("question") or "")
                started = time.monotonic()
                outcome = await ask_archive(
                    core, cfg, db, embedder, args.owner, question,
                    chat_ids=item.get("chat_ids"),
                    date_from=item.get("date_from"),
                    date_to=item.get("date_to"),
                    lang=item.get("lang") or "en",
                    retrieval_mode=mode, answer=not args.retrieval_only,
                    profile=profile)
                latency = time.monotonic() - started
                selected_ids = [int(value) for value in
                                (outcome.diagnostics or {}).get(
                                    "selected_chunk_ids") or ()]
                chunk_messages = await db.rag_chunk_message_ids(
                    args.owner, selected_ids)
                row = _metrics_for_item(
                    item, outcome, chunk_messages, bool(args.retrieval_only))
                row["latency_sec"] = round(latency, 4)
                rows.append(row)
            report["modes"][mode] = {
                **summarize_rows(rows, retrieval_only=bool(args.retrieval_only)),
                "rows": rows,
            }
    finally:
        embedder.close()
        await db.close()
    return report


def main_entry(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval", required=True, help="evaluation JSON path")
    parser.add_argument("--owner", type=int, required=True)
    parser.add_argument("--db", default="bot_service.db")
    parser.add_argument("--model-dir", default="models/multilingual-e5-small")
    parser.add_argument("--model-id", default=None)
    parser.add_argument("--revision", default=None)
    parser.add_argument("--variant", default=None)
    parser.add_argument("--dimension", type=int, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--query-prefix", default=None)
    parser.add_argument("--passage-prefix", default=None)
    parser.add_argument("--modes", default="hybrid,lexical,vector")
    parser.add_argument("--retrieval-only", action="store_true")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    with open(args.eval, encoding="utf-8") as handle:
        items = json.load(handle)
    if isinstance(items, dict):
        items = items.get("questions") or []
    base_core = main.new_core()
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
    report = asyncio.run(_evaluate(args, items, profile))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main_entry())
