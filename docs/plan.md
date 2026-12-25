# ChatSum RAG fixes and hardening plan

Date: 2026-12-24.
Status: implementation plan for a separate agent.
Owner decisions are recorded below; do not silently change them.

## Scope

This plan covers the follow-up fixes agreed after the RAG v1 review:

1. Meter archive questions in the existing message quota (sold via Telegram
   Stars) and explain the charge in the bot help.
2. Recover an interrupted `rag_chat_state.status = 'indexing'` on startup.
3. Make a full archive rebuild cover the available history, not only the last
   `BOT_RAG_MAX_INDEX_MESSAGES` messages.
4. Make RAG database-size pruning owner-scoped; do **not** redesign the
   per-owner archive into a shared archive.
5. Deferred for a separate project: RAG evaluation gates, benchmark question
   regeneration and independent judges (`docs/RAG_verification_report.md`).
   Do not change retrieval thresholds or benchmark data in this plan. A
   retrieval-only before/after diagnostic on the existing frozen dataset is
   allowed for Task 8 (see its acceptance), but it does not turn the deferred
   gates into a PASS and must not modify dataset/manifest hashes.
6. Add archive freshness reconciliation for Telegram edits/deletes and add
   bounded per-chat conversation memory.
7. Coalesce repeated queue enqueues while a chat is already being processed,
   without losing new messages.
8. Improve Russian FTS matching without adding a new dependency (FTS prefix
   index/query).
9. Remove the per-row Python vector scan overhead while keeping an exact
   cosine ranking; no ANN dependency.
10. Split the remaining monoliths (`main.py`, `service/ui.py`,
    `service/outreach.py`) by responsibility, preserving public imports.
11. Remove duplicate configuration parsing/validation by introducing one
    bootstrap and one shared parser layer; keep `CoreConfig` and `Config` as
    two layer views because the core and service have different lifecycles.
12. Set and test an explicit SQLite `busy_timeout` (the current implicit
    default is 5000 ms, see Task 12).

Out of scope: changing `BOT_RAG_ENABLED`, `BOT_RAG_ADMIN_ONLY`, retrieval
quality knobs (`BOT_RAG_FINAL_CHUNKS`, `BOT_RAG_CONTEXT_WINDOW`, embedding
model), the synthetic benchmark, or any production secrets.

## Data model clarification for Task 4

The archive is **not** shared between users today:

- `chats` is unique by `(owner_id, chat_id)`.
- `rag_chat_state` is keyed by `(owner_id, chat_id)`.
- `rag_messages` and `rag_chunks` carry `owner_id` and `chat_id`; user-facing
  RAG reads/writes are scoped by `owner_id`. The intentional exceptions today
  are the global disk helpers (`count_rag_chunks`,
  `prune_rag_oldest_chunks`) — Task 4 changes the deletion helper — and the
  date-based retention sweep (`prune_all_rag_archives`), which intentionally
  applies the configured retention period to every owner.
- `memberships` is shared per reader account, not per owner, but it stores
  only membership records; it is not the message archive.

If two owners add the same Telegram chat, each owner gets a separate snapshot,
separate filters and separate retention. Sharing would require a permission
and filter redesign, not a local fix. Task 4 therefore only changes pruning:
one owner's indexing must never delete another owner's archive.

## Ground rules for the implementing agent

- Load `code` skill before editing. Start each task with tests, using the
  existing `./venv/bin/python -m pytest -q tests/test_bot_service.py` runner.
- Keep one change per task; do not mix a refactor with a behavior change.
- Run the targeted group while iterating and the full suite before handoff:
  `./venv/bin/python -m pytest -q tests/test_bot_service.py` (currently 206
  passed, 3 existing Pydantic warnings).
- Add checks to `tests/test_bot_service.py`; new top-level test functions must
  be added to `TEST_SEQUENCE` near the bottom of that file. Keep the CLI mode
  (`./venv/bin/python tests/test_bot_service.py ...`) working.
- Database migrations must be idempotent for an existing `bot_service.db`.
- Never log message text, questions/answers, keys or session strings. Keep
  raw RAG data out of git and out of CSV backups as it is today.
- Keep secrets only in the environment/secrets file. Do not commit keys.
- Update the Russian and English i18n catalogs together. User-facing strings
  must not hard-code a Stars rate if the rate is configurable.
- Do not change source files outside the task's listed files without noting
  why in the task summary.

## Task 1 — Meter archive questions in messages and update help

### Normative billing rules

- The existing currency remains **messages** (`users.msg_limit`,
  `users.msg_used`); Stars packages and `BOT_MESSAGES_PER_STAR` do not change.
- One archive question is billed for the number of **unique evidence messages
  included in the answer-model request** after retrieval, dedupe and
  `BOT_RAG_MAX_CONTEXT_CHARS` capping (`len(outcome.sources)` before the LLM
  call). This is the cost-driving context, not the usually smaller cited list.
- Preserve the full `quota.access_verdict` decision: the billing decision
  record carries `allowed` and `reason` (`'' | no_quota | blocked`). A
  `blocked` user is refused with the existing blocked message and **never**
  gets a top-up button; only `no_quota` on a finite quota gets top-up. A
  finite-quota user (`messages_left is not None`, `reason == 'no_quota'` or
  `messages_left < required_messages`) must have at least `required_messages`
  left before the model call. If not, do not call the model; return a clear
  `no_quota` result with `required_messages` and `remaining_messages`.
- The top-up keyboard is attached only when `cfg.payments_enabled` is true
  (`runner_ui._quota_topup_kb` already returns `None` when sales are
  disabled); tests cover both payment states.
- Charge only when the final status is `answered` (a grounded answer with at
  least one valid citation is delivered). Do not charge for `no_evidence`,
  `no_quota`, `blocked`, `error`, provider errors, `refused`, or
  `refused_uncited`.
- Record the charge with `db.add_messages_used(owner_id, charged)` for every
  `answered` outcome, **including admins and `active` plans**, matching
  `service/runner.py` summary accounting: `unlimited` means the pre-check
  never blocks them, not that `msg_used` stays untouched. Keep provider token
  accounting in `token_usage` with `runs=0` as today.
- `charge_answered` returns a success/failure result. Set
  `diagnostics["billed_messages"]` only after a successful DB write; on a DB
  failure log it, keep the delivered answer, set `billing_failed` (and do not
  show a “billed” footer). Tests cover admin, active, limited and DB failure.
- Allow one archive question in flight per user; reject a concurrent question
  with a localized busy message instead of risking a double question/charge.

### Onboarding side effect to fix

`users.msg_used` currently doubles as “has this guest seen a summary?” in
`service/ui_profile.py::is_novice` and `menu_minimal` (both check
`msg_used == 0`), and `service/ui_summary.py` passes `is_novice(...)` as the
first-summary flag, while `service/runner.py` uses
`db.count_summaries_all(owner_id) == 0`. Charging archive questions into the
same `msg_used` would make a guest who asks an archive question before a
summary stop being a novice in the UI while the runner still treats the first
summary as first. Fix this in Task 1:

- Add an explicit “has finished summary” signal (prefer
  `count_summaries_all(owner_id) > 0`, or a `has_summary` field/derived helper)
  and use it in `is_novice`, `menu_minimal`, and every `first_summary` /
  `first_run_cap` call site; keep admin behavior unchanged. The docstrings of
  `is_novice`/`menu_minimal` must stop claiming `msg_used` grows only on
  summaries.
- Tests: “archive question first, then first summary” preserves novice menu,
  applies `BOT_FIRST_SUMMARY_MESSAGES` in both UI and runner, and charges the
  archive question and summary independently.

### Implementation

1. Add a pure helper in `service/rag_billing.py` (new module):
   - `billable_messages(sources) -> int`: number of unique evidence messages;
   - a small decision record carrying `allowed`, `reason`, `required`,
     `remaining`;
   - `check_quota(db, cfg, owner_id, required)` using
     `quota.access_verdict(await db.get_user(owner_id), cfg.is_admin(owner_id))`;
     return `blocked` separately from `no_quota`;
   - `charge_answered(db, owner_id, outcome) -> bool` (or equivalent),
     returning whether `add_messages_used` succeeded and logging failures
     without losing a delivered answer.
2. In `service/rag_query.py::ask_archive`, add optional injectable billing
   callbacks (default `None`) so `tools/rag_eval.py` and retrieval-only calls
   remain unchanged:
   - call the pre-answer check after `sources` are built and before
     `build_request_messages` / the model call;
   - on denial, return `AskOutcome(True, "no_quota", answer="", sources=[],
     diagnostics={...required_messages, remaining_messages, reason...},
     coverage=coverage)` (or a distinct `blocked` status if the UI needs it)
     without invoking the model; preserve `reason` for blocked users;
   - after validation, when `status == "answered"`, invoke the charge callback;
     set `diagnostics["billed_messages"] = len(sources)` only when the charge
     callback reports success, otherwise set `diagnostics["billing_failed"]`;
   - update the `AskOutcome` status comment and ensure `render_answer_html`
     never renders quotes for `no_quota`/`blocked`.
3. In `service/ui_rag.py::on_rag_question`:
   - fix the state transition so `rag.busy` is reachable: check/insert the
     per-user in-flight key in `UiState.rag_in_flight` **before** clearing
     `RagUI.waiting_question`; if busy, send `rag.busy` and leave the waiting
     state intact. For the accepted question keep the FSM state until the
     answer/refusal is sent and clear the state and in-flight key in
     `finally` (so a second message while the first is running is still routed
     to this handler and gets `rag.busy`). Test through the router/dispatcher
     or an equivalent state-transition test, not only a direct handler call.
   - on `no_quota`, send a localized message with
     `rag.quota_needed(required, left)` and the existing quota top-up keyboard
     only when `cfg.payments_enabled`; on `blocked`, send the existing blocked
     text with no top-up keyboard;
   - for a successfully charged answer, append a short localized footer such
     as `Списано сообщений: N` / `Billed messages: N` when
     `diagnostics["billed_messages"] > 0`; no footer when
     `billing_failed` or not charged.
4. Update help and legal/user texts, including corrections for stale UI/access
   wording found in the current catalogs (`service/i18n.py` currently says
   the button is in the main menu, describes a chat/period filter, and says
   administrator-only, while the actual UI is per-chat with no filter screen
   and `BOT_CONFIG.txt` has `BOT_RAG_ADMIN_ONLY=0`):
   - `service/i18n.py`, ru and en: `help.rag.text`, `rag.ask_prompt`,
     `rag.index_disclosure`, `rag.quota_needed`, `rag.busy`, `rag.billed`,
     and the limits/top-up wording. State that the question button lives in
     the chat menu, there is no separate chat/period filter screen, and
     access follows the actual enabled/admin-only settings (do not hard-code
     “administrator only” if the tracked config is open). Remove unused
     `rag.choose_*`/period strings if no filter flow remains. Explain:
     - the same message balance is used for summaries and archive questions;
     - a successful answer spends the evidence messages passed to the model
       (usually tens of messages, even when only 1–2 citations are shown);
     - no charge when no model answer is delivered;
     - the bot checks the balance before calling the model and offers top-up
       with the missing number only when payments are enabled.
   - `TERMS.txt` sections 2/3 and **section 7**: describe archive answers as
     part of the paid service and the message-based charge; replace the
     false “Тексты ваших сообщений бот не хранит.” with a disclosure that the
     RAG archive stores raw indexed message texts locally, keeps them with
     retention/pruning and per-owner isolation, excludes them from the CSV
     backup, and sends the question and retrieved fragments to the chat-model
     provider; do not hard-code a Stars rate. Add a test/checklist item that
     the privacy wording matches the enabled RAG behavior.
   - Update `README.md` and `docs/AlgDescription.md` RAG sections:
     `docs/AlgDescription.md` default/access statements must match the tracked
     config or say “default in code vs tracked setting”; `README.md` has no
     “never spend quota” sentence — its actual stale claims are the
     edits/deletes and no-dialog-memory limitations (covered by Tasks 6A/6B);
     update the billing/access descriptions where present rather than citing
     a non-existent line.
5. Do not change billing of summaries, Stars packages, share refunds or
   `tools/rag_eval.py` behavior.

### Tests / acceptance

- Pure tests: unique-source count; finite quota enough/not enough; admin and
  `active` unlimited; `blocked` reason preserved and no top-up; charge only on
  `answered`; refusal/error/`no_evidence` charge zero; DB charge failure
  leaves `billed_messages` unset and `billing_failed` set.
- Handler-level test with fake `Message`/`FSM`/DB (and router/state test):
  insufficient quota makes zero model calls, changes no `msg_used`, sends the
  top-up keyboard (or no keyboard when payments disabled); an answered
  question adds exactly `len(sources)` to `msg_used`; provider error/refusal
  adds zero; a second message while the first is running reaches `rag.busy`
  and state is cleared in `finally`.
- Onboarding test: archive question first, then first summary (UI and runner
  agree on `first_summary` and cap).
- i18n/terms tests: both languages contain the charge explanation and correct
  per-chat/no-filter UI description; no stale “questions do not spend the
  message quota” claim; `TERMS.txt` section 7 discloses local RAG storage and
  provider transfer.
- Eval regression: `tools/rag_eval.py` calls `ask_archive` without billing
  callbacks and produces the same statuses/metrics.
- Full suite green.

## Task 2 — Recover interrupted RAG indexing on startup

### Implementation

1. Add `Database.recover_interrupted_rag_indexing()` (in `service/db_rag.py`):
   - find `rag_chat_state` rows with `status = 'indexing'`;
   - for each, delete staged chunks/FTS rows and any staged rebuild-message
     rows whose generation is not the row's `active_generation` (if
     `active_generation IS NULL`, delete all chunks/FTS/staging rows of that
     owner/chat); preserve the active generation's chunks and `rag_messages`
     so the old snapshot stays readable;
   - set `status = 'failed'`, `last_error = 'interrupted by service restart'`
     and commit per row or in one transaction;
   - return the number of recovered rows; calling it twice is a no-op.
2. Call it in `bot_service.py` immediately after `Database(...).connect()`
   and before starting the RAG queue, UI or polling. Log the recovered count
   with `ev(...)`; do not include chat text.
3. Keep `run_index_job`'s normal success/failure paths unchanged. A recovered
   chat can be retried by the next summary's incremental job or by the admin
   rebuild button; `rag_chat_state.active_generation` remains usable meanwhile.
   Recovery only handles interrupted `indexing` jobs; it does not recover
   in-memory queue entries (see Task 7 shutdown policy).

### Tests / acceptance

- Create an in-memory DB with one `indexing` row that has active gen 1 and
  staged gen 2 chunks + FTS rows: after recovery status is `failed`, error is
  set, gen 1 chunks remain readable, gen 2 chunks/FTS are gone.
- Create an `indexing` row with no active generation: staged chunks are
  removed, status becomes `failed`, no crash.
- Rows with `idle`/`failed` are untouched; second recovery returns 0.
- Add a startup wiring check or unit seam proving `bot_service.py` calls
  recovery before queue start.

## Task 3 — Full rebuild covers available history

### Problem and chosen semantics

`run_index_job(reindex=True)` currently calls the collector once with
`limit=BOT_RAG_MAX_INDEX_MESSAGES` and newest-first ordering, so a "full"
rebuild indexes only the newest 2000 messages and replaces the old generation.
Fix it with paged newest-first collection while keeping atomic generation swap.

- `BOT_RAG_MAX_INDEX_MESSAGES` becomes the **page/batch ceiling**, not the
  total rebuild ceiling. Keep its current value (2000) and update its comment
  in `BOT_CONFIG.txt`.
- Add `BOT_RAG_REBUILD_MAX_MESSAGES` (default `0` = no total cap) to
  `SERVICE_SETTING_KEYS`, `service/config.py`, `BOT_CONFIG.txt` and docs. A
  non-zero value is a safety ceiling; hitting it must be reported, never
  silent.
- Full rebuild respects `BOT_RAG_RETENTION_DAYS` (when non-zero, stop before
  messages older than the cutoff) and the existing per-chat chunk/DB limits.
- **Forum topics remain capped at the newest `TOPIC_READ_LIMIT` (500) messages
  in this task.** Telethon/Telegram `messages.getReplies` pagination is
  explicitly different from the chat feed (`core/collect.py` comments measure
  a negative `add_offset` returning an empty page); no live API verification
  is available here, so do not assume `max_id` can page older topic messages.
  Keep the existing help/docs statement “topic is capped at the newest 500”.
  Extending topic coverage beyond 500 requires a separate live-verified
  change, not a guess in this task.
- Rebuild staging must not keep the whole snapshot in memory: page rows are
  written to a new generation-scoped staging table
  (`rag_rebuild_messages`, PK `(owner_id, chat_id, generation, message_id)`,
  same normalized columns as `rag_messages`, not in CSV backup) as pages
  arrive; chunks/vectors still go into the new generation; `swap_rag_generation`
  moves the staging rows into `rag_messages` and deletes old generation data in
  one transaction, then removes staged rows. Failure/recovery discards the new
  generation's staging rows. This bounds peak memory to a page + batch.

### Implementation

1. Extend `core/collect.py::collect_archive_messages` with an optional
   `max_id` upper bound (exclusive) for the normal chat feed (pass through to
   Telethon `iter_messages`), leaving default behavior identical for summaries
   and existing tests. For forum topics keep the existing bounded
   `forum_topic_messages(..., limit=TOPIC_READ_LIMIT)` read; if a paged loop
   calls it again with `max_id`, it returns no more pages unless a future
   live-verified change replaces it. Expose the existing
   `_archive_text`/normalization as one public helper (e.g.
   `archive_message_text`) reused by Task 6A; do not create a second
   normalization path.
2. Add `rag_rebuild_messages` to the schema with an idempotent migration and
   cleanup triggers (chat delete/topic change delete it with the other RAG
   tables). Add DB methods to append a page, discard a generation (including
   staging rows), and let `swap_rag_generation` copy staging rows into
   `rag_messages` atomically; preserve the existing `messages=` keyword for
   callers/tests that supply an in-memory snapshot, but the rebuild path uses
   staging.
3. In `service/rag_index.py::run_index_job` rebuild branch:
   - page newest-first with `max_id` starting at `None`, `limit=page_limit`,
     `days=cfg.rag_retention_days or None`; forum-topic chats use the single
     bounded newest-500 read;
   - normalize each page with the existing excluded-user filter and write it
     to staging; stop when a page is empty/shorter than the requested page,
     when the retention cutoff is reached, or when `rag_rebuild_max_messages`
     is hit;
   - chunk/embed in existing `rag_index_batch_size` batches and store chunks
     in the new generation exactly as now;
   - cover duplicate message ids on page boundaries with upsert/ignore and
     guard against a non-advancing `max_id` cursor;
   - preserve atomic behavior: old active generation remains readable during
     the build; any failure calls `discard_rag_generation` (chunks + staging)
     and leaves old state untouched with `status='failed'`;
   - report `pages`, `truncated`, `truncation_reason` in
     `IndexOutcome.as_dict()` and a UI note when a configured cap was reached;
   - define the progress contract explicitly instead of unspecified
     “meaningful” updates: `_notify_progress` payload gains
     `phase: "collect" | "index"`, `pages`, and keeps `done`, `total`,
     `messages`, `chunks`; during collection `total=None`,
     `done=pages_done`, `messages=collected_so_far`, `chunks=0`; during
     indexing use the existing batch `done/total` semantics. Update the UI
     callback in `service/ui_rag.py` to choose `rag.index_progress_collect`
     when `phase == "collect"` (new ru/en key, e.g.
     `"Индексация: собрано сообщений {messages}, страниц {pages}…"`) and
     keep `rag.index_progress` for index batches; add
     `rag.index_truncated` (ru/en, with the cap/reason wording) and render
     tests for both payload shapes.
4. Centralize post-rebuild limits: both admin UI rebuild and queue rebuild
   call retention/per-chat cap enforcement after success (currently the queue
   does it but the UI path does not). Keep `BOT_RAG_MAX_CHUNKS_PER_CHAT`
   behavior; if it trims a full rebuild, surface coverage/cap in the UI note.
5. Update help (`help.rag.text`), `README.md` and `docs/AlgDescription.md`:
   rebuild covers available history for normal chats within retention and
   caps; mention the configurable safety cap; keep the documented forum-topic
   newest-500 cap; remove any misleading “newest 2000 only” wording.

### Tests / acceptance

- Fake collector supports `max_id` and returns 3 pages of messages: rebuild
  indexes all pages, order is chronological, old active generation stays
  readable until swap, final active generation has all messages/chunks, and
  staging rows are removed after swap.
- Page failure on page 2 discards the new generation (chunks, FTS and staging
  rows), leaves active gen 1 and `status='failed'`, and a retry succeeds.
- A large multi-page fixture proves only a page/batch, not the whole snapshot,
  is held in memory at once (fake embedder/collector instrumentation).
- `rag_rebuild_max_messages` stops at the cap and marks outcome truncated;
  `rag_retention_days` stops collection at the cutoff.
- Forum-topic rebuild test proves the existing newest-500 cap and help/doc
  text stay consistent; no unverified topic pagination is promised.
- Progress payload and i18n rendering test for collect and index phases plus
  truncated note; incremental mode still reads only from `last_message_id` and
  remains unchanged.

## Task 4 — Owner-scoped pruning

### Implementation

1. Change `service/db_rag.py::prune_rag_oldest_chunks` to require an
   `owner_id` scope (keyword parameter; or keep a private helper for tests
   only). Select only that owner's chunks ordered by `sent_to, id`; clean up
   orphan `rag_messages` only for affected `(owner_id, chat_id)` pairs.
   Never delete another owner's chunks in this path.
2. Replace `service/rag_queue.py::_enforce_db_limit` with an explicit
   owner-scoped design:
   - signature `_enforce_db_limit(owner_id)` — remove the unused `chat_id`
     argument; logging may include the current chat separately;
   - remove the startup call that has no owner. At worker startup only log/alert
     if the DB is above `BOT_RAG_DB_MAX_MB`; do not delete anything without an
     owner context;
   - after an owner's indexing work, loop in small bounded batches while the
     DB file is above the cap: select/prune the oldest chunks of **that owner
     only**, using that owner's chunk count (not the global
     `count_rag_chunks()` drop formula), then recompute file size; stop when
     the owner has no chunks or the size is under the cap; avoid deleting more
     of the owner's archive than the estimated excess requires;
   - if still over after this owner's chunks are exhausted, log a clear
     warning (and optionally an ops alert with cooldown) and stop; do **not**
     touch other owners or non-RAG tables;
   - keep retention pruning (`prune_all_rag_archives(cutoff)`) date-based and
     global by policy, because it applies the configured retention equally to
     every archive; do not use it as disk-pressure eviction.
3. Add/clarify comments and docs that archives are isolated per owner (see
   the data-model clarification above) and that `BOT_RAG_DB_MAX_MB` is a
   global safety cap, not a cross-owner deletion license. Note that the
   DB-limit path calls `VACUUM`, which rewrites the SQLite file, so tests
   assert logical rows/content, never file bytes.

### Tests / acceptance

- Two owners have chunks; triggering the size cap while processing owner B
  removes only B's oldest chunks in bounded batches; A's chunks, messages and
  FTS matches are logically unchanged (row counts, ids, texts, hashes/FTS
  queries), even though `VACUUM` may rewrite the file.
- Worker startup with an over-cap DB deletes no chunks and logs the warning.
- If B has no chunks while the DB is over cap, no deletion occurs and a
  warning is logged; processing another chat never evicts A.
- Drop estimation uses the current owner's chunk count, not the global count.
  Retention cutoff still removes old chunks for both owners.
- Existing chat cap `prune_rag_chat_max_chunks` remains owner/chat scoped.

## Task 6A — Archive freshness for edits and deletes

Implement pull-based eventual reconciliation; no live Telethon event hooks
are required in this task. Document that it is periodic, not immediate, and
that the admin rebuild button gives an immediate fresh snapshot.

### Implementation

1. Add idempotent columns via migration in `Database.connect` (check
   `PRAGMA table_info` before `ALTER TABLE`):
   - `rag_chat_state.last_sync_at TEXT` — last successful check/attempt
     completion or attempt timestamp as defined below;
   - `rag_chat_state.sync_failures INTEGER NOT NULL DEFAULT 0`;
   - `rag_chat_state.last_sync_error TEXT` (optional but useful for ops/UI,
     never contains message text).
   Do not add RAG tables to CSV backup.
2. Add config keys to `SERVICE_SETTING_KEYS`, `Config`, `BOT_CONFIG.txt`:
   - `BOT_RAG_SYNC_INTERVAL_HOURS=24` (`0` disables periodic checks);
   - `BOT_RAG_SYNC_BATCH_MESSAGES=100` (Telegram `get_messages(ids=...)`
     batch size);
   - optionally `BOT_RAG_SYNC_CHATS_PER_PASS=1` to bound reader work.
3. Define the due/retry policy explicitly:
   - eligible rows: `enabled = 1`, `active_generation IS NOT NULL`, and
     `status IN ('idle', 'failed')`; skip `status = 'indexing'` and stale
     embedding profiles;
   - initial/NULL policy: migration backfills `last_sync_at` from
     `last_indexed_at` where available; the due predicate treats
     `COALESCE(last_sync_at, last_indexed_at)` as the last check and, if both
     are NULL, due immediately (rare; documented). New/rebuilt/incrementally
     updated archives stamp `last_sync_at` with the successful index time so
     rollout does not trigger every archive on the first pass;
   - failure backoff: on a check/rebuild failure increment `sync_failures`,
     set `last_sync_error`, stamp `last_sync_at` as the attempt time, and
     retry no sooner than `min(interval, 15 minutes * 2^(failures-1))`; on a
     successful no-change check or successful rebuild reset `sync_failures=0`,
     clear `last_sync_error`, and stamp the success time. `RagIndexBusy` is
     treated as “retry next pass” without incrementing the permanent failure
     count (or with the same bounded backoff; specify and test one policy).
4. New `service/rag_sync.py` (pure decision helpers + I/O orchestration):
   - select due chats using the indexer's reader/pin/membership rules;
   - load stored `(message_id, content_hash)` pairs for the owner/chat and
     fetch the same ids from Telethon in batches (`get_messages(chat_id,
     ids=...)`); missing message or a changed text hash means stale;
   - **hash normalization is single-source:** expose/reuse the existing
     collector text extraction (`core/collect.py::_archive_text`, exposed as
     the public helper from Task 3) and `core/rag/chunking.py::message_content_hash`;
     do not hash raw `message.text` differently. Add a round-trip test that an
     unchanged message produces the identical stored hash and triggers no
     rebuild;
   - if nothing changed, update sync state and move on;
   - if anything changed, request a full rebuild via the existing
     `run_index_job(reindex=True)` (new Task 3 paged/staged rebuild) under the
     same reader/index locks; on success stamp state; on `RagIndexBusy` retry
     next pass; on failure apply the retry policy above;
   - never log or persist message text; compare hashes only; handle
     FloodWait/errors through the existing reader error policy;
   - for forum topics compare only messages belonging to the topic snapshot;
     keep the existing newest-500 topic cap visible in UI/help;
   - record the accepted cost/risk: every detected edit/delete triggers a
     full paged rebuild (correct and atomic, but expensive on large archives);
     targeted chunk updates are a later optimization.
5. Integrate with `RagIndexQueue` as a low-priority pass (after pending
   incremental work, paused while summaries are in flight), or a separate
   started task in `bot_service.py` sharing `runner_state.index_in_flight`
   and reader locks. Update `get_messages` fake seams for tests.
6. Update `help.rag.text` ru/en, `docs/AlgDescription.md` and `README.md`:
   edits/deletes are picked up by a periodic hash check; before the next
   check the snapshot can be stale; reindex now for an immediate refresh.
   Correct the actual stale README limitation lines (edits/deletes and no
   dialog memory) and remove the old “edits and deletes are not tracked”
   wording once implemented.

### Tests / acceptance

- Unchanged chat: one fake `get_messages` check, no rebuild, sync state
  updated, stored hash built through the same normalization path matches.
- Edited message or missing/deleted message: rebuild is requested and after
  it the archive contains the new text / no deleted message; hashes checked
  without logging text; a fake mismatch round-trip catches raw-vs-normalized
  hashing bugs.
- NULL/backfill policy: existing row with `last_indexed_at` waits one
  interval; NULL/NULL is due immediately; failed sync applies bounded backoff
  and resets on success; `indexing` rows are skipped; disabled/empty/stale
  profiles are skipped; `interval_hours=0` disables the pass; busy reader
  retries later.
- Full-rebuild cost path is covered by a fake failure test (old archive stays
  readable, status/error recorded, retry later works).

## Task 6B — Bounded conversation memory

### Scope and privacy

Keep a small in-memory conversation history (no new disk table, no raw
question/answer persistence across restarts), bounded by turns and TTL.
This matches the existing `MemoryStorage` UI lifecycle and avoids storing
questions in backups. Previous turns are context only; every factual claim
in the new answer must still be supported by fresh retrieved sources.

### Implementation

1. Add `rag_chat_state.archive_uid TEXT` by an idempotent migration: a new
   random/unique token generated whenever the archive is created/recreated,
   fully rebuilt, or its chat topic changes/clears. The row is deleted on
   archive/chat/user deletion; a subsequent recreation gets a new UID. The
   dialog store key includes `(owner_id, chat_id, archive_uid)` and is
   validated against current DB state on every question, so stale history is
   ignored after chat deletion, topic change/clear, user deletion, archive
   recreation or full rebuild even if the in-memory entry has not expired.
   Map explicit DB/UI invalidation points as well: UI archive delete,
   `delete_chat`, `delete_user`, `delete_rag_owner`, topic update trigger
   path, full rebuild. An incremental refresh keeps the same UID and keeps
   history (documented).
2. Add `service/rag_dialog.py` with a small injectable `RagDialogStore`:
   - bounded per-key deque of last `N` turns (`question`, `answer`,
     `created_at`), TTL e.g. 30 minutes, max entries bounded to avoid
     unbounded memory; injectable clock for tests;
   - `get(key, now)`, `append(key, question, answer, now)`, `clear(key)`,
     `clear_owner(owner_id)` / `clear_chat(owner, chat)` helpers;
   - optional config keys `BOT_RAG_DIALOG_TURNS=5`,
     `BOT_RAG_DIALOG_TTL_MIN=30` (0 turns disables memory).
3. Extend `service/rag_query.py::ask_archive` with optional
   `conversation=None` and `search_query=None` arguments:
   - use `search_query` (built from the current question plus recent user
     questions, length-capped) for retrieval; keep the displayed question
     unchanged;
   - pass `conversation` into `core/rag/answer.py::build_request_messages`.
     **Citation format is explicit:** current sources alone are numbered
     `S1..Sn`; before passing prior answers as history, strip all `[S#]`
     markers from them (for example, `правило [S1]` becomes `правило`) or
     relabel them with a form that cannot be parsed as a current citation;
     choose stripping and state it in the prompt. Prior answers are marked as
     conversation context, not evidence. Validation only accepts current
     `[S#]` markers.
   - keep default arguments unchanged for eval/tools.
4. Update `RAG_PROMPT.txt` and `_DEFAULT_RAG_PROMPT`/prompt tests: allow
   follow-ups using conversation context, require citations only from current
   evidence, refuse when current evidence is insufficient; update restart
   loading expectations if the prompt text changes.
5. In `ui_rag.py`, obtain/inject the dialog store via `UiState` (constructed
   in `service/ui.py`/`bot_service.py`), load history for the selected chat
   and current `archive_uid`, build `search_query`, pass it to
   `ask_archive`, append only `answered` turns, and clear/invalidate history
   in the paths defined above; config `BOT_RAG_DIALOG_TURNS=0` disables it.
   Keep archive questions' billing count based on fresh sources.
6. Update help texts ru/en and docs: bot remembers the last N questions in
   the current chat for TTL minutes; context is sent to the provider with the
   new question; restart/new archive/topic change/delete clears it; mention
   the per-chat UI and remove “no dialog memory”.

### Tests / acceptance

- Store tests: TTL expiry, max turns, owner/chat/UID isolation, clear,
  disabled; archive UID change ignores old history.
- Prompt build test: previous turns appear without `[S#]` markers (or with
  unambiguous non-current labels), current sources remain S1..Sn, prompt says
  previous turns are not evidence; a prior answer containing `[S1]` plus a new
  source S1 cannot be confused with a current citation.
- `ask_archive` uses the merged search query for embedding/retrieval but
  returns/validates citations only from current sources; default calls are
  unchanged.
- Invalidation tests: UI archive delete, chat delete, topic change/clear,
  user delete and full rebuild make old history unusable; incremental refresh
  keeps it; config disable ignores it.

## Task 7 — Queue coalescing during an active job

### Implementation

1. In `service/rag_queue.py::RagIndexQueue`:
   - keep `_pending_set` for waiting jobs; add `_rerun` set for keys whose
     `enqueue` arrives while `_current == key`;
   - `enqueue(owner, chat)`: if key is pending or equals `_current`, add to
     the appropriate coalescing set and return `False` without appending a
     second queue entry;
   - in the worker `finally`, after clearing `_current`, if the key is in
     `_rerun`, discard it and enqueue once more (this preserves messages that
     arrived while the current incremental job was running);
   - ensure the existing “batch hit `rag_max_index_messages` -> re-enqueue”
     path still produces one follow-up run, not an infinite loop.
2. Make shutdown behavior explicit and honest: the queue is in-memory only
   and `stop()` cancels the worker, so pending/rerun keys are not durable.
   On `stop()` (and before cancellation) log count and `(owner_id, chat_id)`
   keys for pending, current and rerun work with `ev(...)`; do not claim a
   drain. Task 2 recovery handles only `rag_chat_state.status='indexing'`
   rows, not queued keys; a chat whose pending refresh was dropped is refreshed
   by the next summary or admin rebuild. Document this limitation in the task
   summary/help if needed; do not silently lose it.

### Tests / acceptance

- `enqueue` during `_current` returns False, stores one rerun flag, and after
  the job completes exactly one additional job runs; duplicate calls during
  the current job still produce one rerun.
- A new message produced during the current job is picked up by the rerun.
- Stop/cancel test: pending/current/rerun keys are logged (IDs/count only) and
  no false “drained” claim is made; Task 2 recovery test proves only
  `indexing` rows are reset.
- Waiting coalescing and existing queue tests remain valid; update/add
  `test_rag_queue`.

## Task 8 — Russian FTS prefix matching (bounded, not a stemmer)

### Implementation

1. Add a deterministic query-term normalization helper in
   `core/rag/retrieval.py` (no dependency):
   - for Cyrillic word tokens of length >= 5, strip the longest matching
     Russian inflectional suffix from an explicit frozen ordered list
     (`иями, ями, ами, ого, его, ому, ему, ыми, ими, ая, яя, ое, ее, ые, ие,
     ую, юю, ой, ей, ый, ий, ах, ях, ов, ев, ам, ям, ом, ем, ью, ия, ие,
     а, я, о, е, ы, и, у, ю, ь`), requiring the remaining prefix length >= 4;
     tokens shorter than 5 or non-Cyrillic tokens are not truncated;
   - examples that must be tests: `сообщения` -> `сообщени` and `сообщение`
     -> `сообщени` (both match), `релизы` -> `релиз` and `релиз` stays
     `релиз` (both match), `описание`/`описания` -> `описани`, short `идея`
     and `дела` are not over-truncated.
   - This is a documented heuristic, **not** a full Russian stemmer; record
     its limitations in the task summary.
2. Use FTS5's built-in prefix capability, still no new dependency:
   - change `rag_chunks_fts` DDL in `service/db_schema.py` to
     `USING fts5(text, prefix='2 3 4 5 6 7 8', tokenize='unicode61')`
     (lengths aligned with typical truncated prefixes; longer prefixes remain
     valid FTS5 queries without a dedicated prefix index — document this);
   - add an idempotent migration in `Database.connect`/backup restore: detect
     an existing FTS table created without `prefix=` (inspect
     `sqlite_master.sql`), drop/recreate it with the new DDL, rebuild its rows
     from `rag_chunks.text` (and preserve cleanup triggers), inside a
     transaction; test both fresh DB and old-schema DB;
   - in `core/rag/retrieval.py::build_fts_query`, emit `"<prefix>"*` queries
     for terms whose normalized prefix length >= 3, exact quoted terms for
     shorter tokens, preserving sanitization, `OR` semantics and term limit.
   - **Do not change `tools/rag_eval_build.py::build_fts_and_query`.**
     Its `AND`/stopword semantics are deliberately different for benchmark
     absence checks; aligning it would change synthetic data/absence
     guarantees. Leave the frozen dataset/manifest untouched and add a
     regression assertion that its output/hash is unchanged.
3. Retrieval quality check (diagnostic only, not a gate change): on a private
   copy of the DB with the existing frozen dataset (if available in the run
   directory), run `tools/rag_eval.py --retrieval-only` before and after the
   FTS/query change and record recall@10, MRR and context_recall deltas in the
   task summary. Do not change thresholds, dataset or manifest hashes. If the
   frozen dataset/DB copy is unavailable in the execution environment, record
   “not measured” rather than claiming improvement; unit tests below are
   still mandatory.

### Tests / acceptance

- SQLite FTS5 test on `сообщение`/`сообщения`: both queries built from either
  inflected word match both documents via the truncation helper; `релиз` and
  `релизы` likewise; short/non-Cyrillic tokens stay exact; query sanitization
  cannot inject operators.
- Migration test: old `rag_chunks_fts` without prefix is rebuilt and existing
  chunks remain searchable; running migration twice is safe.
- Frozen benchmark helper output/dataset hash regression check passes; no
  change to `tools/rag_eval_build.py`; no Python dependency changes.
- Existing retrieval tests keep passing; before/after retrieval-only delta is
  recorded or explicitly marked “not measured” with reason.

## Task 9 — Vector ranking without per-row Python scan overhead

### Implementation

Keep exact cosine ranking; do not add FAISS/sqlite-vec/hnswlib. The scan is
bounded per query by the selected chats (`BOT_RAG_MAX_CHUNKS_PER_CHAT=1500`
per chat) and globally by the DB cap; `ask_archive` can query multiple chats
when `chat_ids=None` or a multi-chat filter is used, so do not claim the
candidate count is always <= 1500. Optimize the implementation rather than
changing the algorithm:

1. Add a DB query for vector scoring that selects only `id`, `chat_id` and
   `embedding` (not `c.*` text/message_ids blobs), scoped by owner/chats/
   active generation/model/fingerprint/chunker as today.
2. Add a pure vectorized ranker in `core/rag/retrieval.py` (or a helper) that:
   - preserves the old `rank_vectors` skip semantics for malformed rows: wrong
     dimension, non-finite values and zero norm are skipped, not allowed to
     fail the whole query; validate/mask rows before or while building the
     matrix (one validation/masking pass is allowed; the elimination target is
     the per-row Python cosine/frombuffer scoring loop, not validation);
   - groups rows by expected dimension and unpacks valid embeddings into one
     contiguous `float32` matrix with numpy; normalizes defensively and
     computes `matrix @ query`, selecting top-k with deterministic tie/order
     semantics matching the old `rank_vectors` (descending score, then id
     ascending);
   - returns ids/scores; **before** `reciprocal_rank_fusion`,
     `dedupe_overlapping`, `diversify_by_chat` and context expansion, load
     full chunk rows for all top-`BOT_RAG_VECTOR_TOP` vector candidates (and
     lexical candidates as today) via an owner-scoped batched
     `rag_chunks_by_ids` query into `rows_by_id`. Do not wait until the final
     selected chunks: dedupe needs `message_ids` and context needs
     `first_message_id`/`last_message_id`/`chat_id`.
3. Keep a compatibility wrapper for `rank_vectors` used by tests; keep
   `AskOutcome` diagnostics (`vector_candidates`,
   `vector_candidates_kept`) unchanged.
4. Add a synthetic benchmark/check in tests (e.g. 1500 vectors) confirming
   identical ordering to the reference implementation and a generous latency
   smoke check; do not make CI flaky with a tight wall-clock assertion.

### Tests / acceptance

- Vectorized ranking equals the old implementation on random vectors,
  zero vectors, bad dimensions, non-finite values, and score ties.
- `ask_archive` returns the same selected chunks/order on a fixture corpus,
  including dedupe overlap and context-window expansion results; full rows are
  loaded for top-k candidates before dedupe/diversify (assert no missing
  `message_ids`/context fields).
- Retrieval latency p95 does not regress and vector SQL no longer transfers
  chunk text; no new packages or lock changes.

## Task 10 — Split the remaining monoliths

This is a behavior-preserving refactor. Do it in small mechanical commits/
steps, run the full suite after each extraction, and never mix logic changes.

1. **`main.py`** (currently ~2200 lines): keep `main.py` as the public façade;
   extract cohesive implementation modules under `core/`:
   - run/config bootstrap helpers that are not config readers remain thin
     wrappers;
   - chunk analysis and summary creation (`_analyze_chunk`, `create_summary`,
     `run_analysis*`) into e.g. `core/run_summary.py`;
   - keep every name imported by `bot_service.py`, tools and tests re-exported
     from `main.py`. Audit monkeypatched `main.*` seams in tests and patch the
     owning module or preserve a forwarding hook; do not break test seams.
2. **`service/ui.py`** (currently ~5900 lines): keep `build_router`, shared
   state and main menu wiring; extract **all** substantial cohesive handler
   groups, not only three:
   - `service/ui_summary_run.py` — summary period/send/run/cancel/hold and
     publish/share handlers (~lines 1861–2468 as currently grouped);
   - `service/ui_filters_settings.py` — filters, chat settings, delivery and
     period/settings screens (~lines 2704–3029);
   - `service/ui_schedules.py` — schedule creation/edit/limit handlers
     (`sch*`/`chatsch*`, ~lines 3029–3944);
   - `service/ui_admin_panel.py` — admin panel, users, grants, model panel
     and admin callbacks (`adm:*`, ~lines 3944–5849);
   - `service/ui_limits.py` — limits, Stars top-up, payments, invite/profile
     support screens;
   - `service/ui_history.py` — history/chat list navigation handlers;
   - keep `register_*_handler` functions taking explicit dependencies; do not
     duplicate callback routes; preserve `MENU_COMMANDS` and public imports.
     The target is that `service/ui.py` is router composition/navigation and
     shared state, not the owner of the admin/schedule/publish/filter groups;
     report any group deliberately left behind and why.
3. **`service/outreach.py`** (currently ~4200 lines): split by existing
   logical groups and keep `service/outreach.py` as a re-export façade for
   callers/tests:
   - `outreach_plan.py` — plan file sync, manual reports/CSV;
   - `outreach_probe.py` — probes, rescans, gate/verify notices;
   - `outreach_joins.py` — join/leave/presence/account pacing;
   - `outreach_dispatch.py` — campaign tick, target dispatch, report rows.
4. Update imports and tests; verify no public function/constant disappears
   from the old module paths (re-export if moved). Keep line-level behavior
   identical; do not reformat whole files.

### Tests / acceptance

- Full suite green after each module extraction; no changed log messages,
  callback data, config or user texts.
- `git diff --check` clean; import smoke checks for old module paths.
- If a file split would require risky behavior changes, leave a clear
  remaining-boundary note rather than forcing it.

## Task 11 — One configuration bootstrap and shared parser layer

### Implementation

Do not merge the two dataclasses into one: `CoreConfig` must remain usable by
core tools/tests without the service layer, and `Config` carries service/UI
settings. Fix the duplicate parsing/validation instead.

1. Add a shared pure parser module (e.g. `core/config_parse.py` imported by
   both layers) with explicit **two error modes**, preserving current behavior:
   - strict helpers (`parse_int`, `parse_float`, `parse_bool`) raise
     `ValueError` with the key name, matching `service/config.py`'s current
     `_int_env`/`_float_env`/`_bool_env` behavior;
   - lenient helpers return `None` on missing/invalid input, matching
     `core/config.py`'s current `_int_env` and `main.validate_config` reporting
     path; add unit tests for both modes and error messages.
   Replace only the actual duplicated helpers (`core/config.py` has `_int_env`
   only; `service/config.py` has int/float/bool) and keep their error
   behavior identical.
2. Add one runtime bootstrap module `service/bootstrap.py` with
   `build_runtime(env=None, settings_file=None, model_config_file=None)`
   that:
   - loads the environment/secrets file once at the entry point;
   - builds `Config` via `Config.from_env` and builds the core via a new
     optional `main.new_core(model_config_file=None)` parameter (default
     `MODEL_CONFIG_FILE`), so `build_runtime` passes `model_config_file` and
     `MODEL_CONFIG.txt` is loaded **once**;
   - runs both validations through one report path and returns `(cfg, core)`;
   - is used by `bot_service.py`; keep `Config.from_env`,
     `main.new_core()` with no argument, `main.load_env_config` as
     compatibility seams for tests/tools.
3. Define explicit key registries instead of assuming parsing tables exist:
   - add `CORE_ENV_KEYS` (the env names read by `build_core_config` and
     `main.validate_config`) in `core/config.py`/`core/config_schema` and
     `SERVICE_ENV_KEYS` in `service/config.py` (secrets + env fallback names
     read by `Config.from_env`), plus existing `SERVICE_SETTING_KEYS` for
     `BOT_CONFIG.txt` and a `MODEL_CONFIG_KEYS` set where model config is
     loaded; keep reads driven by the same registries or assert parity in
     tests;
   - test that `CORE_ENV_KEYS` and `SERVICE_ENV_KEYS` are disjoint, that
     every `BOT_CONFIG.txt` key is in `SERVICE_SETTING_KEYS`, that
     `MODEL_CONFIG` keys have one owner, and that `main.validate_config` uses
     the core registry. Document the two-view architecture in
     `docs/AlgDescription.md` and `BOT_CONFIG.txt` comments (no new config
     file format).
4. Do not change defaults or precedence: `BOT_CONFIG.txt` remains the source
   for service settings, `MODEL_CONFIG.txt` for model/RAG embedding profile,
   secrets stay in env/secrets file.

### Tests / acceptance

- Config tests pass for defaults, env overrides, `BOT_CONFIG.txt` precedence,
  redaction, and `/model` preservation of RAG keys.
- Shared parser tests cover strict/lenient semantics and preserve exact
  current error behavior.
- Key ownership test uses the explicit registries and passes; startup
  bootstrap test proves `build_runtime` loads `MODEL_CONFIG.txt` once, calls
  both builders once and reports validation errors once; `main.new_core()`
  compatibility still works.

## Task 12 — Explicit SQLite busy timeout

The audit claim “there is no busy_timeout” was overstated: in this
environment `aiosqlite 0.22.1`/`sqlite3` already defaults to `timeout=5.0`
and a fresh connection reports `PRAGMA busy_timeout = 5000`. Make the policy
explicit and testable anyway:

1. Add a shared constant in `service/db_common.py` (or `service/db.py` if no
   cycle; e.g. `SQLITE_BUSY_TIMEOUT_MS = 10000`) and execute
   `PRAGMA busy_timeout = <value>` immediately after `aiosqlite.connect()`,
   before schema/migrations; keep WAL and `synchronous=NORMAL` as they are.
2. Align the actual SQLite connections, not an invented “copy probe”:
   - `service/backup.py::_connect_read` currently uses `timeout=10` for both
     read-only and fallback export connections — use the shared constant or
     explicitly document why export keeps 10 s while restore uses the policy;
   - `service/backup.py::restore` currently calls
     `sqlite3.connect(db_path)` with the 5 s default — pass the shared
     constant/timeout and set `PRAGMA busy_timeout` to match;
   - CLI writers that open the same DB — `tools/ops_send.py`,
     `tools/post_ops.py`, `tools/create_ops_topics.py` currently hard-code
     `timeout=5.0` and `PRAGMA busy_timeout=5000` — import the shared
     constant or explicitly align them to the same value; add a check so the
     values cannot drift silently.
3. Update the DB comment in `service/db_schema.py`/`docs/AlgDescription.md`
   with the chosen value and why (background RAG queue + UI writers share
   one SQLite file).

### Tests / acceptance

- New check: a connected `Database` reports the configured
  `PRAGMA busy_timeout`; backup export/restore connections use the shared
  policy; CLI writer constants match the documented policy; backup tests pass.
- No schema change, no data migration.

## Execution order and handoff checklist

1. Task 1 (billing/help) — highest user/cost risk; test with both finite
   quota and admin.
2. Task 2 (startup recovery) — small and independent.
3. Task 4 (owner-scoped pruning) — small, do together with the Task 2 SQL
   tests.
4. Task 3 (paged full rebuild) — enables Task 6A; keep old generation atomic.
5. Task 7 (queue coalescing), Task 8 (FTS prefix), Task 9 (vectorized
   ranking), Task 12 (busy timeout) — independent hardening.
6. Task 6A (freshness sync) then Task 6B (dialog memory) — depend on Task 3
   for rebuild and Task 7 for queue serialization.
7. Task 11 (bootstrap/parsers), then Task 10 (monolith splits) — refactors
   last, with full suite after every extraction.

Before handoff, the implementing agent must:

- run `./venv/bin/python -m pytest -q tests/test_bot_service.py` and report
  the exact pass count/warnings;
- run `./venv/bin/python -m py_compile` on changed Python files and
  `git diff --check`;
- list every changed file and any deferred edge case;
- update `docs/AlgDescription.md`, `README.md`, `TERMS.txt` and bot help
  texts for the behavior changes that affect users;
- not commit or push unless the owner explicitly asks.
