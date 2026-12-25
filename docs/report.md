# ChatSum RAG verification fixes — implementation report

Date: 2026-12-25.

## What was done

All tasks from `docs/plan.md` were implemented in order.

- **Task 1 — `has_summary` consistency and backup/restore integrity.**
  Added `users.has_summary` to `service/backup.py::TABLE_COLUMNS["users"]`;
  added `Database.has_finished_summary()` as the single onboarding signal and
  switched the runner (`runner.owner_has_finished_summary`) and UI
  (`ui_profile.py`) to that field. `delete_chat` recomputes the owner's flag in
  the same transaction; `delete_user` removes the user and summaries;
  `delete_rag_owner` leaves the flag untouched. Backup restore recomputes the
  flag from restored `summaries` rows, covering old CSVs without the column.
  Updated `docs/backup.md`. The legacy plain-dict fallback in `ui_profile.py`
  remains only for old tests/callers; real DB rows use `has_summary`.
- **Task 2 — FTS prefix migration idempotence and safe restore.**
  Added `service.db_schema.fts_ddl_needs_prefix_migration()` using a regex for
  `prefix = '2 3 4 5 6 7 8'`; used it in `Database.connect` and backup
  restore. Split FTS table creation from trigger recreation so repeated
  connects do not execute `CREATE VIRTUAL TABLE`; old tables migrate once and
  stay searchable. Backup restore now refuses a non-empty target before any
  schema/FTS mutation, leaving rows/FTS/schema unchanged.
- **Task 3 — full rebuild cap correctness and pruning safety.**
  Rebuild boundary pages keep the newest messages (`normalized[-remaining:]`);
  exact-cap history is not reported truncated; an older-page probe detects
  real over-cap history. Forum topics always use `TOPIC_READ_LIMIT=500`,
  independent of the page limit. DB-cap pruning joins `rag_chat_state` and
  only deletes active-generation chunks; orphan-message pruning uses the
  active cutoff and protects staged rebuild rows. The DB-cap loop continues
  past the old 64×100 ceiling in bounded batches until the owner has no active
  chunks or no progress is possible, and logs remaining size/reason.
- **Task 4 — freshness sync and queue lifecycle fixes.**
  Moved shared limit helpers to `service/rag_limits.py`; sync rebuilds call
  both `enforce_chat_limits` and `enforce_db_limit`. `RagIndexBusy` no longer
  consumes `checked`/`chats_per_pass` and does not stamp success/failure;
  membership is checked before hash fetching; `pause()` runs before each sync
  state and each `get_messages` batch; topic hash comparison filters to the
  stored topic snapshot; retry backoff exponent is capped; `RagIndexQueue.stop`
  logs active `index_in_flight` keys.
- **Task 5 — billing diagnostics and Task 1 test gaps.**
  One `billable_messages()` count now feeds the pre-answer required count, the
  charge, `diagnostics["billed_messages"]` and the UI footer; malformed `(0,0)`
  sources are consistently skipped. Added router-level tests for
  busy/quota/blocked/refusal/no-evidence/provider-error/DB-charge-failure/
  admin/active cases and an integration onboarding test through `_run_summary`
  and the runner seam.
- **Task 6 — configuration bootstrap single load and env-file order.**
  `validate_config(..., core=...)` accepts an already-loaded core;
  `build_runtime` loads `MODEL_CONFIG.txt` once. Added dependency-light
  `env_bootstrap.py`; `bot_service.prepare_environment()` runs before
  `main`/`service.*` imports; `CHATSUM_ENV_FILE` and `CHATSUM_BOT_CONFIG` are
  resolved lazily at call time. Added a subprocess env-file ordering test and
  an actual file-open count test.
- **Task 7 — legal, help and documentation corrections.**
  Updated `TERMS.txt` (local `bot_service.db` RAG tables, automatic archive,
  provider transfer of question/fragments/recent dialog turns); ru/en help
  and labels (`help.rag.text`, `rag.index_start`/`rag.index_reindex`,
  `help.limits.text`, `limit.text`, `limit.topup_text`); `README.md` (dialog
  context, cap name, live report link, current test count);
  `docs/AlgDescription.md`, `docs/backup.md`, `docs/chat_select.md`.
- **Task 8 — remaining UI split boundary and `main` seam.**
  Extracted Guest Mode to `service/ui_guest.py`, inline queries into
  `service/ui_inline.py::register_inline_handlers`, and plain-link/invite
  handling to `service/ui_links.py`; `service/ui.py` retains router
  composition/onboarding/menu/help/chat-add as the documented navigation
  boundary. `core/run_summary.py::_emit/_emit_file` now route through
  `main.*` seams. Updated `_ui_source` and added route/seam tests.
- **Task 9 — test quality and verification gaps.**
  Replaced the vacuous prompt assertion with checks of `RAG_PROMPT.txt` and
  `_DEFAULT_RAG_PROMPT`; added UI dialog-memory clearing tests for topic
  clear, chat deletion and user deletion; added the remaining Task 1–8
  regression coverage. Re-ran the retrieval latency diagnostic with a fixed
  harness; results below.
- **Task 10 — repository hygiene and report truthfulness.**
  Removed trailing whitespace from `core/run_summary.py` and all new files;
  kept unrelated/pre-existing `backup/*`, `docs/plan.md` edits unstaged and
  untouched. This report records the actual checks, changed files and open
  owner decisions.

## Checks performed

- `./venv/bin/python -m pytest -q tests/test_bot_service.py` — **221 passed,
  3 warnings** (existing `PydanticDeprecatedSince211` warnings from
  `service/htmlsafe.py:51`).
- `./venv/bin/python -m py_compile` on all changed/new Python files — clean.
- `git diff --check` — clean. `git show --check HEAD` (`63e1c32`) still
  reports trailing whitespace in the historical `core/run_summary.py`; the
  working tree fixes it, but no commit was made (plan ground rule: do not
  commit/push unless asked), so `git show --check` can only be clean on the
  next commit.
- Public export smoke: `main.py`, `service/ui.py`, `service/outreach.py` —
  all old top-level names still importable (no missing names).
- Copy-of-production migration check on `/tmp/opencode/prod_migration_copy.db`
  (production file untouched):
  - before: no `users.has_summary`, no `rag_chat_state` sync columns or
    `archive_uid`, no `rag_rebuild_messages`, FTS DDL without `prefix`;
  - first `Database.connect()` applied all migrations; row counts unchanged
    (`users=77`, `summaries=826`, `rag_chat_state=8`, `rag_messages=16992`,
    `rag_chunks=3737`, `rag_chunks_fts=3737`, `rag_rebuild_messages=0`);
  - second `Database.connect()` changed no schema/counts; FTS DDL has
    `prefix = '2 3 4 5 6 7 8'`.
- Task 9 retrieval latency diagnostic (fixed harness, fresh copies of
  `bot_service.db`, frozen 180-item dataset, retrieval-only, only
  `build_fts_query` switched between before/after; thresholds/dataset/
  `tools/rag_eval_build.py` untouched):
  - hybrid: recall@10 0.6362 -> 0.6258, MRR 0.5032 -> 0.4989,
    context_recall 0.6526 -> 0.6487, p95 0.414s -> 0.261s;
  - lexical: recall@10 0.5248 -> 0.5242, MRR 0.4303 -> 0.4420,
    context_recall 0.5401 -> 0.5351, p95 0.135s -> 0.181s;
  - vector: metrics identical (0.6352 / 0.5076 / 0.6557), p95
    0.261s -> 0.272s (+0.011s). The vector code path is identical in both
    runs, so this is measurement noise, not a code regression; no threshold
    was changed.
- Frozen benchmark helper regression check remains green in
  `test_rag_fts_prefix` (output `"релиз" AND "пятницу"`, hash unchanged).

## Changed and new files

New: `env_bootstrap.py`, `service/rag_limits.py`, `service/ui_guest.py`,
`service/ui_links.py`.

Modified: `README.md`, `TERMS.txt`, `bot_service.py`, `core/run_summary.py`,
`docs/AlgDescription.md`, `docs/backup.md`, `docs/chat_select.md`,
`docs/report.md`, `main.py`, `service/backup.py`, `service/bootstrap.py`,
`service/config.py`, `service/db.py`, `service/db_chats.py`,
`service/db_rag.py`, `service/db_schema.py`, `service/db_summaries.py`,
`service/i18n.py`, `service/rag_index.py`, `service/rag_query.py`,
`service/rag_queue.py`, `service/rag_sync.py`, `service/runner.py`,
`service/ui.py`, `service/ui_admin_panel.py`,
`service/ui_filters_settings.py`, `service/ui_history.py`,
`service/ui_inline.py`, `service/ui_profile.py`,
`tests/test_bot_service.py`.

Pre-existing unrelated working-tree changes left untouched and unstaged:
`backup/events/2026-12.csv`, `backup/state/*.csv`, and the owner's
`docs/plan.md` edit. Nothing was committed or pushed.

## Owner decisions and remaining risks

- **Production migrations need a service restart.** The live process still
  runs pre-plan code; the copy-of-production check proves the migrations and
  idempotence, but they apply to `bot_service.db` only when the service
  restarts.
- **Historical commit check.** `git show --check HEAD` remains red because
  commit `63e1c32` already contains trailing whitespace in
  `core/run_summary.py`; the working tree is clean. History was not rewritten.
  A future commit (only plan files, no `backup/*`/generated/owner files) would
  make `git show --check` clean.
- **Generated `outreach/plan.json`.** It is tracked; whether generated plan
  files should be ignored by git remains an owner decision. It was not deleted
  or staged.
- **Latency measurement.** Vector p95 differed by +0.011s while the vector
  code and metrics were identical; treated as noise. If the owner wants a
  stricter latency gate, that is a separate decision; no acceptance threshold
  was changed.
- **Accepted trade-offs.** Sync edit/delete detection still triggers one full
  paged rebuild (expensive on large archives); forum topics remain capped at
  the newest 500 messages; dialog memory is process-local and clears on
  restart/archive UID change/deletion. DB-cap pruning is owner-scoped and
  bounded per batch, but may iterate many batches while a DB stays above cap.
- **UI boundary.** Onboarding/menu/help/router composition and chat-add entry
  points remain in `service/ui.py` by design; Guest Mode, inline queries and
  link/invite handling live in dedicated modules.
