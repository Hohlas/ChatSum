# ChatSum RAG verification fixes — implementation report

Date: 2026-12-25.

## Status and git state

The initial implementation of `docs/plan.md` is committed in `1bbe356`
(`feat: add env file loading and RAG limits enforcement`). Verification of
`1bbe356` found follow-up defects; those fixes were committed in `a2c10f9`
(`feat: enhance backup and restore functionality`), which is `HEAD` and
`origin/main`. Its parent `7fb61ef` is a backup snapshot commit (`backup/*`).

Review of `a2c10f9` found the remaining older-page-probe edge and two
documentation/test gaps fixed below. Those last changes and this report are in
the working tree, uncommitted at the time of writing; no new commit or push
was made for them. The live service continues to write `backup/*` files; those
runtime changes are not part of these fixes and remain unstaged.

## Initial implementation in `1bbe356`

- **Task 1 — `has_summary` consistency and backup/restore.** `users.has_summary`
  is exported and restored, recomputed from `summaries`, used as the single
  onboarding signal by UI and runner, and recomputed after `delete_chat`.
- **Task 2 — FTS prefix migration and safe restore.** Regex-based prefix DDL
  detection, idempotent table creation/migration, restore refusal before
  mutating a non-empty target.
- **Task 3 — rebuild caps and pruning.** Newest-boundary-page slicing,
  exact-cap handling, forum topic 500-message read, active-generation-only
  DB-cap pruning, staged rebuild protection, and an uncapped bounded DB-cap
  loop.
- **Task 4 — sync and queue.** Shared `service/rag_limits.py`, sync rebuild
  limits, non-blocking `RagIndexBusy`, membership check before hash reads,
  topic hash filtering, pause wiring, capped retry backoff, honest stop log.
- **Task 5 — billing.** One `billable_messages()` count for quota, charge,
  diagnostics and footer; expanded handler/onboarding tests.
- **Task 6 — bootstrap.** `validate_config(..., core=...)`, one
  `MODEL_CONFIG.txt` read, early env loading, lazy `CHATSUM_ENV_FILE` /
  `CHATSUM_BOT_CONFIG`, model-open count and env-order tests.
- **Task 7 — legal/help/docs.** Updated `TERMS.txt`, ru/en help, limits/top-up
  texts, `README.md`, `docs/AlgDescription.md`, `docs/backup.md`,
  `docs/chat_select.md`, and distinct index/rebuild labels.
- **Task 8 — UI split and `main` seam.** Guest Mode, inline queries and
  link/invite handlers extracted; router composition/onboarding/menu/help/chat
  add remains in `service/ui.py`; `core/run_summary.py` `_emit`/`_emit_file`
  route through `main.*`.
- **Task 9 — test quality.** Prompt checks replace the vacuous assertion;
  dialog-memory clearing tests cover topic clear, chat deletion and user
  deletion; frozen benchmark helper and thresholds are unchanged.
- **Task 10 — hygiene.** Trailing whitespace removed, unrelated backup and
  generated files kept out of the implementation commit.

## Follow-up fixes after verification

- **Restore on an old-schema database.** `service/backup.py` now adds
  `users.has_summary` with `ALTER TABLE` before recomputing it, so
  `restore --force` works on a pre-migration copy. `_is_empty()` now also
  checks `ui_nav` and `rag_chunks_fts`, so a target holding only those rows is
  not treated as empty. `docs/backup.md` documents the old-schema restore and
  lists `rag_rebuild_messages` in the `--force` cleanup summary.
- **FTS DDL idempotence.** `RAG_FTS_TABLE_SQL` uses `CREATE VIRTUAL TABLE IF
  NOT EXISTS`, preventing concurrent-open races and keeping the compatibility
  `RAG_FTS_SCHEMA` executable twice.
- **Rebuild probes.** Older-page probing now filters by retention and excluded
  subjects before deciding `truncated`; a forum topic that hits
  `TOPIC_READ_LIMIT` probes one older message and reports the cap only when an
  older indexable message exists. `core/collect.py` carries the exclusive
  `max_id` probe through the `GetReplies` topic path and accepts
  `excluded_users` so excluded senders are skipped before `limit=1`; the probe
  passes the chat's excluded users to the collector. Tests cover a nearest
  excluded older message followed by a normal one, and the direct collector
  `max_id` + excluded path without a fake collector seam.
- **Malformed sources.** `core/rag/answer.py::build_sources()` rejects
  `(0, 0)` identities, so a malformed source cannot enter the request, be
  cited, or be billed; the malformed-citation regression test covers this.
- **Router-level busy test.** The busy path is now exercised through a real
  aiogram `Dispatcher`/`Bot`/`MemoryStorage` update, including `StateFilter`,
  FSM state cleanup, and the `rag.busy` reply, not only a direct handler call.
- **Sync/pause/queue cleanup.** `rag_sync` reads the topic from the stored
  `rag_chat_state` row and stamps success only after limit enforcement; tests
  prove exact pause counts per state/hash batch, repeated busy passes, and
  `stop()` deduplication of the current key against `index_in_flight`.
  `ui_rag` imports limit helpers from `service.rag_limits` directly;
  `ui_links` imports `FSMContext` explicitly.
- **Single env-file load.** `service/bootstrap.py::build_runtime` accepts
  `load_env=False`; `bot_service.py` calls `build_runtime(load_env=False)` after
  `prepare_environment()`, so `dotenv.load_dotenv` runs once in the normal
  startup. The subprocess test now actually runs `prepare_environment()` then
  `build_runtime(load_env=False)` and counts one `dotenv.load_dotenv` call,
  instead of grepping source text.
- **Disclosure and docs.** `rag.index_disclosure` in ru/en and
  `docs/AlgDescription.md` now state that a bounded number of recent dialog
  turns is sent to the provider; `README.md` describes `docs/plan.md` as the
  verification-fixes plan; tests assert the disclosure wording, the
  `AlgDescription` wording, and the backup documentation.
- **Test assertions.** The two literal `check(..., True)` calls in
  `test_rag_fts_prefix` were replaced by assertions on the actual FTS DDL.

## Checks performed

- `./venv/bin/python -m pytest -q tests/test_bot_service.py` — **221 passed,
  3 warnings** (the three existing `PydanticDeprecatedSince211` warnings from
  `service/htmlsafe.py:51`).
- `./venv/bin/python -m py_compile` on all modified/new Python files — clean.
- `git diff --check` — clean. `git show --check HEAD` (`a2c10f9`) — clean.
  Historical `git show --check 63e1c32` still reports trailing whitespace in
  the old `core/run_summary.py`; history was not rewritten.
- Consistent copy-of-production migration check using SQLite's backup API
  (`/tmp/opencode/prod_migration_copy_consistent.db`; production untouched):
  before the copy had no `users.has_summary`, no sync/`archive_uid` columns and
  no FTS prefix; after `Database.connect()` row counts stayed `users=77`,
  `summaries=827`, `rag_rebuild_messages` existed, `has_summary` and
  `archive_uid` were added, and FTS DDL had
  `prefix = '2 3 4 5 6 7 8'`; a second connect changed nothing and emitted no
  migration messages.
- Frozen benchmark files were not changed: `tools/rag_eval_build.py` output
  remains `"релиз" AND "пятницу"` with the recorded SHA-256.
- Public facades `main.py`, `service/ui.py`, `service/outreach.py` keep their
  old top-level names (checked by the suite after the split).

### Retrieval latency diagnostic (Task 9)

Single-run measurement on fresh copies of `bot_service.db` with the frozen
180-item dataset, retrieval-only, switching only `build_fts_query`; thresholds,
dataset and `tools/rag_eval_build.py` were not changed:

- hybrid: recall@10 `0.6362 -> 0.6258`, MRR `0.5032 -> 0.4989`,
  context_recall `0.6526 -> 0.6487`, p95 `0.414s -> 0.261s`;
- lexical: recall@10 `0.5248 -> 0.5242`, MRR `0.4303 -> 0.4420`,
  context_recall `0.5401 -> 0.5351`, p95 `0.135s -> 0.181s`;
- vector: metrics identical (`0.6352 / 0.5076 / 0.6557`), p95
  `0.261s -> 0.272s` (+0.011s).

The vector code path and metrics did not change, but the harness has no
repeated runs or variance estimate, so “noise” is not statistically proven;
the vector p95 change and the small hybrid recall decrease are left as an
owner decision, not hidden by a threshold change.

## Changed and new files

Committed in `1bbe356` (see `git show --stat 1bbe356`): the initial plan
implementation, including `docs/plan.md`, `docs/report.md`, new
`env_bootstrap.py`, `service/rag_limits.py`, `service/ui_guest.py`,
`service/ui_links.py`, and modified source/test/doc files.

Committed in `a2c10f9` (see `git show --stat a2c10f9`): the first verification
follow-up — restore old-schema handling, FTS idempotence, rebuild/collector
probes, malformed-source refusal, dispatcher-level busy test, sync/queue
cleanup, single env-file load, disclosure/docs corrections, and the corrected
report.

Current worktree modifications (uncommitted relative to `a2c10f9`):
`core/collect.py`, `docs/AlgDescription.md`, `docs/report.md`,
`service/rag_index.py`, `tests/test_bot_service.py`.

Runtime-only unstaged changes written by the live service: `backup/events/*`,
`backup/state/*`. They are not part of this work.

## Owner decisions and remaining risks

- **Restart required.** The live service is still running pre-plan code and
  `bot_service.db` is still unmigrated; the migration copy check proves the
  code path, but migrations apply only after a service restart.
- **Generated `outreach/plan.json`.** Still tracked and untouched; whether it
  should be ignored by git remains an owner decision.
- **Forum topics.** Still capped at the newest 500 messages; the older-message
  probe relies on Telegram's `GetReplies` offset behaviour and has unit tests
  but has not been checked live against Telegram.
- **Accepted trade-offs.** Sync edit/delete detection triggers a full paged
  rebuild; permanent reader-access failures retry at the bounded sync interval
  without a terminal disabled state; dialog memory is process-local and clears
  on restart/archive UID change/deletion; DB-cap pruning is owner-scoped and
  bounded per batch.
- **UI boundary.** Onboarding/menu/help/router composition and chat-add entry
  points remain in `service/ui.py` by design; Guest Mode, inline queries and
  link/invite handling live in dedicated modules.
