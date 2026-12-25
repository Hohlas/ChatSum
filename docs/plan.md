# ChatSum RAG verification fixes — implementation plan

Date: 2026-12-25.
Status: implementation plan for a separate agent.
This plan replaces the previous `docs/plan.md`. It lists only the defects found
during verification of commit `63e1c32`; it is not a new feature plan.

## Scope and ground rules

- Fix the findings below without changing RAG evaluation thresholds, the
  frozen benchmark dataset, `tools/rag_eval_build.py`, or its recorded hashes.
- Do not modify `docs/audit.md` unless the owner explicitly asks.
- Keep code, identifiers, comments, plan text and audit notes in English.
- User-facing texts must be updated in both Russian and English catalogs
  together, and `TERMS.txt`, `README.md`, `docs/AlgDescription.md` and
  `docs/backup.md` must match the implemented behavior.
- Load the `code` skill before editing code. Start each task with a failing
  test, then fix, then run the targeted group and the full suite:
  `./venv/bin/python -m pytest -q tests/test_bot_service.py`.
- Add every new top-level test group to `TEST_SEQUENCE` in
  `tests/test_bot_service.py`; keep the CLI test mode working.
- Database migrations must be idempotent for an existing `bot_service.db`.
  Never log message text, questions/answers, API keys or session strings.
- Do not add RAG tables to the CSV backup. Do not commit secrets, personal
  `backup/` snapshots or generated work files.
- Do not rewrite existing git history without explicit owner approval.
- Do not commit or push unless the owner explicitly asks. When preparing a
  commit, stage only files that belong to this plan.
- After every migration, test on a temporary copy of the real database and
  record any migration that cannot be tested on the copy.
- The live service must be restarted before migrations and behavior changes
  take effect; do not restart it as part of tests.

## Priority order

1. Task 1 — `has_summary` consistency and backup/restore integrity.
2. Task 2 — FTS prefix migration idempotence.
3. Task 3 — full rebuild cap correctness and pruning safety.
4. Task 4 — freshness sync and queue lifecycle fixes.
5. Task 5 — billing diagnostics and Task 1 test gaps.
6. Task 6 — configuration bootstrap single load and env-file order.
7. Task 7 — legal, help and documentation corrections.
8. Task 8 — remaining UI split boundary and `main` seam.
9. Task 9 — test quality and verification gaps.
10. Task 10 — repository hygiene and report truthfulness.

## Task 1 — `has_summary` consistency and backup/restore integrity

### Problems

- `service/backup.py::TABLE_COLUMNS["users"]` omits `has_summary`. Exporting
  and restoring a user who has summaries sets `has_summary=0` while
  `summaries` rows are restored; UI and runner then disagree.
- `service/db_chats.py::delete_chat` deletes `summaries` but leaves
  `users.has_summary=1`. After deleting a user's only summarized chat, the UI
  still treats the user as non-novice while `service/runner.py` sees
  `count_summaries_all(owner_id) == 0` and applies the first-summary cap.
- `service/ui_profile.py` uses `users.has_summary`; `service/runner.py:810`
  still uses `count_summaries_all(owner_id) == 0`. The two onboarding signals
  must have one owner and one update policy.
- `service/db_summaries.py::count_summaries_all` still has a stale docstring
  claiming `msg_used` grows only on summaries.

### Implementation

1. Choose `users.has_summary` as the single “has finished summary” signal:
   - add `has_summary` to `service/backup.py::TABLE_COLUMNS["users"]`;
   - add a DB helper (for example
     `Database.has_finished_summary(owner_id) -> bool`) that reads
     `users.has_summary` (or a shared derived helper) and use it from both
     `service/ui_profile.py` and `service/runner.py` instead of maintaining
     two independent rules;
   - keep `count_summaries_all` only for history/statistics, and update its
     docstring.
2. Maintain the flag at every mutation point:
   - `service/db_summaries.py::add_summary` already sets `has_summary=1`;
   - in `service/db_chats.py::delete_chat`, after deleting the summaries,
     recompute the owner's flag inside the same transaction:
     `has_summary = 1` iff at least one `summaries` row for that owner remains;
   - check `delete_user`, `delete_rag_owner` and any admin history-cleanup path
     for the same invariant; add tests for each path that deletes summaries.
3. Make backup restore correct for old and new snapshots:
   - after all state tables are restored in `service/backup.py::restore`,
     recompute `users.has_summary` from the restored `summaries` rows for
     every user (this covers old CSV files that do not have the column);
   - for exports, include `has_summary` in `users.csv`;
   - add a round-trip test with a user who has a summary: export -> restore ->
     `has_summary == 1` and UI/runner agree; also test restoring an old CSV
     that lacks `has_summary` (must be recomputed, not left at 0);
   - update `docs/backup.md` to mention `users.has_summary`.
4. Add regression tests for the onboarding flow:
   - archive question first, then first summary: both UI `is_novice` /
     `menu_minimal` and runner `first_summary` / `first_run_cap` agree;
   - delete the only summarized chat: both become novice/first-summary again;
   - restore from backup: both use the restored state;
   - keep the legacy plain-dict fallback in `ui_profile.py` only where old
     tests/callers need it, and document that real DB rows use `has_summary`.

### Tests / acceptance

- `test_rag_onboarding` covers UI and runner through the real helper/seam,
  not only pure `first_run_cap`.
- `test_backup` covers `has_summary` export, restore and old-CSV recomputation.
- No call site still uses `msg_used` to decide whether the user is a novice.
- Full suite green.

## Task 2 — FTS prefix migration idempotence and safe restore

### Problems

- `service/db.py::_migrate_rag_fts_prefix` and `service/backup.py::restore`
  check `"prefix=" in sql`, but `service/db_schema.py` writes
  `prefix = '2 3 4 5 6 7 8'` with spaces. SQLite stores the original DDL text,
  so the check is always false after a fresh create.
- Every `Database.connect()` and `backup.restore()` drops and recreates
  `rag_chunks_fts` and copies all `rag_chunks` into it. On a large database
  this is a full FTS rebuild on every start; `restore(force=False)` also
  mutates an existing database before refusing to overwrite it.

### Implementation

1. Add one pure DDL inspection helper (for example
   `core/rag/retrieval.py::fts_ddl_needs_prefix_migration(sql)` or a shared
   helper in `service/db_schema.py`) that parses the saved `sqlite_master.sql`
   with a regex such as `re.search(r"prefix\s*=\s*'2 3 4 5 6 7 8'", sql)`:
   - return false when the desired prefix index is already present;
   - return true for an old table with no `prefix`, and for a table with a
     different prefix declaration.
2. Use that helper in both `service/db.py::_migrate_rag_fts_prefix` and
   `service/backup.py::restore`; keep the drop/recreate/rebuild inside one
   transaction and preserve cleanup triggers.
3. In `backup.restore`, do not run schema/FTS migration against a non-empty
   target when `force=False`. Check `_is_empty` / refusal before any mutation
   of the target database, or run the whole restore in a transaction that is
   rolled back on refusal. Add a test that a refused restore leaves the target
   logically unchanged (rows, FTS matches and schema).
4. Add tests that prove idempotence rather than only checking the final DDL:
   - old table without prefix migrates and stays searchable;
   - second and third `Database.connect()` do not execute `DROP TABLE
     rag_chunks_fts` / `CREATE VIRTUAL TABLE` again (instrument the connection
     or expose a small testable decision helper);
   - fresh DB created with the new DDL does not trigger migration;
   - backup restore with an old FTS table migrates once and a subsequent
     `Database.connect()` does not rebuild it again.

### Tests / acceptance

- `test_rag_fts_prefix` and backup tests assert both searchability and the
  absence of repeated drop/recreate; existing FTS query tests stay green.
- No Python dependency changes; `tools/rag_eval_build.py` and frozen hashes
  stay untouched.

## Task 3 — Full rebuild cap correctness and pruning safety

### Problems

- `service/rag_index.py:325-331` slices a page with `normalized[:remaining]`.
  The collector returns each page sorted oldest-to-newest, so on the boundary
  page the oldest messages are kept and newer messages are dropped, while
  `last_message_id` advances to the newest raw id. The dropped messages can
  never be fetched by a later incremental run.
- `service/rag_index.py:341-346` sets `truncated=True` whenever
  `total_messages >= rebuild_cap`, even when the history has exactly the cap
  and nothing was dropped.
- `service/rag_index.py:298-302` passes `limit=page_limit` for a forum topic.
  With `BOT_RAG_MAX_INDEX_MESSAGES` configured below 500, the topic is cut
  below the documented newest-500 cap without a truncation note.
- `service/db_rag.py:291-295` selects chunks for
  `prune_rag_oldest_chunks` without restricting to the active generation.
  Pruning during a concurrent rebuild can delete staged chunks of the new
  generation; `_prune_rag_orphan_messages` also computes its minimum over all
  generations.
- `service/rag_queue.py:78-101` limits DB-cap pruning to 64 rounds of at most
  100 chunks. A large owner archive can remain above the cap while the
  warning claims the owner has no chunks left or only non-RAG data remains.

### Implementation

1. Fix the rebuild cap and truncation state:
   - when a page exceeds `remaining`, keep the newest messages of that page
     (for example `normalized[-remaining:]`) and record whether any rows were
     actually dropped;
   - set `truncated`/`truncation_reason` only when at least one message is
     excluded or a following older page exists; do not report truncation
     solely because `total_messages == rebuild_cap`;
   - after hitting the cap, either probe one older page to determine whether
     history remains or use an explicit `dropped_by_cap`/`has_older` flag;
     test both exact-cap and over-cap histories;
   - keep the cursor at the newest collected message id and ensure dropped
     older messages are not silently reclassified as “not indexed”.
2. Fix forum-topic rebuild semantics:
   - always call the topic collector with `limit=TOPIC_READ_LIMIT` (500),
     independent of `BOT_RAG_MAX_INDEX_MESSAGES`, or explicitly pass the
     topic cap separately from the page cap;
   - keep the existing newest-500 docs/help text; add a test with
     `BOT_RAG_MAX_INDEX_MESSAGES=100` proving a topic still reads up to 500
     messages and reports the cap only when actually truncated.
3. Restrict DB-cap pruning to active generations:
   - `prune_rag_oldest_chunks` must join `rag_chat_state` and delete only
     chunks whose `generation == active_generation` for the owner (or for the
     selected owner/chat); never delete chunks of an inactive/staged
     generation;
   - `_prune_rag_orphan_messages` must compute its message cutoff only from
     active-generation chunks (and avoid deleting messages needed by a staged
     rebuild);
   - add a test with an active generation 1 and staged generation 2 for the
     same owner/chat: pruning while the rebuild is staged leaves generation 2
     chunks/messages intact.
4. Fix DB-cap loop termination:
   - loop while `size > max_bytes` and the owner still has active chunks,
     pruning bounded batches (for example up to 100 chunks per batch) without
     the hard 64-iteration ceiling; protect against no-progress loops;
   - log the warning only when the owner has no chunks left or no further
     progress is possible; include remaining size and reason in the log;
   - test with a fake DB-size function / many chunks that pruning continues
     past the old 6400-chunk ceiling and stops cleanly when the owner is empty.
5. Add tests for rebuild cap boundary pages, exact-cap/no-truncation,
   over-cap truncation, retention cutoff, topic cap with a small page limit,
   and active-vs-staged pruning.

### Tests / acceptance

- Boundary cap test proves newest messages survive and older ones are the only
  ones omitted; exact cap does not set `truncated`.
- Topic rebuild with a small page limit still uses the 500-message topic cap.
- Two-owner/two-generation pruning test proves owner isolation and no deletion
  of staged generation data.
- Full suite green; no schema changes beyond existing RAG tables.

## Task 4 — Freshness sync and queue lifecycle fixes

### Problems

- `service/rag_sync.py:193-201` performs a full rebuild after an edit/delete
  but does not call `enforce_chat_limits` or `enforce_db_limit` afterwards,
  unlike the queue and admin UI paths.
- `service/rag_sync.py:168-177, 208-210` increments `checked` before a busy
  rebuild and leaves `last_sync_at` unchanged on `RagIndexBusy`. With the
  default `BOT_RAG_SYNC_CHATS_PER_PASS=1`, a busy oldest chat is selected on
  every pass and can permanently block all other due chats.
- `service/rag_sync.py:188-196` checks hashes without calling `pause()`;
  `service/rag_queue.py::stop` logs only `_pending/_current/_rerun`, so an
  in-flight sync pass or rebuild is reported as `current=0`.
- Before hash checks, sync does not verify reader membership; a non-member
  chat accumulates failures/backoff instead of being handled explicitly.
- `rag_message_hashes` compares every `rag_messages` row of a chat even for a
  forum topic; the topic-snapshot invariant is not enforced or tested.
- `retry_delay_seconds` computes `2 ** (failures - 1)` and can raise
  `OverflowError` after enough failures.

### Implementation

1. After a successful sync-triggered rebuild, call the same post-index limit
   functions as the queue/UI (`enforce_chat_limits`, `enforce_db_limit`).
   Avoid an import cycle by moving the shared limit helpers to a small module
   or importing them locally; test that both limits run on a sync rebuild.
2. Make busy handling non-blocking and bounded:
   - do not count `RagIndexBusy` against `checked`/`BOT_RAG_SYNC_CHATS_PER_PASS`;
   - do not stamp `last_sync_at` as a successful check, and do not increment
     `sync_failures`;
   - continue to the next due chat in the same pass; add a test with
     `chats_per_pass=1`, first chat busy, second chat due -> second is checked;
   - ensure repeated busy passes eventually inspect other due chats.
3. Apply the low-priority pause everywhere:
   - call `pause()` before each sync state and before each `get_messages`
     batch inside `_chat_hashes_fresh`; pass `pause` into that helper;
   - make `RagIndexQueue.stop()` also log the active sync/rebuild key from
     `runner_state.index_in_flight` (ids/counts only) so the log never claims
     there is no current work while a sync rebuild is cancelled.
4. Add reader/membership handling:
   - before hash fetching, resolve the chat/reader and check membership using
     the same indexer rules; skip or record a specific failure without an
     infinite retry loop for a chat the reader cannot access;
   - keep `RagIndexBusy` separate from permanent failures.
5. Enforce topic-snapshot hash comparison:
   - add an optional `topic_id` filter to `rag_message_hashes` (or compare
     only rows belonging to the stored topic snapshot);
   - pass the current chat/topic state from sync; add a mixed-row test.
6. Cap the retry backoff exponent (for example `min(failures - 1, 20)`) and
   add a large-failure test proving no `OverflowError`.
7. Add tests for all sync failure/busy/limit/pause/membership/topic paths.

### Tests / acceptance

- Busy first chat does not prevent checking the next due chat.
- Sync rebuild invokes both limit helpers.
- Pause is invoked during hash checks and rebuild; stop log includes active
  sync/rebuild work.
- Large failure count returns the bounded interval without exception.
- Existing sync tests remain green.

## Task 5 — Billing diagnostics and Task 1 test gaps

### Problems

- `service/rag_query.py:366` writes `diagnostics["billed_messages"] =
  len(sources)`, while charging uses
  `service/rag_billing.py::billable_messages(outcome.sources)`. The values
  normally match because `build_sources` deduplicates, but a malformed source
  with `(chat_id, message_id) = (0, 0)` is counted differently by the two
  paths.
- Task 1 acceptance tests are incomplete: `rag.busy` is tested by a direct
  handler call rather than router/dispatcher, no handler tests cover
  `blocked` without top-up, refusal/no-evidence/provider error with zero
  charge, `billing_failed` without footer, actual admin/`active` charges, or
  the real UI/runner first-summary cap. Updated limits/top-up texts are not
  tested.

### Implementation

1. Use one billing-count helper for the pre-answer required count, the actual
   charge, `diagnostics["billed_messages"]` and the footer count. Define what
   happens to malformed sources once and test it; do not count `len(sources)`
   and `billable_messages(sources)` independently.
2. Add handler/router tests with fake Message/FSM/DB:
   - a second message while the first question is running reaches the router
     and receives `rag.busy`; state is cleared in `finally`;
   - finite quota too low: zero model calls, `msg_used` unchanged, top-up
     keyboard present only when payments are enabled;
   - `blocked`: existing blocked text, never a top-up keyboard;
   - refused/refused_uncited/no_evidence/provider error: zero charge and no
     billed footer;
   - DB charge failure: answer delivered, `billing_failed` set, no billed
     footer;
   - admin and `active` users: actual `add_messages_used` called for an
     answered question.
3. Add an integration-level onboarding test that calls the real
   `_run_summary`/runner first-summary seam (or a faithful fake seam), not
   only `first_run_cap`, and asserts UI and runner agree after archive
   questions and after chat deletion.
4. Add assertions for updated `help.limits.text` / `limit.text` ru/en texts.

### Tests / acceptance

- All new handler/router tests pass without network or live Telegram.
- Billing count is consistent across pre-check, charge, diagnostics and footer.
- No behavior change for `tools/rag_eval.py` calls without billing callbacks.

## Task 6 — Configuration bootstrap single load and env-file order

### Problems

- `service/bootstrap.py::build_runtime` calls `main.new_core()` (which loads
  `MODEL_CONFIG.txt` via `load_model_config`) and then `main.validate_config()`
  opens the same file again when no `*_MODEL` variable is in the environment.
- `bot_service.py` now imports `main` and `service.*` before `build_runtime()`
  loads the env file. Module-level constants such as
  `service.config.CONFIG_FILE` (`CHATSUM_BOT_CONFIG`) and `main.ENV_FILE`
  (`CHATSUM_ENV_FILE`) are therefore captured before a value present only in
  `/etc/chatsum/chatsum.env` is loaded.

### Implementation

1. Make model configuration load once:
   - extend `main.validate_config` with an optional already-loaded core/model
     parameter (for example `core=None` or `loaded_model=...`), while keeping
     `validate_config(env=None, model_config_file=None)` compatible for tools
     and tests;
   - in `build_runtime`, build `core = main.new_core(model_config_file=...)`
     once and pass that core/loaded model into `validate_config`, so
     `MODEL_CONFIG.txt` is opened once in production-like env;
   - add a test that counts actual file opens (not only
     `load_model_config` calls) with an env lacking `GEMINI_MODEL`.
2. Fix env-file load order:
   - load the secrets/env file before importing `main` and `service.*` in
     `bot_service.py` (for example a tiny bootstrap loader imported/called
     before those imports, or restore an early `load_dotenv` call);
   - avoid import-time capture of overridable paths: resolve
     `CHATSUM_BOT_CONFIG` / `CHATSUM_ENV_FILE` lazily at call time or refresh
     after env loading, while preserving defaults and precedence;
   - add a subprocess or reload test with a temporary env file setting
     `CHATSUM_BOT_CONFIG` and verify `Config.from_env` sees it.
3. Keep `Config.from_env`, `main.new_core()` with no arguments and
   `main.load_env_config` as compatibility seams; do not merge `CoreConfig`
   and `Config`, do not change defaults or `BOT_CONFIG.txt` precedence.

### Tests / acceptance

- `test_config_bootstrap` proves one model-file read, one builder call, one
  validation report, and preserved compatibility seams.
- Env-file ordering test passes; no secret values are printed.
- Existing config/default/redaction/`/model` tests remain green.

## Task 7 — Legal, help and documentation corrections

### Problems

- `TERMS.txt:33` says raw texts are stored “в отдельной локальной базе”, but
  RAG tables are in the same `bot_service.db`; it also omits that recent
  dialog turns are sent to the chat-model provider.
- `help.rag.text` ru/en says indexing is an explicit action and only chosen
  chats enter the archive, and names a non-existent button
  “Индексировать для поиска”. Actual behavior creates/updates the archive
  automatically after a successful summary when RAG is enabled; the UI button
  is “Пересобрать архив”.
- `help.limits.text` and `limit.text` ru/en still describe charging only for
  a successful summary and do not mention the shared balance with archive
  questions.
- `docs/AlgDescription.md` still says `rag_chat_state` is explicit opt-in.
- `README.md` says the model receives only numbered fragments (ignoring
  dialog context), has a stale “206 groups” count, dead links to the deleted
  `docs/RAG_implementation_report (retrieval-only).md`, and does not mention
  `BOT_RAG_REBUILD_MAX_MESSAGES`.
- `docs/backup.md` omits `rag_rebuild_messages` from the excluded RAG table
  list and does not mention `users.has_summary`.
- `docs/chat_select.md` still calls `docs/plan.md` an empty placeholder.
- `rag.index_start` and `rag.index_reindex` use the same label, although the
  first is a first build and the second is a rebuild.

### Implementation

1. Correct `TERMS.txt` sections 2/3/7:
   - state that raw indexed texts live in the service's local database in
     dedicated RAG tables, isolated per owner, pruned by retention and
     excluded from CSV backup;
   - state that a question, retrieved fragments and bounded recent dialog
     turns are sent to the chat-model provider;
   - describe automatic archive creation when RAG is enabled (or accurately
     describe what the code does), without hard-coding a Stars rate.
2. Update ru/en help and UI strings:
   - `help.rag.text`: remove the explicit-opt-in claim; explain that when RAG
     is enabled a successful summary queues the chat archive automatically;
     keep the admin rebuild/delete explanation and newest-500 topic cap;
   - replace the non-existent button name with the actual label; make
     `rag.index_start` say “Индексировать” / “Index” and keep
     `rag.index_reindex` as “Пересобрать” / “Rebuild”;
   - update `help.limits.text`, `limit.text` and related top-up strings in
     both languages to mention the shared balance for summaries and archive
     answers.
3. Update `docs/AlgDescription.md` (automatic archive lifecycle, not explicit
   opt-in), `README.md` (dialog context, test count, cap name, links),
   `docs/backup.md` (RAG staging table, `has_summary`) and
   `docs/chat_select.md` (remove stale placeholder claim).
4. Resolve README links against the actual files in the tree; do not point to
   a deleted path. If a report was intentionally removed, remove the dead
   reference and explain it in the same change.
5. Add tests asserting the corrected wording in ru/en and `TERMS.txt` (no
   “отдельной локальной базе”, no “явное действие”, no stale “only summary”
   limit claim, provider transfer includes recent turns).

### Tests / acceptance

- Help/terms/docs tests pass; no user-facing claim contradicts the actual
  automatic archive lifecycle, storage location or shared billing balance.
- README has no dead links and the documented test count matches the suite.

## Task 8 — Remaining UI split boundary and `main` seam

### Problems

- `service/ui.py` still contains large cohesive handler groups: Guest Mode
  (~240 lines), inline queries (~105), link handling (~75), plus
  onboarding/menu/help. Task 10 required extracting all substantial groups or
  reporting with a reason which group is deliberately left; the report only
  listed the leftovers.
- `core/run_summary.py` imports `_emit`/`_emit_file` directly, so patching
  `main._emit`/`main._emit_file` does not affect calls through `run_summary`.

### Implementation

1. Either extract the remaining substantial groups or explicitly justify each
   retained group in `docs/report.md`/`docs/AlgDescription.md`:
   - preferred: move Guest Mode handlers to `service/ui_guest.py`, inline
     query handling into existing `service/ui_inline.py` (or a dedicated
     module), and link handling into a cohesive module;
   - keep onboarding/menu/help/router composition in `service/ui.py` only if
     documented as the intentional navigation boundary and its handlers stay
     thin;
   - use `register_*_handlers(router, ...)` with explicit dependencies, do not
     duplicate callback routes, preserve public names and `_ui_source` tests.
2. Fix the `main` seam:
   - route `_emit`/`_emit_file` through `_seam` in `core/run_summary.py` or
     provide forwarding hooks so existing `main.*` monkeypatches affect
     `run_summary` calls;
   - add a test patching `main._emit` and `main._emit_file` and verifying the
     patched callable is used.
3. Keep behavior identical; run the full suite after each extraction.

### Tests / acceptance

- Old public names and routes remain available; no duplicate callback routes.
- Any group left in `service/ui.py` has an explicit reason in the report.
- `main._emit`/`main._emit_file` seam test passes; full suite green.

## Task 9 — Test quality and verification gaps

### Problems

- `tests/test_bot_service.py:25243-25250` ends a prompt test with `or True`,
  so it always passes and checks neither `RAG_PROMPT.txt` nor
  `_DEFAULT_RAG_PROMPT`.
- Task 1 handler/router and admin/active charge coverage is missing (see
  Task 5).
- There is no test that the FTS migration is not rerun, no sync forum-topic
  test, no UI dialog-memory clear test for chat/user/topic deletion, and no
  rebuild cap boundary-page test.
- `docs/report.md` records a vector-branch p95 increase
  (`0.201 -> 0.216 s`), while Task 9 acceptance says p95 must not regress;
  this is a verification gap, not a reason to change thresholds.

### Implementation

1. Replace the vacuous prompt assertion with checks of the actual loaded
   `RAG_PROMPT.txt` and `_DEFAULT_RAG_PROMPT`: current-evidence citation
   requirement, previous-turns context-only wording, refusal when evidence is
   insufficient, and no stale claim that previous turns are evidence.
2. Add the regression tests specified in Tasks 1–8:
   - `has_summary` backup/restore and delete-chat agreement;
   - FTS migration no-rebuild on repeated connect/restore;
   - rebuild cap boundary/exact/over-cap, topic 500 cap, active-generation
     pruning;
   - sync busy/limits/pause/membership/topic/backoff;
   - dialog memory clearing and stale-UID isolation;
   - bootstrap one-file-read and env-file order;
   - UI/router billing and busy cases.
3. Re-run the Task 9 latency check with a fixed harness and record p95 for
   lexical/vector/hybrid before and after. If vector p95 still regresses
   beyond measurement noise, report it explicitly as an owner decision item
   rather than silently changing the acceptance threshold.
4. Keep the frozen benchmark helper `tools/rag_eval_build.py` and its output
   hash regression check untouched.

### Tests / acceptance

- No test contains a tautological assertion such as `or True`.
- Every new behavior has a failing test before the fix and a passing test
  after it.
- Full suite `./venv/bin/python -m pytest -q tests/test_bot_service.py` green;
  `py_compile` clean on all changed files.
- Latency/p95 result is recorded honestly; no thresholds or dataset changed.

## Task 10 — Repository hygiene and report truthfulness

### Problems

- `core/run_summary.py` has 107 lines with trailing whitespace; `git show
  --check 63e1c32` fails while `docs/report.md` says `git diff --check` was
  clean.
- Commit `63e1c32` includes files the report itself calls pre-existing and
  unrelated: personal `backup/*`, `outreach/plan.json`, full changes to
  `docs/plan.md`/`docs/audit.md`, and deletion of the old implementation
  report.
- `docs/report.md` says nothing was committed and that `docs/audit.md` only
  had whitespace cleanup, which does not match the commit contents.
- The live process is still running code from before the commit; migrations
  have not been applied to production.

### Implementation

1. Fix whitespace and verify checks over all changed files, including newly
   created files:
   - remove trailing whitespace from `core/run_summary.py` (and any new
     files added by this plan);
   - run `git diff --check` and, after staging or committing, `git show
     --check`; treat both as mandatory gates.
2. Prepare future commits with only implementation files:
   - do not stage `backup/*`, personal snapshots, generated
     `outreach/plan.json`, or owner-only edits to `docs/audit.md`;
   - decide with the owner whether generated `outreach/plan.json` should be
     ignored by git or kept tracked; do not silently delete user data;
   - do not rewrite commit `63e1c32` without explicit owner approval; if
     cleanup is requested, use a separate revert/cleanup commit and document
     it.
3. Correct `docs/report.md` (or replace it with an accurate report):
   - record actual test counts, warnings, `git show --check` status, changed
     files and deferred/owner-decision items;
   - remove claims that are not true after the fixes;
   - explicitly state that production migrations require a service restart.
4. Before handoff, run a fresh copy-of-production migration check and record
   the result; keep `/tmp/opencode` artifacts out of git.

### Tests / acceptance

- `git diff --check` and `git show --check` on the final commit are clean.
- Commit contains no unrelated backup/generated/owner files.
- Report matches the actual checks and files; full suite remains green.

## Execution order and handoff checklist

1. Task 2 (FTS migration) and Task 1 (`has_summary`) first — data integrity
   and startup cost.
2. Task 3 (rebuild/pruning) and Task 4 (sync/queue).
3. Task 5 (billing diagnostics/tests), Task 6 (bootstrap/env order).
4. Task 7 (texts/docs), Task 8 (UI split/seam).
5. Task 9 (test gaps/latency) and Task 10 (hygiene/report) last, before
   handoff.

Before handoff the implementing agent must:

- run `./venv/bin/python -m pytest -q tests/test_bot_service.py` and report the
  exact pass count and warnings;
- run `./venv/bin/python -m py_compile` on every changed/new Python file;
- run `git diff --check` and `git show --check` and report both;
- test migrations on a temporary copy of `bot_service.db` and confirm
  idempotence;
- list every changed file, every owner-decision item and every deferred edge;
- not commit or push unless the owner explicitly asks.
