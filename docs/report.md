# ChatSum RAG fixes and hardening — implementation report

Date: 2026-12-24.

## What was done

All tasks from `docs/plan.md` were implemented in order, with the existing
`./venv/bin/python -m pytest -q tests/test_bot_service.py` suite kept green.

- **Task 1 — archive question billing and help/legal texts.** Added
  `service/rag_billing.py` (unique evidence-message counting, full
  `quota.access_verdict` decision record preserving `blocked` vs `no_quota`,
  charge only on `answered`, DB-failure handling). `ask_archive` now accepts
  optional injectable quota/charge callbacks and keeps tool/eval calls
  unchanged by default. `ui_rag` enforces one question in flight per user
  (`UiState.rag_in_flight`), keeps the FSM state until the answer/refusal is
  sent, handles `no_quota`/`blocked` and payment-gated top-up, and appends the
  localized billed footer only after a successful charge. Added the explicit
  `users.has_summary` onboarding signal (set in `add_summary`, backfilled by
  migration) and switched `is_novice`/`menu_minimal` to it; first-summary cap
  still agrees with the runner. Updated ru/en help, removed unused filter
  strings, updated `TERMS.txt` (sections 2/3 and privacy section 7),
  `README.md` and `docs/AlgDescription.md`.
- **Task 2 — startup recovery.** Added
  `Database.recover_interrupted_rag_indexing()` (resets `indexing` rows to
  `failed`, discards staged generations/FTS/staging rows, preserves active
  generation; idempotent). `bot_service.py` calls it right after DB connect
  and logs the count.
- **Task 3 — paged full rebuild.** Added `BOT_RAG_REBUILD_MAX_MESSAGES`
  (default 0) to config/allowlist/`BOT_CONFIG.txt`; `collect_archive_messages`
  gained `max_id` and public `archive_message_text`; added
  `rag_rebuild_messages` staging table with cleanup triggers/migration;
  rebuild pages newest-first within retention, stages pages, chunks/embeds
  staged rows in bounded batches, swaps atomically (`from_staging=True`) and
  reports `pages`/`truncated`/`truncation_reason`. Forum topics stay a single
  bounded newest-500 read. Progress payload now carries
  `phase/pages/done/total/messages/chunks`; UI renders collect/index phases
  and truncation/cap notes. Shared post-index limit enforcement is used by
  both queue and admin UI.
- **Task 4 — owner-scoped pruning.** `prune_rag_oldest_chunks` now requires
  `owner_id` and selects only that owner's chunks; `count_rag_chunks` accepts
  an optional owner; queue DB-cap pruning uses the current owner's count in
  bounded batches, logs only a warning at startup/over-cap without deletion,
  and leaves retention global/date-based. Tests assert logical rows/FTS, not
  file bytes (VACUUM rewrites the file).
- **Task 6A — freshness reconciliation.** Added sync columns
  (`last_sync_at`, `sync_failures`, `last_sync_error`) with idempotent
  migration/backfill and stamping on index success; added config keys
  `BOT_RAG_SYNC_INTERVAL_HOURS/BATCH_MESSAGES/CHATS_PER_PASS`; added
  `service/rag_sync.py` with due/backoff policy, batched `get_messages(ids=...)`
  hash checks via the shared `archive_message_text` +
  `message_content_hash` path, full-rebuild on edit/delete, bounded retry
  backoff, `RagIndexBusy` retry-next-pass handling, and no message-text
  logging. Integrated as a low-priority pass in `RagIndexQueue` after pending
  work and while summaries are idle. Updated help/README/AlgDescription.
- **Task 6B — bounded conversation memory.** Added `archive_uid` to
  `rag_chat_state` (migration backfill; regenerated on full rebuild/archive
  recreation; preserved by incremental refresh). Added
  `service/rag_dialog.py` (`RagDialogStore`, TTL/turn/key bounds, injectable
  clock, clear helpers, DB-validated `history_for_chat`, capped
  `build_search_query`). `ask_archive` uses `search_query` for retrieval and
  passes `conversation` to the prompt; prior answers have `[S#]` stripped and
  are marked context-only. UI loads/validates history by current archive UID,
  appends only `answered` turns, and clears on archive delete/rebuild; config
  keys `BOT_RAG_DIALOG_TURNS/TTL_MIN` added. Updated `RAG_PROMPT.txt`,
  `_DEFAULT_RAG_PROMPT`, help/README/AlgDescription.
- **Task 7 — queue coalescing/shutdown.** Added `_rerun` for enqueues arriving
  while a key is `_current` (exactly one follow-up run, including the
  max-index re-enqueue path); `stop()` logs pending/current/rerun keys
  (ids/counts only) and explicitly does not claim a drain. `bot_service.py`
  calls `rag_index_queue.stop()` during shutdown.
- **Task 8 — bounded Russian FTS prefix matching.** Added
  `normalize_query_term`/`build_fts_query` prefix handling for long Cyrillic
  words (documented heuristic, not a full stemmer; examples covered), changed
  FTS DDL to `prefix='2 3 4 5 6 7 8'`, added idempotent old-table migration in
  `Database.connect` and `backup.restore`. `tools/rag_eval_build.py` was not
  changed; its frozen helper output/hash regression check passes.
- **Task 9 — vectorized ranking.** Added owner-scoped light scoring query
  `rag_vector_scoring_rows` (id/chat_id/embedding only) and batched
  `rag_chunks_by_ids`; added vectorized `rank_vector_ids` preserving malformed
  row skip semantics and deterministic tie order; `rank_vectors` remains a
  compatibility wrapper. `ask_archive` loads full chunk rows for top vector
  candidates before dedupe/diversify/context expansion. Tests cover 1500
  vectors, bad rows, ties, fixture dedupe/context, and latency smoke.
- **Task 10 — monolith splits.** Split `main.py` into a façade plus
  `core/run_summary.py` (with lazy `main.*` forwarding seams); split
  `service/ui.py` into router composition/state/navigation plus
  `ui_summary_run.py`, `ui_filters_settings.py`, `ui_schedules.py`,
  `ui_admin_panel.py`, `ui_limits.py`, `ui_history.py` (all listed in the test
  `_ui_source` helper); split `service/outreach.py` into a re-export façade
  plus `outreach_plan.py`, `outreach_probe.py`, `outreach_joins.py`,
  `outreach_dispatch.py`, and shared `outreach_common.py`. Public imports and
  old module paths were verified (main 12/12, ui 13/13, outreach 185/185
  top-level names preserved).
- **Task 11 — config bootstrap and shared parsers.** Added
  `core/config_parse.py` (strict + lenient parsers with exact current error
  behavior), replaced duplicated helpers, added registries `CORE_ENV_KEYS`,
  `CORE_MODEL_ENV_KEYS`, `CORE_LLM_KEY_BASES`, `SERVICE_ENV_KEYS`,
  `MODEL_CONFIG_KEYS`, refactored `main.validate_config` to read an explicit
  env/model file via the core registry, added `main.new_core(model_config_file=None)`,
  added `service/bootstrap.py::build_runtime` with one validation report path,
  and wired `bot_service.py` to it. Updated docs/`BOT_CONFIG.txt` comments.
- **Task 12 — explicit SQLite busy timeout.** Added
  `SQLITE_BUSY_TIMEOUT_MS = 10000`/`SQLITE_BUSY_TIMEOUT_SEC` in
  `service/db_common.py`; `Database.connect` sets `PRAGMA busy_timeout`
  immediately after connect; backup read/restore connections and CLI writers
  (`tools/ops_send.py`, `tools/post_ops.py`, `tools/create_ops_topics.py`)
  use the shared constants. Added drift checks and updated docs/comments.

## Checks performed

- `./venv/bin/python -m pytest -q tests/test_bot_service.py`:
  **219 passed, 3 warnings** (the three existing Pydantic deprecation warnings
  from `service/htmlsafe.py:51`).
- `./venv/bin/python -m py_compile` on all changed/new Python files: clean.
- `git diff --check`: clean.
- Import/public-export smoke: `main.py` (12/12), `service/ui.py` (13/13),
  `service/outreach.py` (185/185) top-level names preserved.
- Task 8 retrieval-only diagnostic on private copies of the DB with the
  existing frozen 180-question dataset (thresholds/dataset/manifest untouched;
  `tools/rag_eval_build.py` unchanged, output/hash regression passed):
  - hybrid: recall@10 0.6338 -> 0.6259 (-0.0080), MRR 0.5172 -> 0.5082
    (-0.0090), context_recall 0.6478 -> 0.6441 (-0.0037), p95 0.284s -> 0.273s
  - lexical: recall@10 0.5355 -> 0.5385 (+0.0030), MRR 0.4448 -> 0.4501
    (+0.0053), context_recall 0.5544 -> 0.5556 (+0.0012), p95 0.142s -> 0.084s
  - vector: identical (0.6406 / 0.5140 / 0.6593), p95 0.201s -> 0.216s
  - This is diagnostic only; the recorded gates remain deferred/inconclusive
    per `docs/RAG_verification_report.md`.

## Changed and new files

New: `core/config_parse.py`, `core/run_summary.py`,
`service/bootstrap.py`, `service/rag_billing.py`, `service/rag_dialog.py`,
`service/rag_sync.py`, `service/outreach_common.py`,
`service/outreach_dispatch.py`, `service/outreach_joins.py`,
`service/outreach_plan.py`, `service/outreach_probe.py`,
`service/ui_admin_panel.py`, `service/ui_filters_settings.py`,
`service/ui_history.py`, `service/ui_limits.py`, `service/ui_schedules.py`,
`service/ui_summary_run.py`, `docs/report.md`.

Modified: `BOT_CONFIG.txt`, `RAG_PROMPT.txt`, `README.md`, `TERMS.txt`,
`bot_service.py`, `core/collect.py`, `core/config.py`, `core/generation.py`,
`core/rag/answer.py`, `core/rag/retrieval.py`, `docs/AlgDescription.md`,
`docs/audit.md` (trailing whitespace cleanup only), `main.py`,
`service/backup.py`, `service/config.py`, `service/db.py`,
`service/db_common.py`, `service/db_rag.py`, `service/db_schema.py`,
`service/db_summaries.py`, `service/i18n.py`, `service/outreach.py`,
`service/rag_index.py`, `service/rag_query.py`, `service/rag_queue.py`,
`service/ui.py`, `service/ui_profile.py`, `service/ui_rag.py`,
`tests/test_bot_service.py`, `tools/create_ops_topics.py`,
`tools/ops_send.py`, `tools/post_ops.py`.

Pre-existing working-tree changes (not made by this implementation) remain
untouched: `backup/` CSV changes, deletion of
`docs/RAG_implementation_report (retrieval-only).md`, and the owner's edits to
`docs/plan.md`/`docs/audit.md`. Nothing was committed or pushed.

## Remaining risks / deferred edges

- The live service has not been restarted; new migrations (users.has_summary,
  rag_chat_state sync columns/archive_uid, rag_rebuild_messages, FTS prefix)
  run on the next `Database.connect()`/restore. They were exercised on test
  databases and private copies, not on the production file.
- Task 8 diagnostic shows a small hybrid recall/MRR regression (-0.008/-0.009)
  alongside a small lexical improvement; no thresholds were changed. The
  heuristic is not a full Russian stemmer and its limitations are documented
  in `core/rag/retrieval.py`/the task summary.
- Task 6A intentionally triggers a full paged rebuild for every detected
  edit/delete (correct and atomic, expensive on large archives); targeted
  updates remain a future optimization. Forum topics are still capped at the
  newest 500 messages (no unverified Telethon pagination guess).
- Task 6B memory is process-local only (no disk table); restart/new
  archive/topic change/delete clears or invalidates it via `archive_uid`.
- Task 10 is behavior-preserving; `main.*` monkeypatch seams are preserved,
  but patching `core.run_summary.*` directly no longer overrides façade calls.
  `service/ui.py` deliberately keeps onboarding/navigation/help/Guest Mode/
  inline/chat-add-ref wiring; `service/outreach.py` re-exports all old names
  and adds an internal `outreach_common.py` to avoid import cycles.
- Task 4 DB-cap pruning never deletes another owner's archive; if the current
  owner has no chunks left and the DB remains over cap, it only logs a warning
  (global retention remains date-based by policy).
- Task 12 busy timeout is 10000 ms; WAL/synchronous settings are unchanged.
