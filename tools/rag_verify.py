#!/usr/bin/env python3
"""Unattended RAG verification orchestrator (docs/plan.md).

Runs preflight, SQLite backup copies, benchmark build/validation, retrieval,
answers, blind judging, gates and reporting. Never opens the production DB for
writes; never prints provider secrets.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as _dt
import json
import os
import shutil
import sqlite3
import stat
import sys
import time
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import main  # noqa: E402
from core.embeddings import (EmbeddingProfile, LocalEmbedder,  # noqa: E402
                             profile_from_core, validate_model_dir)
from service.config import Config  # noqa: E402
from service.db import Database  # noqa: E402
from service import engine, i18n  # noqa: E402
from tools import rag_eval, rag_eval_build, rag_eval_judge  # noqa: E402
from tools.rag_eval_common import (  # noqa: E402
    REPO_ROOT as COMMON_ROOT, candidate_models, call_provider,
    missing_key_names, pair_id, parse_model_spec, provider_has_key,
    sha256_file, sha256_json, write_private_json, write_private_text)

MARKER_FILE = ".rag_verify_run"
EXIT_CODES = {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 3, "BLOCKED": 4}
LIMITATIONS = [
    "Synthetic questions and model judges are proxies, not human ground truth.",
    "Different reasoning efforts of the same provider/model are not independent models.",
]
SINGLE_MODEL_LIMITATION = (
    "Single-model diagnostic mode was chosen deliberately because only one "
    "provider key/model pair was available in the execution environment. "
    "The answer-quality verdict is INCONCLUSIVE by the plan's independence "
    "rules."
)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _git_info() -> dict:
    try:
        import subprocess
        rev = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True,
            stderr=subprocess.DEVNULL).strip()
        dirty = bool(subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=str(REPO_ROOT), text=True,
            stderr=subprocess.DEVNULL).strip())
        return {"revision": rev, "dirty": dirty}
    except Exception:
        return {"revision": "", "dirty": None}


def _resolve_production_db(cfg) -> Path:
    raw = str(cfg.db_path or "bot_service.db").strip()
    path = Path(raw)
    if not path.is_absolute():
        path = COMMON_ROOT / path
    return path.resolve()


def validate_run_dir(path: Path) -> None:
    """Require a new/empty, owned, 0700, non-symlink run directory."""
    if path.is_symlink():
        raise ValueError("run directory must not be a symlink")
    if path.exists():
        if not path.is_dir():
            raise ValueError("run path exists and is not a directory")
        if path.is_symlink():
            raise ValueError("run directory must not be a symlink")
        if path.stat().st_uid != os.getuid():
            raise ValueError("run directory is not owned by the current user")
        if stat.S_IMODE(path.stat().st_mode) != 0o700:
            raise ValueError("existing run directory mode must be 0700")
        if any(path.iterdir()):
            raise ValueError("run directory must be new or empty")
    else:
        path.mkdir(parents=True, mode=0o700)
    os.chmod(path, 0o700)


def write_marker(run_dir: Path) -> None:
    write_private_json(str(run_dir / MARKER_FILE), {
        "schema_version": 1,
        "owner_uid": os.getuid(),
        "created_at": _utc_now(),
        "tool": "rag_verify",
    })


def copy_database(source: Path, destination: Path) -> dict:
    """Copy a live WAL SQLite DB with the backup API from a read-only source."""
    if source.resolve() == destination.resolve():
        raise ValueError("source and destination are the same file")
    uri = "file:" + urllib.parse.quote(str(source.resolve())) + "?mode=ro"
    src = sqlite3.connect(uri, uri=True)
    dst = sqlite3.connect(str(destination))
    try:
        src.backup(dst)
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if str(integrity).lower() != "ok":
            raise RuntimeError(f"integrity_check failed: {integrity}")
        dst.execute("PRAGMA journal_mode=DELETE").fetchone()
        dst.commit()
    finally:
        src.close()
        dst.close()
    os.chmod(destination, 0o600)
    con = sqlite3.connect(f"file:{urllib.parse.quote(str(destination))}?mode=ro",
                          uri=True)
    try:
        tables = [row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        counts = {}
        for table in tables:
            if table.startswith("sqlite_"):
                continue
            try:
                counts[table] = int(con.execute(
                    f"SELECT COUNT(*) FROM \"{table}\"").fetchone()[0])
            except sqlite3.Error:
                continue
        schema_rows = con.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL ORDER BY type, name").fetchall()
        schema_fp = sha256_json([list(row) for row in schema_rows])
    finally:
        con.close()
    return {"integrity": "ok", "table_counts": counts,
            "schema_fingerprint": schema_fp}


def select_owner(db_path: Path, requested: int = None) -> dict:
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT s.owner_id, COUNT(m.message_id) AS messages "
            "FROM rag_chat_state s "
            "LEFT JOIN rag_messages m ON m.owner_id = s.owner_id "
            "  AND m.chat_id = s.chat_id "
            "WHERE s.enabled = 1 AND s.active_generation IS NOT NULL "
            "GROUP BY s.owner_id ORDER BY messages DESC, s.owner_id").fetchall()
        if requested is not None:
            for row in rows:
                if int(row["owner_id"]) == int(requested):
                    return {"owner": int(requested), "method": "cli"}
            raise ValueError("requested owner has no enabled indexed chats")
        if not rows:
            raise ValueError("no enabled indexed rag_chat_state rows")
        if len(rows) == 1:
            return {"owner": int(rows[0]["owner_id"]), "method": "unique",
                    "messages": int(rows[0]["messages"] or 0)}
        if int(rows[0]["messages"] or 0) == int(rows[1]["messages"] or 0):
            raise ValueError("owner selection tie; pass --owner")
        return {"owner": int(rows[0]["owner_id"]), "method": "dominant",
                "messages": int(rows[0]["messages"] or 0)}
    finally:
        con.close()


def index_health(db_path: Path, owner: int, profile: EmbeddingProfile,
                 test_chat_ids: set) -> dict:
    """Return stale/missing/index_error checks for the scope in the plan."""
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        states = [dict(row) for row in con.execute(
            "SELECT * FROM rag_chat_state WHERE owner_id = ?", (owner,))]
        by_chat = {int(row["chat_id"]): row for row in states}
        scope = set(by_chat)
        scope |= {int(cid) for cid in test_chat_ids}
        stale = []
        missing = []
        index_errors = []
        for chat_id in sorted(scope):
            state = by_chat.get(chat_id)
            if state is None or not state["enabled"] or state["active_generation"] is None:
                if chat_id in test_chat_ids:
                    missing.append(chat_id)
                continue
            from service.rag_index import rag_state_needs_reindex
            if rag_state_needs_reindex(state, profile):
                stale.append(chat_id)
            if state.get("status") == "failed" or str(state.get("last_error") or "").strip():
                index_errors.append(chat_id)
        return {"stale": stale, "missing": missing, "index_errors": index_errors}
    finally:
        con.close()


def _embedding_errors(report: dict) -> list:
    found = []
    for mode, payload in (report.get("modes") or {}).items():
        for row in payload.get("rows") or []:
            diag = row.get("diagnostics") or {}
            if diag.get("embeddings_error") or diag.get("embeddings_unavailable"):
                found.append({"mode": mode, "id": row.get("id"),
                              "error": diag.get("embeddings_error")
                              or diag.get("embeddings_unavailable")})
            if diag.get("lexical_unavailable"):
                found.append({"mode": mode, "id": row.get("id"),
                              "error": "lexical_unavailable"})
    return found


def _select_models(core, cfg, owner, args) -> dict:
    answer_role = engine.model_role(cfg, owner)
    ans_provider, ans_model, _effort, _chunk, _switched = (
        main.resolve_model_with_reserve(core, answer_role))
    answer_pair = {"provider": ans_provider, "model": ans_model,
                   "role": answer_role}
    candidates = candidate_models(core)
    generator = None
    if args.generator_model:
        prov, model, effort = parse_model_spec(args.generator_model)
        if args.generator_reasoning and not effort:
            effort = args.generator_reasoning
        generator = {"provider": prov, "model": model,
                     "reasoning_effort": effort}
    judges = []
    for spec in args.judge_model or []:
        prov, model, effort = parse_model_spec(spec)
        if args.judge_reasoning and not effort:
            effort = args.judge_reasoning
        judges.append({"provider": prov, "model": model,
                       "reasoning_effort": effort})
    if not generator:
        for item in candidates:
            if (item["provider"], item["model"]) != (
                    ans_provider, ans_model):
                generator = dict(item)
                break
    if not generator and args.emulate_same_model:
        generator = {"provider": ans_provider, "model": ans_model,
                     "reasoning_effort": args.generator_reasoning or "low"}
    if not judges:
        used = {(ans_provider, ans_model)}
        if generator:
            used.add((generator["provider"], generator["model"]))
        for item in candidates:
            if len(judges) >= 2:
                break
            pair = (item["provider"], item["model"])
            if pair in used:
                continue
            used.add(pair)
            judges.append(dict(item))
    if not judges and args.emulate_same_model:
        judges = [
            {"provider": ans_provider, "model": ans_model,
             "reasoning_effort": args.judge_reasoning or "low"},
            {"provider": ans_provider, "model": ans_model,
             "reasoning_effort": "high"},
        ]
    conflicts = []
    for label, item in [("generator", generator)] + [
            (f"judge_{i+1}", j) for i, j in enumerate(judges)]:
        if item and (item["provider"], item["model"]) == (
                ans_provider, ans_model):
            conflicts.append({
                "role": label, "provider": item["provider"],
                "model": item["model"],
                "reason": "same provider/model as answer",
                "reasoning_effort": item.get("reasoning_effort"),
            })
    if generator:
        for index, judge in enumerate(judges):
            if (judge["provider"], judge["model"]) == (
                    generator["provider"], generator["model"]):
                conflicts.append({
                    "role": f"judge_{index+1}",
                    "provider": judge["provider"],
                    "model": judge["model"],
                    "reason": "same provider/model as generator",
                    "reasoning_effort": judge.get("reasoning_effort"),
                })
    for left in range(len(judges)):
        for right in range(left + 1, len(judges)):
            if (judges[left]["provider"], judges[left]["model"]) == (
                    judges[right]["provider"], judges[right]["model"]):
                conflicts.append({
                    "role": f"judge_{left+1}/judge_{right+1}",
                    "provider": judges[left]["provider"],
                    "model": judges[left]["model"],
                    "reason": "judges share provider/model",
                    "reasoning_effort": [judges[left].get("reasoning_effort"),
                                         judges[right].get("reasoning_effort")],
                })
    return {
        "answer": answer_pair,
        "generator": generator,
        "judges": judges,
        "independence_conflicts": conflicts,
        "emulate_same_model": bool(args.emulate_same_model),
        "candidates": candidates,
    }


def _remove_db_copy(path: Path) -> bool:
    ok = True
    for candidate in (path, Path(str(path) + "-wal"),
                      Path(str(path) + "-shm"),
                      Path(str(path) + "-journal")):
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            ok = False
    return ok


def _write_verdict(run_dir: Path, verdict_obj: dict, report_md: str) -> None:
    write_private_json(str(run_dir / "verdict.json"), verdict_obj)
    write_private_text(str(run_dir / "report.md"), report_md)
    evidence = []
    for name in ("verdict.json", "report.md", "dataset.json",
                 "dataset.json.manifest.json", "dataset.manifest.json",
                 "retrieval.json", "answers.json", "judgments.json"):
        path = run_dir / name
        if path.is_file():
            evidence.append({
                "path": name,
                "sha256": sha256_file(str(path)),
                "bytes": path.stat().st_size,
            })
    write_private_json(str(run_dir / "evidence.json"), {
        "schema_version": 1,
        "generated_at": _utc_now(),
        "files": evidence,
    })


def _report_markdown(verdict_obj: dict) -> str:
    lines = [
        f"# RAG verification report — {verdict_obj['verdict']}",
        "",
        f"Generated: {verdict_obj.get('generated_at', '')}",
        f"Run directory: `{verdict_obj.get('run_dir', '')}`",
        "",
        "## Gates",
        "",
        "| gate | actual | threshold | n | denominator | status |",
        "|---|---:|---|---:|---:|---|",
    ]
    for gate in verdict_obj.get("gates") or []:
        lines.append(
            f"| {gate.get('name')} | {gate.get('actual')} | "
            f"{gate.get('threshold')} | {gate.get('n')} | "
            f"{gate.get('denominator')} | {gate.get('status')} |")
    lines += ["", "## Reasons", ""]
    for reason in verdict_obj.get("reasons") or []:
        lines.append(f"- {reason}")
    diag = verdict_obj.get("diagnostic_same_model_emulation")
    if diag:
        lines += [
            "", "## Diagnostic single-model judge estimates (not gate values)", "",
            "The answer-quality gates in this report are INCONCLUSIVE because "
            "the same provider/model was used for generator, answers and judges with "
            "different reasoning efforts. The following numbers are diagnostic "
            "only and were excluded from the verdict by the independence rule.",
            "",
            f"- judged items: {diag.get('judged_total')} "
            f"(answerable {diag.get('judged_answerable')}, "
            f"unanswerable {diag.get('judged_unanswerable')})",
            f"- supported: {diag.get('supported_rate')}; "
            f"supported + partially_supported: "
            f"{diag.get('supported_plus_partially_rate')}",
            f"- citation precision: {diag.get('citation_precision')}",
            f"- correct_refusal: {diag.get('correct_refusal_rate')}; "
            f"false_answer: {diag.get('false_answer_rate')}",
            f"- disputed_rate: {diag.get('disputed_rate')}; "
            f"kappa: {diag.get('kappa')}",
        ]
    if verdict_obj.get("missing_preconditions"):
        lines += ["", "## Missing preconditions", ""]
        for item in verdict_obj["missing_preconditions"]:
            lines.append(f"- {item}")
    lines += ["", "## Limitations", ""]
    for item in verdict_obj.get("limitations") or []:
        lines.append(f"- {item}")
    lines += ["", "Reports contain private message text and stay local; "
              "all created files are mode 0600 in a 0700 directory.", ""]
    return "\n".join(lines)


def _prune_old_runs(parent: Path, keep: int = 5) -> list:
    removed = []
    if not parent.is_dir():
        return removed
    runs = []
    for entry in parent.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        marker = entry / MARKER_FILE
        if not marker.is_file():
            continue
        if entry.stat().st_uid != os.getuid():
            continue
        runs.append((entry.stat().st_mtime, entry))
    runs.sort(reverse=True)
    for _mtime, entry in runs[keep:]:
        shutil.rmtree(entry, ignore_errors=True)
        removed.append(str(entry))
    return removed


async def _run(args) -> int:
    os.umask(0o077)
    run_dir = Path(args.out)
    try:
        validate_run_dir(run_dir)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    write_marker(run_dir)
    cfg = Config.from_env()
    core = main.new_core()
    profile = profile_from_core(core)
    model_dir = str(args.model_dir or cfg.rag_model_dir)
    missing_preconditions = []
    missing_keys = missing_key_names(core)
    try:
        validate_model_dir(model_dir, profile)
    except Exception as exc:
        missing_preconditions.append(f"model files: {type(exc).__name__}")
    source_db = (Path(args.db).resolve() if args.db
                 else _resolve_production_db(cfg))
    if not source_db.is_file():
        missing_preconditions.append("production database not found")
    if source_db.is_file():
        try:
            with open(source_db, "rb") as handle:
                handle.read(1)
        except OSError:
            missing_preconditions.append("production database not readable")
        source_size = source_db.stat().st_size
        free = shutil.disk_usage(str(run_dir.parent)).free
        if free < 3 * source_size + 256 * 1024 * 1024:
            missing_preconditions.append("insufficient free space")
    try:
        owner_info = select_owner(source_db, args.owner)
    except Exception as exc:
        owner_info = {"owner": None, "error": str(exc)}
        missing_preconditions.append(f"owner selection: {exc}")
    owner = owner_info.get("owner")
    models = _select_models(core, cfg, owner, args) if owner is not None else {
        "answer": None, "generator": None, "judges": [],
        "independence_conflicts": [], "emulate_same_model": bool(
            args.emulate_same_model), "candidates": []}
    has_any_key = any(provider_has_key(core, p) for p in
                      ("google", "openrouter", "opencode", "nvidia",
                       "tokenharbor"))
    if has_any_key and not args.emulate_same_model and not models["generator"]:
        missing_preconditions.append("no independent generator model available")
    if has_any_key and not args.emulate_same_model and not models["judges"]:
        missing_preconditions.append("no independent judge model available")
    verdict_base = {
        "schema_version": 1,
        "generated_at": _utc_now(),
        "run_dir": str(run_dir),
        "tool": _git_info(),
        "sample_sizes": {},
        "models": {
            "answer": models.get("answer"),
            "generator": models.get("generator"),
            "judges": models.get("judges"),
            "independence_conflicts": models.get("independence_conflicts") or [],
            "emulate_same_model": bool(args.emulate_same_model),
        },
        "gates": [],
        "reasons": [],
        "missing_preconditions": missing_preconditions,
        "limitations": list(LIMITATIONS),
    }
    if args.emulate_same_model:
        verdict_base["limitations"].append(SINGLE_MODEL_LIMITATION)
    if missing_preconditions:
        verdict_base["verdict"] = "BLOCKED"
        verdict_base["reasons"] = list(missing_preconditions)
        _write_verdict(run_dir, verdict_base, _report_markdown(verdict_base))
        return EXIT_CODES["BLOCKED"]
    # No-credentials policy: preflight only without a frozen dataset.
    if not has_any_key:
        if not args.dataset:
            verdict_base["verdict"] = "BLOCKED"
            verdict_base["missing_preconditions"] = [
                f"provider keys missing: {', '.join(missing_keys)}"]
            verdict_base["reasons"] = verdict_base["missing_preconditions"]
            _write_verdict(run_dir, verdict_base, _report_markdown(verdict_base))
            return EXIT_CODES["BLOCKED"]
    retrieval_db = run_dir / "retrieval.db"
    answer_db = run_dir / "answer.db"
    copies = [retrieval_db, answer_db]
    try:
        try:
            copy_info = copy_database(source_db, retrieval_db)
            copy_database(source_db, answer_db)
        except Exception as exc:
            verdict_base["verdict"] = "BLOCKED"
            verdict_base["missing_preconditions"] = [
                f"database copy failed: {type(exc).__name__}"]
            verdict_base["reasons"] = verdict_base["missing_preconditions"]
            _write_verdict(run_dir, verdict_base, _report_markdown(verdict_base))
            return EXIT_CODES["BLOCKED"]
        # Dataset: supplied or built.
        if args.dataset:
            dataset_path = Path(args.dataset)
            raw = json.loads(dataset_path.read_text(encoding="utf-8"))
            items = rag_eval.validate_dataset_structure(raw)
            manifest_path = dataset_path.with_name(dataset_path.name + ".manifest.json")
            if not manifest_path.is_file():
                manifest_path = dataset_path.with_name(
                    dataset_path.stem + ".manifest.json")
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not rag_eval_build.verify_manifest_hash(manifest):
                    raise ValueError("dataset manifest hash mismatch")
                expected = manifest.get("dataset_hash")
                actual = sha256_json(raw)
                if expected and expected != actual:
                    raise ValueError("dataset hash does not match manifest")
        else:
            if not has_any_key:
                verdict_base["verdict"] = "BLOCKED"
                verdict_base["missing_preconditions"] = [
                    f"provider keys missing: {', '.join(missing_keys)}"]
                verdict_base["reasons"] = verdict_base["missing_preconditions"]
                _write_verdict(run_dir, verdict_base, _report_markdown(verdict_base))
                return EXIT_CODES["BLOCKED"]
            gen = models.get("generator") or models.get("answer")
            if not gen:
                raise ValueError("no generator model")
            dataset_path = run_dir / "dataset.json"
            manifest_path = run_dir / "dataset.json.manifest.json"
            try:
                dataset, manifest = await rag_eval_build.build_dataset(
                    db_path=str(retrieval_db), owner=owner, seed=args.seed,
                    out_path=str(dataset_path), manifest_path=str(manifest_path),
                    generator_provider=gen["provider"],
                    generator_model=gen["model"],
                    reasoning_effort=gen.get("reasoning_effort"),
                    target_answerable=args.target_answerable,
                    target_unanswerable=args.target_unanswerable,
                    model_dir=model_dir, core=core, cfg=cfg, profile=profile)
            except rag_eval_build.BuildBlocked as exc:
                verdict_base["verdict"] = "BLOCKED"
                verdict_base["missing_preconditions"] = [f"dataset build: {exc}"]
                verdict_base["reasons"] = list(verdict_base["missing_preconditions"])
                _write_verdict(run_dir, verdict_base,
                               _report_markdown(verdict_base))
                return EXIT_CODES["BLOCKED"]
            items = dataset["items"]
            if not items or manifest.get("status") == "blocked":
                verdict_base["verdict"] = "BLOCKED"
                verdict_base["missing_preconditions"] = [
                    f"dataset build: {manifest.get('blocked_reason') or 'no usable items'}"]
                verdict_base["reasons"] = list(verdict_base["missing_preconditions"])
                _write_verdict(run_dir, verdict_base,
                               _report_markdown(verdict_base))
                return EXIT_CODES["BLOCKED"]
        # DB validation against copy.
        db = await Database(str(retrieval_db)).connect()
        try:
            await rag_eval.validate_dataset_against_db(db, items, owner, profile)
        finally:
            await db.close()
        test_items = [item for item in items if item.get("split") == "test"]
        dev_items = [item for item in items if item.get("split") == "dev"]
        # Retrieval on dev and test.
        retrieval_report = {}
        for split_name, split_items in (("dev", dev_items), ("test", test_items)):
            if not split_items:
                continue
            retrieval_report[split_name] = await rag_eval.evaluate_dataset(
                db_path=str(retrieval_db), items=split_items, owner=owner,
                profile=profile, model_dir=model_dir,
                modes=args.modes, retrieval_only=True)
        write_private_json(str(run_dir / "retrieval.json"), retrieval_report)
        health = index_health(retrieval_db, owner, profile,
                              {int(c) for item in test_items
                               for c in item.get("chat_ids") or []})
        emb_errors = []
        for report in retrieval_report.values():
            emb_errors.extend(_embedding_errors(report))
        preconditions = []
        if health["stale"]:
            preconditions.append(f"stale indexed chats: {health['stale']}")
        if health["missing"]:
            preconditions.append(f"missing indexed chats: {health['missing']}")
        if health["index_errors"]:
            preconditions.append(f"index errors: {health['index_errors']}")
        if emb_errors:
            preconditions.append(f"embedding/index errors: {emb_errors[:5]}")
        if preconditions:
            verdict_base["verdict"] = "BLOCKED"
            verdict_base["missing_preconditions"] = preconditions
            verdict_base["reasons"] = preconditions
            _write_verdict(run_dir, verdict_base, _report_markdown(verdict_base))
            return EXIT_CODES["BLOCKED"]
        # No-credentials with frozen dataset: diagnostics attached to BLOCKED.
        no_keys = not any(provider_has_key(core, p) for p in
                          ("google", "openrouter", "opencode", "nvidia",
                           "tokenharbor"))
        if no_keys:
            verdict_base["verdict"] = "BLOCKED"
            verdict_base["missing_preconditions"] = [
                f"provider keys missing: {', '.join(missing_keys)}"]
            verdict_base["reasons"] = list(verdict_base["missing_preconditions"])
            verdict_base["diagnostics"] = {"retrieval": retrieval_report}
            _write_verdict(run_dir, verdict_base, _report_markdown(verdict_base))
            return EXIT_CODES["BLOCKED"]
        # Answers on test split.
        answer_report = await rag_eval.evaluate_dataset(
            db_path=str(answer_db), items=test_items, owner=owner,
            profile=profile, model_dir=model_dir, modes=["hybrid"],
            retrieval_only=False)
        write_private_json(str(run_dir / "answers.json"), answer_report)
        answer_rows = (answer_report.get("modes", {}).get("hybrid", {})
                       .get("rows") or [])
        # Judges (two passes; same-model emulation is recorded as conflict).
        judge_specs = list(models["judges"])
        if len(judge_specs) == 1 and args.emulate_same_model:
            j = dict(judge_specs[0])
            j["reasoning_effort"] = "high" if (
                str(j.get("reasoning_effort") or "").lower() != "high") else "low"
            judge_specs = [judge_specs[0], j]
        payload_bundle = rag_eval_judge.build_payloads(
            answer_rows, items=test_items, seed=args.seed)
        judge_passes = []
        judge_meta = []
        for index, spec in enumerate(judge_specs):
            prov, model, effort = (spec.get("provider"), spec.get("model"),
                                   spec.get("reasoning_effort"))
            async def _judge_call(messages, *, temperature=0.0,
                                  max_tokens=1600, reasoning_effort=None,
                                  _prov=prov, _model=model, _effort=effort):
                return await call_provider(
                    core, _prov, _model, messages,
                    reasoning_effort=reasoning_effort or _effort,
                    temperature=temperature, max_tokens=max_tokens)
            results = await rag_eval_judge.judge_rows(
                payload_bundle, _judge_call,
                judge={"provider": prov, "model": model,
                       "reasoning_effort": effort,
                       "judge_id": f"judge_{index + 1}"},
                seed=args.seed)
            judge_passes.append({
                "results": results,
                "provider": prov,
                "model": model,
                "reasoning_effort": effort,
                "judge_id": f"judge_{index + 1}",
            })
            judge_meta.append({"provider": prov, "model": model,
                               "reasoning_effort": effort,
                               "judge_id": f"judge_{index + 1}"})
        conflicts = (models.get("independence_conflicts") or [])
        all_test_ids = [item.get("id") for item in test_items]
        conflict_arg = all_test_ids if conflicts else []
        if judge_passes:
            judgment_report = rag_eval_judge.aggregate_judgments(
                answer_rows, *judge_passes,
                independence_conflicts=conflict_arg,
                item_ids=[row.get("id") for row in answer_rows],
                seed=args.seed)
        else:
            judgment_report = rag_eval_judge.aggregate_judgments(
                answer_rows, [], independence_conflicts=conflict_arg,
                item_ids=[row.get("id") for row in answer_rows],
                seed=args.seed)
        judgment_report["judge_passes"] = judge_meta
        judgment_report["payload_excluded_error_ids"] = (
            payload_bundle.get("excluded_error_item_ids") or [])
        judgment_report["independent_judges"] = (
            0 if conflicts else len(judge_passes))
        judgment_report["emulate_same_model"] = bool(args.emulate_same_model)
        if conflicts and judge_passes:
            try:
                judgment_report["diagnostic_same_model_emulation"] = (
                    rag_eval_judge.aggregate_judgments(
                        answer_rows, *judge_passes,
                        independence_conflicts=[],
                        item_ids=[row.get("id") for row in answer_rows],
                        seed=args.seed))
            except Exception as exc:          # noqa: BLE001
                judgment_report["diagnostic_same_model_emulation"] = {
                    "error": type(exc).__name__}
        write_private_json(str(run_dir / "judgments.json"), judgment_report)
        # Gates + verdict.
        verdict_obj, gates = compute_verdict(
            verdict_base=verdict_base, retrieval_report=retrieval_report,
            answer_report=answer_report, judgment_report=judgment_report,
            test_items=test_items, models=models, args=args)
        verdict_obj["gates"] = gates
        diag = judgment_report.get("diagnostic_same_model_emulation")
        if diag:
            verdict_obj["diagnostic_same_model_emulation"] = {
                "note": "Diagnostic only; excluded from gates by the "
                        "independence rule.",
                "judged_total": diag.get("judged_total"),
                "judged_answerable": diag.get("judged_answerable"),
                "judged_unanswerable": diag.get("judged_unanswerable"),
                "supported_rate": diag.get("supported_rate"),
                "supported_plus_partially_rate": diag.get(
                    "supported_plus_partially_rate"),
                "citation_precision": diag.get("citation_precision"),
                "correct_refusal_rate": diag.get("correct_refusal_rate"),
                "false_answer_rate": diag.get("false_answer_rate"),
                "disputed_rate": diag.get("disputed_rate"),
                "kappa": diag.get("kappa"),
                "label_counts_answerable": diag.get(
                    "label_counts_answerable"),
                "label_counts_unanswerable": diag.get(
                    "label_counts_unanswerable"),
            }
        verdict_obj["generated_at"] = _utc_now()
        # Cleanup DB copies (and SQLite sidecars) before writing the final bundle.
        cleanup_ok = True
        for path in copies:
            if not _remove_db_copy(path):
                cleanup_ok = False
        verdict_obj["cleanup"] = {"db_copies_removed": cleanup_ok,
                                  "paths": [str(p) for p in copies]}
        _write_verdict(run_dir, verdict_obj, _report_markdown(verdict_obj))
        _prune_old_runs(run_dir.parent, keep=5)
        return EXIT_CODES[verdict_obj["verdict"]]
    finally:
        for path in copies:
            _remove_db_copy(path)


def compute_verdict(*, verdict_base, retrieval_report, answer_report,
                    judgment_report, test_items, models, args):
    """Pure-ish gate calculation from reports; returns (verdict_obj, gates)."""
    gates = []
    reasons = []
    by_stratum = {}
    for item in test_items:
        by_stratum.setdefault(item.get("stratum"), 0)
        by_stratum[item.get("stratum")] += 1
    sample_sizes = {"test": len(test_items), **by_stratum}
    verdict_base["sample_sizes"] = sample_sizes
    insufficient = (by_stratum.get("direct", 0) < 30
                    or by_stratum.get("paraphrase", 0) < 30
                    or by_stratum.get("unanswerable", 0) < 20)
    if insufficient:
        reasons.append("insufficient test sample size")
    # Retrieval gates from test hybrid report.
    test_ret = (retrieval_report.get("test") or {})
    modes = test_ret.get("modes") or {}
    hybrid = modes.get("hybrid") or {}
    lexical = modes.get("lexical") or {}
    vector = modes.get("vector") or {}
    ret_rows = hybrid.get("rows") or []
    answerable_ret = [r for r in ret_rows if r.get("answerable")]
    def metric(rows, key):
        vals = [r.get(key) for r in rows if r.get(key) is not None]
        return (sum(vals) / len(vals)) if vals else None
    recall = metric(answerable_ret, "recall@10")
    context_recall = metric(answerable_ret, "context_recall")
    mrr = metric(answerable_ret, "mrr")
    lex_recall = lexical.get("recall@10")
    lex_mrr = lexical.get("mrr")
    para_rows = [r for r in (vector.get("rows") or [])
                 if r.get("answerable") and r.get("stratum") == "paraphrase"]
    para_vec_recall = metric(para_rows, "recall@10")
    p95 = hybrid.get("retrieval_latency_p95_sec")
    def add_gate(name, actual, threshold, ok, n=None, denominator=None,
                 status=None):
        if status is None:
            if actual is None or (denominator is not None and not denominator):
                status = "INCONCLUSIVE"
            else:
                status = "PASS" if ok else "FAIL"
        gates.append({
            "name": name, "actual": actual, "threshold": threshold,
            "n": n, "denominator": denominator,
            "status": status,
        })
        if not ok and status != "INCONCLUSIVE":
            reasons.append(f"{name} violated: {actual} vs {threshold}")
        elif status == "INCONCLUSIVE":
            reasons.append(f"{name} is inconclusive: {actual} vs {threshold}")
    add_gate("recall@10", recall, ">= 0.85", recall is not None and recall >= 0.85,
             len(answerable_ret), len(answerable_ret))
    add_gate("context_recall", context_recall, ">= 0.95",
             context_recall is not None and context_recall >= 0.95,
             len(answerable_ret), len(answerable_ret))
    add_gate("mrr", mrr, ">= 0.60", mrr is not None and mrr >= 0.60,
             len(answerable_ret), len(answerable_ret))
    add_gate("hybrid_vs_lexical_recall@10",
             None if (recall is None or lex_recall is None) else recall - lex_recall,
             ">= -0.02",
             recall is not None and lex_recall is not None
             and recall >= lex_recall - 0.02)
    add_gate("hybrid_vs_lexical_mrr",
             None if (mrr is None or lex_mrr is None) else mrr - lex_mrr,
             ">= -0.02",
             mrr is not None and lex_mrr is not None and mrr >= lex_mrr - 0.02)
    add_gate("paraphrase_vector_recall@10", para_vec_recall, ">= 0.70",
             para_vec_recall is not None and para_vec_recall >= 0.70,
             len(para_rows), len(para_rows))
    add_gate("retrieval_p95_sec", p95, "<= 2.0",
             p95 is not None and p95 <= 2.0, len(ret_rows), len(ret_rows))
    # Answer metrics.
    ans_modes = answer_report.get("modes") or {}
    ans_summary = ans_modes.get("hybrid") or {}
    ans_rows = ans_summary.get("rows") or []
    answer_rate = ans_summary.get("answer_rate_answerable")
    provider_error_all = ans_summary.get("provider_error_rate_all")
    if provider_error_all is None:
        provider_error_all = judgment_report.get("provider_error_rate_all")
    ans_answerable = [r for r in ans_rows if r.get("answerable")]
    ans_answered = sum(1 for r in ans_answerable
                       if r.get("status") == "answered")
    judge_error_items = int(judgment_report.get("judge_error_items") or 0)
    judge_error_rate = (
        judge_error_items / len(ans_rows) if ans_rows else None)
    add_gate("answer_rate_answerable", answer_rate, ">= 0.95",
             answer_rate is not None and answer_rate >= 0.95,
             ans_answered, len(ans_answerable))
    # Reliability gates: failure -> INCONCLUSIVE.
    reliability_failed = False
    def add_rel(name, actual, threshold, ok, n=None, denominator=None):
        nonlocal reliability_failed
        if not ok:
            reliability_failed = True
            reasons.append(f"{name} reliability failure: {actual} vs {threshold}")
        gates.append({"name": name, "actual": actual, "threshold": threshold,
                      "n": n, "denominator": denominator,
                      "status": "PASS" if ok else "INCONCLUSIVE"})
    add_rel("provider_error_rate_all", provider_error_all, "<= 0.05",
            provider_error_all is not None and provider_error_all <= 0.05,
            int(round((provider_error_all or 0) * len(ans_rows))),
            len(ans_rows))
    add_rel("judge_error_rate", judge_error_rate, "<= 0.05",
            judge_error_rate is not None and judge_error_rate <= 0.05,
            judge_error_items, len(ans_rows))
    kappa = judgment_report.get("kappa") or {}
    add_rel("kappa_answerable", kappa.get("answerable"), ">= 0.60",
            kappa.get("answerable") is not None
            and kappa.get("answerable") >= 0.60,
            (judgment_report.get("kappa_n") or {}).get("answerable"),
            (judgment_report.get("kappa_n") or {}).get("answerable"))
    add_rel("kappa_unanswerable", kappa.get("unanswerable"), ">= 0.60",
            kappa.get("unanswerable") is not None
            and kappa.get("unanswerable") >= 0.60,
            (judgment_report.get("kappa_n") or {}).get("unanswerable"),
            (judgment_report.get("kappa_n") or {}).get("unanswerable"))
    disputed = judgment_report.get("disputed_rate")
    add_rel("disputed_rate", disputed, "<= 0.10",
            disputed is not None and disputed <= 0.10,
            judgment_report.get("disputed"),
            judgment_report.get("judged_total"))
    independent_judges = int(judgment_report.get("independent_judges") or 0)
    add_rel("two_independent_judges", independent_judges, "== 2",
            independent_judges >= 2)
    conflicts = (models.get("independence_conflicts") or [])
    if conflicts or judgment_report.get("has_independence_conflict"):
        reliability_failed = True
        reasons.append(f"independence conflict: {conflicts}")
        gates.append({"name": "independence_conflict",
                      "actual": judgment_report.get(
                          "independence_conflict_count", len(conflicts)),
                      "threshold": "== 0",
                      "n": judgment_report.get("independence_conflict_count",
                                               len(conflicts)),
                      "denominator": len(ans_rows),
                      "status": "INCONCLUSIVE"})
    # Answer quality gates from aggregation.
    n_ans_judged = judgment_report.get("judged_answerable")
    n_unans_judged = judgment_report.get("judged_unanswerable")
    add_gate("supported", judgment_report.get("supported_rate"), ">= 0.75",
             judgment_report.get("supported_rate") is not None
             and judgment_report.get("supported_rate") >= 0.75,
             judgment_report.get("label_counts_answerable", {}).get(
                 "supported", 0), n_ans_judged)
    add_gate("supported_plus_partial",
             judgment_report.get("supported_plus_partially_rate"),
             ">= 0.90",
             judgment_report.get("supported_plus_partially_rate") is not None
             and judgment_report.get("supported_plus_partially_rate") >= 0.90,
             sum(judgment_report.get("label_counts_answerable", {}).get(k, 0)
                 for k in ("supported", "partially_supported")),
             n_ans_judged)
    cit = judgment_report.get("citation_precision")
    cit_denom = judgment_report.get("citation_denominator")
    if cit is None or not cit_denom:
        reliability_failed = True
        reasons.append("citation precision denominator is zero")
        gates.append({"name": "citation_precision", "actual": cit,
                      "threshold": ">= 0.90", "n": 0,
                      "denominator": cit_denom or 0,
                      "status": "INCONCLUSIVE"})
    else:
        add_gate("citation_precision", cit, ">= 0.90", cit >= 0.90,
                 None, cit_denom)
    add_gate("correct_refusal",
             judgment_report.get("correct_refusal_rate"), ">= 0.85",
             judgment_report.get("correct_refusal_rate") is not None
             and judgment_report.get("correct_refusal_rate") >= 0.85,
             judgment_report.get("label_counts_unanswerable", {}).get(
                 "correct_refusal", 0), n_unans_judged)
    add_gate("false_answer",
             judgment_report.get("false_answer_rate"), "<= 0.10",
             judgment_report.get("false_answer_rate") is not None
             and judgment_report.get("false_answer_rate") <= 0.10,
             judgment_report.get("label_counts_unanswerable", {}).get(
                 "false_answer", 0), n_unans_judged)
    quality_failed = any(g["status"] == "FAIL" for g in gates)
    # Ordered precedence.
    if insufficient or reliability_failed:
        verdict = "INCONCLUSIVE"
    elif quality_failed:
        verdict = "FAIL"
    else:
        verdict = "PASS"
    out = dict(verdict_base)
    out["verdict"] = verdict
    out["reasons"] = reasons
    return out, gates


def main_entry(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, help="new run directory")
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--dataset", default=None)
    parser.add_argument("--db", default=None)
    parser.add_argument("--owner", type=int, default=None)
    parser.add_argument("--model-dir", default=None)
    parser.add_argument("--modes", default="hybrid,lexical,vector")
    parser.add_argument("--generator-model", default=None)
    parser.add_argument("--generator-reasoning", default=None)
    parser.add_argument("--judge-model", action="append", default=[])
    parser.add_argument("--judge-reasoning", default=None)
    parser.add_argument("--emulate-same-model", action="store_true")
    parser.add_argument("--target-answerable", type=int, default=140)
    parser.add_argument("--target-unanswerable", type=int, default=40)
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except SystemExit:
        raise
    except Exception as exc:                  # noqa: BLE001
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main_entry())
