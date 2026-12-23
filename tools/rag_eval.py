#!/usr/bin/env python3
"""Offline evaluation harness for RAG retrieval and grounded answers.

Reads an evaluation set stored OUTSIDE the repository/production DB (JSON:
[{question, gold_message_ids, answerable, chat_ids?, lang?}]), runs selected
retrieval modes over one owner's indexed chats and writes a JSON report with
recall@10, MRR, citation/refusal rates and latency.

Usage:
    ./venv/bin/python tools/rag_eval.py --eval /path/eval.json \
        --owner 123 --modes hybrid,lexical,vector --retrieval-only \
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
from service import i18n  # noqa: E402
from service.config import Config  # noqa: E402
from service.db import Database  # noqa: E402
from core.embeddings import (EmbeddingProfile, LocalEmbedder,  # noqa: E402
                             profile_from_core)
from service.rag_query import ask_archive  # noqa: E402


def _percentile(values: list, share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1,
                max(0, int(round((len(ordered) - 1) * share))))
    return float(ordered[index])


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
    core = main.new_core()
    try:
        for mode in [item.strip() for item in args.modes.split(",")
                     if item.strip()]:
            rows = []
            latencies = []
            for item in items:
                question = str(item.get("question") or "")
                gold = {int(value) for value in item.get("gold_message_ids") or ()}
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
                latencies.append(latency)
                retrieved = [int(source.message_id)
                             for source in outcome.sources or ()][:10]
                hit_rank = next(
                    (rank for rank, mid in enumerate(retrieved, start=1)
                     if mid in gold), None)
                rows.append({
                    "question": question,
                    "answerable": bool(item.get("answerable", True)),
                    "status": outcome.status,
                    "retrieved": retrieved,
                    "hit_rank": hit_rank,
                    "recall@10": (len(gold & set(retrieved)) / len(gold)
                                  if gold else None),
                    "mrr": (1.0 / hit_rank if hit_rank else 0.0),
                    "latency_sec": round(latency, 4),
                    "usage": outcome.usage,
                    "diagnostics": outcome.diagnostics,
                })
            gold_rows = [row for row in rows
                         if row["recall@10"] is not None]
            answerable = [row for row in rows if row["answerable"]]
            unanswerable = [row for row in rows if not row["answerable"]]
            report["modes"][mode] = {
                "questions": len(rows),
                "recall@10": (statistics.mean(row["recall@10"] for row in gold_rows)
                              if gold_rows else None),
                "mrr": (statistics.mean(row["mrr"] for row in gold_rows)
                        if gold_rows else None),
                "latency_p50_sec": _percentile(latencies, 0.50),
                "latency_p95_sec": _percentile(latencies, 0.95),
                "answers_with_valid_citation": sum(
                    1 for row in answerable if row["status"] == "answered"),
                "refusal_rate_unanswerable": (
                    sum(1 for row in unanswerable
                        if row["status"] in ("refused", "refused_uncited",
                                             "no_evidence"))
                    / len(unanswerable) if unanswerable else None),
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
