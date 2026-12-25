# Audit of `docs/plan.md`

Date: 2026-12-24.
Scope: the plan as written, checked only against directly referenced artifacts and
the code paths needed to verify its claims. `docs/audit.md` was cleared before
this audit; its previous contents were not read.

## Verified baseline

- `./venv/bin/python -m pytest -q tests/test_bot_service.py` -> `206 passed,
  3 warnings` (the three Pydantic warnings from `service/htmlsafe.py:51`). This
  matches the plan's baseline claim.
- `./venv/bin/python` with `aiosqlite 0.22.1`, `sqlite3 3.46.1`: a fresh
  `sqlite3` connection and a fresh `aiosqlite` connection both report
  `PRAGMA busy_timeout = 5000`. The plan's statement about the implicit default
  is correct.
- Line-count claims are accurate: `main.py` 2218, `service/ui.py` 5887,
  `service/outreach.py` 4236 lines.
- Data-model claims in the Task 4 clarification are mostly correct:
  `chats` has `UNIQUE(owner_id, chat_id)` (`service/db_schema.py:87`),
  `rag_chat_state` is keyed by `(owner_id, chat_id)` (`service/db_schema.py:649-663`),
  `rag_messages`/`rag_chunks` carry `owner_id` and `chat_id`
  (`service/db_schema.py:665-703`), and `memberships` is keyed by
  `(reader, chat_id)` and shared per reader account
  (`service/db_schema.py:93-112`).
- The Task 3 diagnosis of the current rebuild is correct: the rebuild branch
  calls the collector once with `limit=cfg.rag_max_index_messages`
  (`service/rag_index.py:269-271`), which is 2000 in `BOT_CONFIG.txt:510`, and
  `collect_archive_messages` reads newest-first and returns the newest `limit`
  text messages sorted chronologically (`core/collect.py:659-801`).
- `rag_messages` already stores `content_hash` (`service/db_schema.py:676`), so
  the Task 6A hash comparison does not require a new archive column.
- The existing test contract `every BOT_CONFIG key is in SERVICE_SETTING_KEYS`
  exists (`tests/test_bot_service.py:1980-1988`); new `BOT_RAG_*` keys added to
  `BOT_CONFIG.txt` must be added to the allowlist as the plan says.

## Verdict by criterion

- **Local correctness:** several material errors and contradictions. The most
  serious are a false privacy statement in `TERMS.txt`, an unhandled side
  effect of charging archive questions into `users.msg_used`, an unreachable
  `rag.busy` path under the current FSM flow, and an owner-scoped pruning design
  whose drop calculation is still global.
- **Integrity:** the plan is internally inconsistent in Task 6B ("old source
  numbers are not reused" while new sources are S1..Sn), Task 7 ("does not lose
  pending work silently" while `stop()` cancels the task), Task 8 (prefix
  matching claimed as Russian morphology while no stemming/truncation rule is
  specified), and Task 10 (`service/ui.py` is called a monolith split while
  only three groups are extracted and the admin/schedule/publish/filter routes
  remain in the file).
- **Approach soundness:** the broad direction is reasonable, but several
  approaches need correction before implementation: Task 8's FTS change does
  not deliver the stated inflection matching by itself; Task 8 also conflicts
  with the frozen benchmark/evaluation scope; Task 11's shared parser and key
  ownership test are not defined with the semantics the two config layers
  actually have; Task 9 does not specify where full chunk rows are reloaded for
  dedupe/context; Task 6A needs a defined initial/retry policy for
  `last_sync_at`.

## Findings

### 1. `TERMS.txt` still says the bot does not store message texts, while the RAG archive stores them

- **Важность:** критично
- **Место:** `docs/plan.md` Task 1 step 4 (`TERMS.txt` section 2/3 only);
  `TERMS.txt` section 7 (line 32).
- **Суть:** `TERMS.txt` says «Тексты ваших сообщений бот не хранит.» The RAG
  archive stores raw indexed message texts locally (`rag_messages.text`,
  `service/db_schema.py:665-678`), the tracked config enables RAG for all users
  (`BOT_CONFIG.txt:501-502`), and the help text already discloses that raw
  texts are stored locally and sent as retrieved fragments to the chat-model
  provider (`service/i18n.py:249-253`, `2331-2335`). The plan updates only
  sections 2/3 of `TERMS.txt` for billing and does not fix section 7.
- **Доказательство:** `TERMS.txt:32`; `BOT_CONFIG.txt:501-502`;
  `service/db_schema.py:665-678`; `service/i18n.py:249-253, 2331-2335`;
  `docs/AlgDescription.md:557-562, 609-615`.
- **Почему это важно:** this is a user-facing legal/privacy statement that is
  directly false for an enabled feature. Fixing only the billing sections would
  leave a contradiction between the terms and the product behavior.
- **Рекомендуемое исправление:** update `TERMS.txt` section 7 to disclose local
  storage of indexed message texts, retention/pruning, owner isolation,
  exclusion from CSV backups, and that questions/fragments go to the chat-model
  provider. Keep the wording consistent with `help.rag.text` and
  `docs/AlgDescription.md`. Add a test or review checklist item that the
  privacy wording matches the enabled RAG behavior.

### 2. Charging archive questions into `msg_used` breaks the onboarding logic that assumes `msg_used` only grows on summaries

- **Важность:** важно
- **Место:** `docs/plan.md` Task 1 Normative billing rules and Implementation
  step 1/3; `service/ui_profile.py:39-65`; `service/ui_summary.py:165`;
  `service/runner.py:810`.
- **Суть:** the plan requires `db.add_messages_used(owner_id, charged)` for every
  answered archive question, "matching summary accounting". But the UI uses
  `users.msg_used == 0` as the definition of "no finished summary yet":
  `is_novice()` and `menu_minimal()` both test `msg_used == 0`
  (`service/ui_profile.py:39-65`), and `ui_summary.py:165` passes
  `is_novice(...)` as `first_summary` to `first_run_cap`. The runner separately
  uses `count_summaries_all(owner_id) == 0` (`service/runner.py:810`). With
  `BOT_RAG_ADMIN_ONLY=0` (`BOT_CONFIG.txt:502`), a guest who asks an archive
  question before the first summary gets `msg_used > 0`, loses the novice/menu
  shape and the UI first-summary cap, while the runner still treats the first
  summary as first. The plan does not mention this side effect.
- **Доказательство:** `service/ui_profile.py:39-65`; `service/ui_summary.py:165`;
  `service/runner.py:810`; `service/db_users.py:164-170`;
  `BOT_CONFIG.txt:501-502`; `docs/plan.md:95-98, 140-145`.
- **Почему это важно:** it changes onboarding and first-summary billing behavior
  for guests without an explicit owner decision, and it creates a UI/runner
  mismatch in `first_summary` detection.
- **Рекомендуемое исправление:** either keep archive usage in a separate
  counter/ledger column, or update `is_novice`/`menu_minimal` and
  `first_summary` detection to use summary count (or an explicit
  "has_summary" signal), and add a test for "archive question first, then first
  summary". State the decision in the billing rules.

### 3. The `rag.busy` concurrent-question path cannot be reached after `state.clear()`

- **Важность:** важно
- **Место:** `docs/plan.md` Task 1 Implementation step 3 and Tests/acceptance;
  `service/ui_rag.py:131-169`.
- **Суть:** the handler is registered only for
  `StateFilter(RagUI.waiting_question)` (`service/ui_rag.py:131`), and
  `on_rag_question` calls `await state.clear()` at line 159 **before**
  `await ask_archive(...)` at line 162. A second message arriving while the
  first question is in flight therefore has no `waiting_question` state and
  will not be routed to `on_rag_question`; it will fall through to the
  catch-all message handler (`service/ui.py:5777`), not to a `rag.busy` reply.
  The plan's test "a second concurrent question gets `rag.busy`" is only
  achievable by calling the handler directly, not by the real dispatcher flow
  as currently written.
- **Доказательство:** `service/ui_rag.py:131, 159-169`; `service/ui.py:5777`.
- **Почему это важно:** the stated protection against double questions/charges
  and the localized busy message are not wired in the actual runtime path.
- **Рекомендуемое исправление:** check/insert the per-user in-flight key before
  clearing the FSM state, and clear the FSM state and the in-flight key in
  `finally` after the question completes (or keep the state until the answer is
  sent). Test through the router/dispatcher or explicitly document and test the
  chosen state transition.

### 4. `check_quota` using only `messages_left is not None` loses the `blocked` reason and can offer a top-up to a blocked user

- **Важность:** важно
- **Место:** `docs/plan.md` Task 1 Normative billing rules (lines 87-91),
  Implementation step 1/3, Tests/acceptance; `service/quota.py:32-44`.
- **Суть:** `quota.access_verdict` returns
  `AccessResult(False, "blocked", 0)` for a blocked plan
  (`service/quota.py:37-38`). The plan defines the pre-check as "a user with a
  finite quota (`messages_left is not None`) must have at least
  `required_messages` left. If not, ... return a clear `no_quota` result ... and
  a top-up button". For a blocked user `messages_left` is `0`, not `None`, so
  this rule classifies `blocked` as `no_quota` and the UI step would attach the
  top-up keyboard. The handler currently blocks earlier via
  `register_and_check` (`service/ui_rag.py:138-143`), but the pure helper and
  its planned tests are still wrong for the `blocked` case.
- **Доказательство:** `service/quota.py:24-44`; `service/ui_rag.py:138-143`;
  `service/runner_ui.py:118-131`.
- **Почему это важно:** the decision record is meant to be reused by pure tests
  and future callers; treating `blocked` as `no_quota` can show a purchase
  button to a user who cannot use the service, and loses the existing
  `reason` contract.
- **Рекомендуемое исправление:** carry `allowed` and `reason` from
  `access_verdict` in the decision record; treat `blocked` as a separate
  refusal with no top-up button; only `no_quota` shows the top-up keyboard.
  Add a pure test for `blocked`.

### 5. Admin/active charging and `billed_messages` semantics are ambiguous/inconsistent

- **Важность:** важно
- **Место:** `docs/plan.md` Task 1 Normative billing rules (lines 95-98),
  Implementation step 2 (lines 119-121), Tests/acceptance; `service/runner.py:1188-1196`;
  `service/db_users.py:164-170`; `service/quota.py:32-40`.
- **Суть:** the plan says "Record the charge with
  `db.add_messages_used(owner_id, charged)` for every `answered` outcome,
  matching summary accounting; admins and `active` plans remain unlimited."
  Summary accounting calls `add_messages_used` for any successful run with
  `charged > 0`, including admins/active users (`service/runner.py:1188-1196`);
  `unlimited` only means the access verdict never blocks them
  (`service/quota.py:32-40`). It is unclear whether `charge_answered` should
  increment `msg_used` for admins/active users (matching the runner) or skip
  them ("unlimited"). In addition, the plan says to set
  `diagnostics["billed_messages"] = len(sources)` for every `answered` outcome
  while `charge_answered` is allowed to log failures without losing the
  answer; then the UI footer would claim billing even when the DB write failed.
- **Доказательство:** `service/runner.py:1188-1196`; `service/db_users.py:164-170`;
  `service/quota.py:32-40`; `docs/plan.md:95-98, 119-121, 130-132`.
- **Почему это важно:** without an explicit rule, tests and implementation can
  disagree on `msg_used` for admins/active users and on what the footer
  reports after a failed charge.
- **Рекомендуемое исправление:** state explicitly whether `msg_used` is
  incremented for admins/active users (and why); make `charge_answered` return
  success/failure and set `billed_messages` only on a successful charge (or add
  a separate `billing_failed` diagnostic). Add tests for admin, active, and DB
  failure.

### 6. Help and documentation still describe a different RAG UI and access model than the code/config

- **Важность:** важно
- **Место:** `service/i18n.py:225-258, 2308-2340`; `service/ui_rag.py:1-8, 181-210`;
  `service/ui_keyboards.py:230-233`; `BOT_CONFIG.txt:501-502`;
  `docs/AlgDescription.md:531-535, 616-628`; `docs/plan.md` Task 1 step 4,
  Task 3 step 4, Task 6A step 5, Task 6B step 5.
- **Суть:** the current help says the archive button is in the **main menu** and
  asks the user to choose chats and a period (`service/i18n.py:228-238, 2310-2320`),
  and says the feature is available to an administrator
  (`service/i18n.py:227, 2310`). The actual UI puts the button in each chat's
  menu (`service/ui_keyboards.py:230-233`), has no filter screen
  (`service/ui_rag.py:3-7, 181-210`), and the existing test asserts no global
  archive button (`tests/test_bot_service.py:24378-24386`). The tracked config
  enables RAG for all users (`BOT_CONFIG.txt:501-502`), while
  `docs/AlgDescription.md:531-533` says default `BOT_RAG_ENABLED=0`,
  `BOT_RAG_ADMIN_ONLY=1`. The plan touches all these help/doc sections for
  billing/freshness/memory but does not list correcting these stale UI/access
  statements. Also, `docs/plan.md:148` asks to update README's "archive
  questions never spend quota" sentence, but README has no such sentence; its
  actual stale RAG statements are the edits/deletes and dialog-memory limits at
  `README.md:168-169`, which are covered by Task 6A/6B.
- **Доказательство:** `service/i18n.py:225-258, 2308-2340`;
  `service/ui_rag.py:1-8, 181-210`; `service/ui_keyboards.py:230-233`;
  `tests/test_bot_service.py:24378-24386`; `BOT_CONFIG.txt:501-502`;
  `docs/AlgDescription.md:531-535, 616-628`; `README.md:168-169`.
- **Почему это важно:** users will read instructions that lead to nonexistent
  buttons/filters and wrong access expectations; the documentation becomes
  internally inconsistent after the plan's edits.
- **Рекомендуемое исправление:** include in Task 1/6A/6B help/doc updates:
  per-chat button and no filter screen, actual access gate (admin-only vs
  all-users per config), and remove/replace unused `rag.choose_*`/period strings
  if the filter flow is gone. Correct the README line reference to the actual
  stale claims.

### 7. Owner-scoped DB pruning still computes the drop from the global chunk count and has an unspecified startup call

- **Важность:** важно
- **Место:** `docs/plan.md` Task 4 Implementation step 2; `service/rag_queue.py:117-159, 200`;
  `service/db_rag.py:187-211`.
- **Суть:** the plan says `_enforce_db_limit(owner_id, chat_id)` should "compute
  the DB file size as today; prune only the current owner's oldest chunks when
  over the global cap". Today `_enforce_db_limit()` has no arguments and is
  also called at worker startup (`service/rag_queue.py:157`), where no owner/chat
  exists. The drop calculation uses `count_rag_chunks()` over all owners and
  `prune_rag_oldest_chunks(drop)` globally (`service/rag_queue.py:126-132`).
  If only `prune_rag_oldest_chunks` is scoped to the current owner but `drop`
  is still computed from the global count, the owner-scoped call can delete
  more of that owner's chunks than the excess requires (it selects up to
  `drop` rows from that owner). The plan does not say what startup should do
  now that no owner is known.
- **Доказательство:** `service/rag_queue.py:117-144, 157, 200`;
  `service/db_rag.py:187-211`.
- **Почему это важно:** the core owner-isolation goal can be undermined by
  over-deleting the current owner's archive, and the startup call would either
  fail with the new signature or silently change policy.
- **Рекомендуемое исправление:** specify startup behavior (skip with a warning
  or a bounded per-owner sweep), compute the needed drop from the current
  owner's chunk count/estimated size (or delete in small owner-scoped batches),
  and update the worker signature/callers and tests for both startup and
  per-chat paths. Clarify that `chat_id` is unused or use it to bound the work.

### 8. Task 7's shutdown claim is false for the current queue: pending work is lost silently on cancellation

- **Важность:** важно
- **Место:** `docs/plan.md` Task 7 Implementation step 2 (lines 419-420);
  `service/rag_queue.py:42-51, 160-209`; `bot_service.py:1150-1158`;
  `docs/plan.md` Task 2.
- **Суть:** the plan says "Keep shutdown behavior: cancellation does not lose
  pending work silently; document that restart recovery Task 2 handles
  interrupted index state." Currently `RagIndexQueue.stop()` sets `_stopping`,
  cancels `_worker`, and returns; `bot_service.py` also cancels
  `rag_queue_task` directly. `_pending`, `_pending_set`, and the new `_rerun`
  set are in memory only; there is no drain or log of pending keys. Task 2 only
  recovers `rag_chat_state.status='indexing'` rows to `failed`; it does not
  re-enqueue chats that were waiting in the queue (they remain stale until a
  future summary or manual rebuild). Thus pending work is lost silently.
- **Доказательство:** `service/rag_queue.py:42-51, 160-209`;
  `bot_service.py:1150-1158`; `docs/plan.md:172-180, 419-420`.
- **Почему это важно:** the plan claims a shutdown invariant that the
  implementation steps do not create; after a restart some chats may not be
  refreshed until another summary.
- **Рекомендуемое исправление:** either log the pending/rerun keys on shutdown
  (and document that the next summary re-enqueues them) or implement a bounded
  drain before cancellation. State explicitly that Task 2 recovers only
  interrupted `indexing` rows, not queued work.

### 9. Task 8 prefix matching does not match inflected query forms unless the query is already a stem; the example and goal are overstated

- **Важность:** важно
- **Место:** `docs/plan.md` Task 8 Implementation step 1 (lines 435-449),
  Tests/acceptance (lines 455-459); `core/rag/retrieval.py:39-44`.
- **Суть:** the plan says "emit prefix queries for terms of length >= 3 (e.g.
  `"сообщени"*`)" and claims this improves Russian FTS matching. Verified with
  SQLite 3.46.1/FTS5: `"релиз"*` matches `релизы`, and `"сообщени"*` matches
  both `сообщение` and `сообщения`, but `"сообщения"*` matches only
  `сообщения...` and does **not** match `сообщение`. The current
  `query_terms` keeps the whole user word (`core/rag/retrieval.py:21-36`), so
  simply appending `*` to the term does not produce `"сообщени"*` for the
  query `сообщения`. To get that example one needs a truncation/stemming rule,
  which the plan explicitly defers ("Do not change tokenizers/stopword lists
  or add stemmer packages"). Also `prefix='2 3 4'` only builds prefix indexes
  for lengths 2, 3, 4; longer prefix queries still work in SQLite but are not
  covered by that prefix index, so the DDL does not match the stated
  `>= 3` (often long) prefix queries for performance.
- **Доказательство:** `core/rag/retrieval.py:21-44`; SQLite check executed in
  this audit: `"релиз"*` -> both `релиз вышел` and `релизы вышли`;
  `"сообщения"*` -> only `сообщения важные`; `"сообщени"*` -> both
  `сообщение важное` and `сообщения важные`; `docs/plan.md:435-459`.
- **Почему это важно:** the acceptance test `"релиз"*`/`"сообщени"*` can pass
  with hand-written stems while real questions in inflected form still miss,
  giving a false sense that Russian morphology is fixed.
- **Рекомендуемое исправление:** either narrow the task description and tests
  to "prefix-form queries match words starting with the query" (explicitly
  stating the limitation for inflected query words), or specify a deterministic
  truncation heuristic (with tests on `сообщения`/`сообщение`, `релизы`/`релиз`)
  and align the FTS `prefix` option lengths with the chosen rule. Do not claim
  a stemmer without implementing one.

### 10. Task 8 changes the evaluation helper's query semantics and conflicts with the frozen benchmark scope

- **Важность:** важно
- **Место:** `docs/plan.md` Scope item 5 (lines 18-20), Task 8 Implementation
  step 1 (lines 447-448); `tools/rag_eval_build.py:405-420`;
  `core/rag/retrieval.py:39-44`.
- **Суть:** `tools/rag_eval_build.py::build_fts_and_query` is not a copy of the
  production query builder: it normalizes tokens, removes stopwords and joins
  with ` AND ` (`tools/rag_eval_build.py:405-420`), while production
  `build_fts_query` uses raw `query_terms` and joins with ` OR `
  (`core/rag/retrieval.py:39-44`). The plan says to update the helper "so it
  does not diverge from the production FTS query syntax", while Scope item 5
  says not to change benchmark data and defers evaluation gates. Aligning the
  helper's semantics (AND/stopwords -> OR/raw terms/prefix) changes absence
  checks and future benchmark generation, not just prefix quoting.
- **Доказательство:** `tools/rag_eval_build.py:405-433`;
  `core/rag/retrieval.py:39-44`; `docs/plan.md:18-20, 447-448`.
- **Почему это важно:** a "syntax alignment" can silently change the synthetic
  dataset and its absence guarantees, or invalidate reproducibility against the
  recorded dataset hashes in `docs/RAG_verification_report.md`.
- **Рекомендуемое исправление:** specify exactly what is mirrored (prefix
  quoting only, or full semantics), state whether the frozen dataset/manifest
  is regenerated/revalidated, and add a regression check that the frozen
  benchmark hashes remain unchanged if benchmark data is out of scope.

### 11. Task 9 does not specify the full-row reload point needed for dedupe and context expansion

- **Важность:** важно
- **Место:** `docs/plan.md` Task 9 Implementation steps 1-2 (lines 469-480);
  `service/rag_query.py:230-262`; `core/rag/retrieval.py:134-153`.
- **Суть:** the plan says the new vector query selects only `id`, `chat_id`,
  `embedding`, and "then load full chunk rows only for the selected candidates
  via a batched `rag_chunks_by_ids` query". In the current flow, full vector
  rows are put into `rows_by_id` before `dedupe_overlapping` (which needs
  `message_ids`) and before context expansion (which needs
  `first_message_id`/`last_message_id`/`chat_id`), and `diversify_by_chat`
  runs on the fused candidates (`service/rag_query.py:230-262`). If "selected
  candidates" means only the final selected chunks, dedupe cannot see the
  candidate message ids and context expansion cannot run.
- **Доказательство:** `service/rag_query.py:230-262`;
  `core/rag/retrieval.py:134-153`; `service/db_rag.py:590-645`.
- **Почему это важно:** a literal implementation of "load only final selected"
  would break overlap dedupe and context expansion or require extra queries
  for every candidate.
- **Рекомендуемое исправление:** specify that full chunk rows are loaded for
  the top-k vector candidates (or all fused candidate ids) before
  dedupe/diversify, via an owner-scoped batched query; keep the final context
  expansion using those rows. Add a fixture test that asserts dedupe and
  context window results are unchanged.

### 12. Task 3 forum-topic pagination relies on an unverified Telethon behavior and conflicts with the stated 500-message topic cap

- **Важность:** вопрос
- **Место:** `docs/plan.md` Task 3 Problem and Implementation step 1/2 (lines
  203-246), Task 6A step 3 (lines 330-331), Task 3 step 4 (lines 251-253);
  `core/collect.py:271-319`; `docs/AlgDescription.md:566-569`;
  `service/i18n.py:242-243, 2324-2325`.
- **Суть:** the plan says to extend `forum_topic_messages` with a `max_id`
  upper bound for forum-topic pages while "Forum topics keep their existing
  `TOPIC_READ_LIMIT` per-page behavior". The existing implementation hard-caps
  a topic read to `TOPIC_READ_LIMIT = 500` total
  (`core/collect.py:271-319`), and its own comment says pagination of
  `messages.getReplies` is **not** the chat feed's and that a negative
  `add_offset` returns an empty page (measured live). Help/docs currently say a
  forum topic is capped at the newest 500 messages. It is not verified in this
  audit whether Telethon `iter_messages(reply_to=..., max_id=...)` can page
  older topic messages as the plan assumes. If it cannot, a "full rebuild"
  still stops at 500 for topics; if it can, the existing "max newest 500"
  documentation/cap must be changed.
- **Доказательство:** `core/collect.py:277-319`;
  `docs/AlgDescription.md:566-569`; `service/i18n.py:242-243, 2324-2325`;
  `docs/plan.md:216-218, 222-227, 330-331`.
- **Почему это важно:** this is an unverified assumption about a Telegram API
  method whose pagination the code explicitly warns is different; it affects
  whether Task 3's "full history" promise is true for forum topics and what the
  UI/help must say.
- **Рекомендуемое исправление:** verify the Telethon/Telegram behavior with a
  test or documented API check, state the intended total topic coverage
  (still newest 500 vs paged beyond 500), and align help/docs/tests accordingly.

### 13. Task 6B contradicts itself on citation numbering in conversation history

- **Важность:** важно
- **Место:** `docs/plan.md` Task 6B Implementation step 2 (lines 375-379),
  Tests/acceptance (lines 395-402); `core/rag/answer.py:37, 127-145, 148-178`.
- **Суть:** the plan says "number sources freshly S1..Sn for the new answer;
  prior answers are explicitly marked as conversation context, not evidence,
  and old source numbers are not reused." These two clauses contradict each
  other: if every new answer starts at S1, old `[S#]` markers in prior stored
  answers necessarily reuse the same numbers. Stored answers contain `[S#]`
  markers (`CITATION_RE` in `core/rag/answer.py:37`), and `build_request_messages`
  currently has no conversation parameter; the plan does not say whether old
  markers are stripped, relabeled (e.g. `[old S1]`), or passed unchanged. If
  passed unchanged, the model sees old `[S1]` markers next to fresh `[S1]`
  evidence.
- **Доказательство:** `core/rag/answer.py:37, 127-145, 148-178`;
  `docs/plan.md:375-379`.
- **Почему это важно:** citation validation only checks the current answer's
  markers against current source count; ambiguous old markers can make the model
  cite a previous answer's source number as if it were current evidence.
- **Рекомендуемое исправление:** define an explicit history format: store
  answers with markers stripped or relabel old markers (e.g. `[old S1]`) before
  passing history, and state that only current sources are S1..Sn. Add a test
  with a prior answer containing `[S1]` and a new source S1.

### 14. Task 11's shared parser and key-ownership test are not defined for the actual two config layers

- **Важность:** важно
- **Место:** `docs/plan.md` Task 11 Implementation steps 1-4 (lines 548-575);
  `core/config.py:55-61, 157-260`; `service/config.py:159-198, 732-940`;
  `main.py:57-190`.
- **Суть:** the plan says to add a shared parser for `int_env`, `float_env`,
  `bool_env` and replace "duplicated helpers in `core/config.py` and
  `service/config.py`". In reality `core/config.py` has only `_int_env`
  (returns `None` on invalid input so the validator reports later), while
  `service/config.py` has `_int_env`/`_float_env`/`_bool_env` that raise
  `ValueError` immediately; there are no `float_env`/`bool_env` helpers in
  core. The plan does not define which error semantics the shared helpers
  preserve. It also asks for "a test that no key is duplicated between
  `CoreConfig` and `Config` parsing tables", but there are no parsing tables:
  both layers read inline via `get(...)`/`values.get(...)`, and
  `main.validate_config` also reads env keys (`main.py:57-138`); only
  `SERVICE_SETTING_KEYS` is a BOT_CONFIG allowlist. Additionally,
  `main.new_core()` hardcodes `MODEL_CONFIG_FILE` and loads it
  (`main.py:172-190`); `build_runtime(model_config_file=...)` must change or
  wrap this to avoid loading twice while keeping `main.new_core` as a seam.
- **Доказательство:** `core/config.py:55-61, 157-260`;
  `service/config.py:159-198, 732-940`; `main.py:57-190`;
  `service/config.py:36-136`.
- **Почему это важно:** a shared parser with the wrong error behavior changes
  startup/validation behavior and tests; a key-ownership test without explicit
  registries cannot verify the stated invariant; and a bootstrap that calls
  `new_core()` plus loads `model_config_file` can load twice or ignore the
  parameter.
- **Рекомендуемое исправление:** define shared parser semantics (e.g. a strict
  mode that raises and a lenient mode returning `None`, with tests), declare
  explicit key registries/sets for `CoreConfig` env keys and `Config` keys
  (or scan/declare owners) for the uniqueness test, and specify how
  `build_runtime` passes `model_config_file` to `new_core` while preserving the
  existing seam and loading once.

### 15. Task 10 does not actually split the `service/ui.py` monolith: most large handler groups remain listed for no extraction

- **Важность:** важно
- **Место:** `docs/plan.md` Task 10 Implementation step 2 (lines 511-520);
  `service/ui.py` route registration lines 3029-3944 (schedules) and
  3944-5849 (admin panel), 1861-2468 (summary/publish/share), 2704-3029
  (filters/settings).
- **Суть:** the plan's scope says "Split the remaining monoliths
  (`main.py`, `service/ui.py`, `service/outreach.py`) by responsibility", but
  for `service/ui.py` it lists only three new modules
  (`ui_summary_run.py`, `ui_limits.py`, `ui_history.py`). The file still holds
  ~900 lines of schedule handlers (`sch*`/`chatsch*`), ~1900 lines of admin
  handlers (`adm:*`), plus publish/share/filter/settings handlers; these are
  substantial responsibilities not covered by the three listed modules. The
  result would remain a large monolith and the task's "split the remaining
  monolith" goal would be only partially met.
- **Доказательство:** `service/ui.py:3029-3944, 3944-5849, 1861-2468, 2704-3029`;
  `docs/plan.md:29-30, 511-520`.
- **Почему это важно:** the implementing agent can finish the three listed
  extractions and still leave the bulk of the monolith, violating the stated
  scope/integrity goal; the plan's acceptance criteria do not define a target
  boundary.
- **Рекомендуемое исправление:** list all cohesive handler groups to extract
  (at minimum admin, schedules, publish/share, filters/settings) with module
  names, or explicitly narrow the task's scope to the three groups and stop
  calling it a split of the whole monolith.

### 16. Task 8 changes retrieval behavior while the evaluation gates are deferred and the recorded retrieval gates failed

- **Важность:** важно
- **Место:** `docs/plan.md` Scope item 5 (lines 18-20), Task 8;
  `docs/RAG_verification_report.md` sections 7-8 (verdict `INCONCLUSIVE`,
  retrieval gates failed).
- **Суть:** the plan defers "RAG evaluation gates, benchmark questions and
  independent judges" and says not to change retrieval thresholds/benchmark
  data, yet Task 8 changes lexical retrieval (FTS query/prefix/DDL), which can
  change recall/MRR and therefore the benchmark metrics. The recorded run
  already shows retrieval gates failing (`recall@10 0.6108` vs `>=0.85`,
  `context_recall 0.6379` vs `>=0.95`, `MRR 0.5147` vs `>=0.60`), and the
  plan has no acceptance check that Task 8 improves or at least does not
  regress retrieval on the existing evaluation set.
- **Доказательство:** `docs/RAG_verification_report.md` section 7 gate table
  and section 8 limitations; `docs/plan.md:18-20, 431-459`.
- **Почему это важно:** a retrieval change without a before/after evaluation
  can silently alter the benchmark and future enablement decisions; the
  plan's scope and its Task 8 acceptance criteria conflict.
- **Рекомендуемое исправление:** either add an explicit retrieval-only
  before/after evaluation check (without changing thresholds/dataset) to Task 8
  acceptance, or defer Task 8 together with the evaluation project and record
  the reason.

### 17. Task 6A has no defined policy for `last_sync_at IS NULL`, new archives, and retry backoff

- **Важность:** важно
- **Место:** `docs/plan.md` Task 6A Implementation step 1/3 (lines 308-329),
  Tests/acceptance (lines 341-349); `service/db_rag.py:48-54`;
  `service/db_schema.py:649-663`.
- **Суть:** the plan adds `last_sync_at TEXT` and selects "enabled/active chats
  whose `last_sync_at` is due", stamps it on success/no-change, and says on
  failure to "record status/error and retry later". Existing rows and newly
  indexed chats have `last_sync_at = NULL`; the plan does not define whether
  NULL means "due immediately" (all existing archives sync at first pass) or
  should use `last_indexed_at` as a fallback/backfill. On failure,
  `last_sync_at` is not updated, so the chat stays due on every pass with no
  backoff/attempt timestamp; "retry later" is not implemented by the stated
  columns. Also `list_enabled_rag_states` already filters
  `status != 'indexing'` (`service/db_rag.py:48-54`), but the plan does not say
  whether failed/stale states are skipped.
- **Доказательство:** `docs/plan.md:308-329, 341-349`;
  `service/db_rag.py:48-54`; `service/db_schema.py:649-663`.
- **Почему это важно:** the sync pass can either stamp/trigger unexpected
  work for every existing chat at rollout, or retry failing chats continuously
  (potentially triggering full rebuilds repeatedly).
- **Рекомендуемое исправление:** define the due predicate explicitly (e.g.
  `COALESCE(last_sync_at, last_indexed_at)` or stamp `last_sync_at` when an
  index/rebuild succeeds, and skip NULL until one interval), add a
  last-attempt/backoff field or per-chat retry rule, and specify which
  `rag_chat_state.status` values are eligible. Add tests for NULL, failed
  retry, and stale state.

### 18. Task 3 progress and cap-note UI changes do not define the payload/i18n contract

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 3 Implementation steps 2-3 (lines 243-250);
  `service/ui_rag.py:260-266, 284-289`; `service/i18n.py:2226-2237, 4215-4224`.
- **Суть:** the current progress callback requires `done`, `total`, `messages`,
  `chunks` (`service/ui_rag.py:260-266`), and `rag.index_progress` renders
  "batch {done} of {total}" (`service/i18n.py:2234-2236`). During paged
  collection the total page count/batch count is not known up front, yet the
  plan only says "make progress updates meaningful during collection and
  chunking without breaking `rag.index_progress` placeholders" without defining
  new payload fields or wording. Similarly, the plan asks to surface a
  truncation/cap note in the UI but does not name the new i18n key or
  placeholders.
- **Доказательство:** `service/ui_rag.py:260-266, 284-289`;
  `service/i18n.py:2226-2237, 4215-4224`; `docs/plan.md:243-250`.
- **Почему это важно:** the implementing agent can pass misleading zeros or
  break the existing placeholders; the UI acceptance criteria are incomplete.
- **Рекомендуемое исправление:** define the progress payload for collection
  and chunking phases (e.g. `phase`, `pages`, `messages`, `chunks`, with
  `total=None`/text variants) and the exact new i18n keys for truncated/cap
  notes in both languages; add UI rendering tests.

### 19. Task 3 full rebuild keeps the whole snapshot in memory; paging alone does not bound memory

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 3 Implementation step 2 (lines 228-246);
  `service/rag_index.py:259-311`; `service/db_rag.py:355-404`.
- **Суть:** the current rebuild stages all normalized messages in memory and
  passes the full `messages` list to `swap_rag_generation` at the end
  (`service/rag_index.py:284-305`, `service/db_rag.py:379-384`). Task 3 removes
  the 2000-message cap for rebuilds, so a large 100-day archive can hold many
  thousands of raw/normalized messages plus chunk data in memory before the
  swap; paging the collector does not by itself reduce that peak unless rows
  are streamed/staged in SQLite.
- **Доказательство:** `service/rag_index.py:259-311`;
  `service/db_rag.py:355-404`; `docs/plan.md:203-246`.
- **Почему это важно:** on a busy chat a full rebuild could cause memory
  pressure in the same process that serves summaries and Telegram updates.
- **Рекомендуемое исправление:** acknowledge the memory cost and either stage
  messages per generation in a temporary/archive table with a final atomic
  swap, or add a bounded batch/staging design; at minimum add a test/limit and
  document the expected scale.

### 20. Task 4's data-model wording overstates current owner scoping and "byte-for-byte" test wording conflicts with VACUUM

- **Важность:** улучшение
- **Место:** `docs/plan.md` Data model clarification (lines 43-55), Task 4
  Tests/acceptance (lines 292-294); `service/db_rag.py:187-238`;
  `service/rag_queue.py:137`.
- **Суть:** the clarification says "every RAG read and write is scoped by
  `owner_id`", but today `count_rag_chunks()` and
  `prune_rag_oldest_chunks()` are global (`service/db_rag.py:187-211`), and
  `prune_all_rag_archives()` intentionally iterates all owners
  (`service/db_rag.py:226-238`); those are exactly the exceptions Task 4
  changes/keeps. Also the acceptance says A's rows are "byte-for-byte
  untouched", but the DB-limit path calls `VACUUM`
  (`service/rag_queue.py:135-137`, `service/db_rag.py:213-224`), which rewrites
  the database file; only the logical rows can be asserted unchanged.
- **Доказательство:** `service/db_rag.py:187-238, 213-224`;
  `service/rag_queue.py:135-137`; `docs/plan.md:43-55, 292-294`.
- **Почему это важно:** the clarification is used to justify the design and
  the test wording could produce a false failure if it compares file bytes
  after VACUUM.
- **Рекомендуемое исправление:** qualify the invariant ("user-facing RAG
  reads/writes; global retention/disk-cap helpers are the explicit
  exceptions") and change the test wording to logical row/content equality
  (counts, texts, hashes, FTS matches).

### 21. Task 6B history invalidation covers only the UI delete path, not all archive deletion/topic paths

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 6B Implementation step 4 (lines 384-388);
  `service/db_schema.py:722-748`; `service/db_chats.py:311-345`;
  `service/ui_rag.py:239-245`; `service/db_rag.py:83-104`.
- **Суть:** the plan says to clear dialog history "when the archive is deleted/
  reindexed or config disables it", but archive rows are also deleted by DB
  triggers on chat deletion and topic change/clear
  (`service/db_schema.py:722-748`), by `delete_chat`, `delete_user`, and
  `delete_rag_owner` (`service/db_chats.py:311-345`,
  `service/db_rag.py:83-104`). The in-memory `RagDialogStore` is not notified by
  SQL triggers; clearing only in `ui_rag.py:239-245` leaves stale history for
  the same `(owner_id, chat_id)` after a chat/topic change or user deletion
  (until TTL/restart). "Reindexed" also needs a distinction between a full
  rebuild (clears?) and queue incremental refresh (probably keeps?).
- **Доказательство:** `service/db_schema.py:722-748`;
  `service/db_chats.py:311-345`; `service/ui_rag.py:239-245`;
  `service/db_rag.py:83-104`.
- **Почему это важно:** stale dialog context can be sent to the provider after
  the archive it referred to was deleted or switched to another topic, which
  is both a correctness and privacy issue.
- **Рекомендуемое исправление:** define all invalidation points (UI delete,
  chat delete, topic change/clear, user delete, full rebuild, config disable)
  and add explicit calls or a versioned key in `RagDialogStore`; state whether
  incremental refresh clears history (recommend no, but document it).

### 22. Task 9's scan-bound rationale and "no Python loop over rows" need qualification for malformed rows and multi-chat queries

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 9 (lines 465-483), Tests/acceptance
  (lines 488-495); `service/rag_query.py:168-171, 217-223`;
  `service/db_rag.py:480-522`; `core/rag/retrieval.py:47-81`.
- **Суть:** the plan says the per-chat chunk cap
  (`BOT_RAG_MAX_CHUNKS_PER_CHAT=1500`) "bounds the scan", but the vector query
  can cover multiple chats when `chat_ids` is not restricted (`ask_archive`
  supports `chat_ids=None`; `tools/rag_eval.py` passes item chat ids, but
  tools/tests can query multiple chats), so the total candidate count can be
  several times 1500 (bounded only by the global DB cap). Also the current
  `rank_vectors` skips individual rows with bad dimensions, non-finite values,
  or zero norm (`core/rag/retrieval.py:63-76`); a single contiguous
  `float32` matrix cannot include malformed rows without a validation/masking
  step, and "no Python loop over rows" cannot mean no per-row validation at
  all.
- **Доказательство:** `service/rag_query.py:168-171, 217-223`;
  `service/db_rag.py:480-522`; `core/rag/retrieval.py:47-81`;
  `docs/plan.md:465-483`.
- **Почему это важно:** the performance rationale may underestimate the worst
  case, and an implementation that blindly reshapes all blobs can fail the
  required bad-dimension/non-finite tests or break the old skip semantics.
- **Рекомендуемое исправление:** state the actual bound per query (per-chat
  cap times number of chats, plus DB cap), and specify how malformed/zero
  rows are masked/skipped before or during matrix construction while
  preserving old ranking and tie order.

### 23. Task 12 should name the actual backup/restore connections and note other direct SQLite writers

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 12 Implementation step 2 (lines 588-590);
  `service/backup.py:190-203, 316, 395`;
  `tools/ops_send.py:49-52, 65-67`; `tools/post_ops.py:59-62`;
  `tools/create_ops_topics.py:59-62, 83-86`.
- **Суть:** the plan says "Align backup/restore connections in
  `service/backup.py` to the same timeout policy where they open the main DB
  (read-only copy probes can keep their explicit `timeout=10`)." In the code,
  `_connect_read()` is used by `export()` to read the main DB with
  `timeout=10` (`service/backup.py:190-203, 316`), while `restore()` opens the
  target with `sqlite3.connect(db_path)` and the default 5 s timeout
  (`service/backup.py:395`). There is no separate "copy probe" in this file;
  the wording is misleading. Also CLI tools that write `settings` in the same
  `bot_service.db` explicitly set `PRAGMA busy_timeout=5000`
  (`tools/ops_send.py`, `tools/post_ops.py`, `tools/create_ops_topics.py`), so
  a 10000 ms policy would leave them on a different value.
- **Доказательство:** `service/backup.py:190-203, 316, 395`;
  `tools/ops_send.py:49-52, 65-67`; `tools/post_ops.py:59-62`;
  `tools/create_ops_topics.py:59-62, 83-86`.
- **Почему это важно:** without naming the exact connections, the
  implementation may leave `restore()` at the default 5 s or duplicate the
  constant; the explicit 5000 ms CLI writers remain inconsistent with the
  stated policy.
- **Рекомендуемое исправление:** use one shared constant for `export()`,
  `restore()`, and `Database.connect()` (read-only probes may keep 10 s if
  they are truly separate), and either align or document the CLI tools'
  `busy_timeout=5000`.

### 24. Task 6A/Task 3 hash normalization and full-rebuild cost need explicit handling

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 3 Implementation step 1 (lines 222-227),
  Task 6A Implementation step 3 (lines 320-329); `core/collect.py:650-656`;
  `core/rag/chunking.py:60-62`; `service/rag_index.py:61-79, 115-126`.
- **Суть:** stored `rag_messages.content_hash` is
  `message_content_hash(text)` where `text` is the stripped archive text from
  `normalize_archive_messages` (`service/rag_index.py:61-79`,
  `core/rag/chunking.py:60-62`), and the collector already has a private
  `_archive_text()` that does that stripping (`core/collect.py:650-656`). The
  plan says to add a public `archive_text(message)` "only if needed" and
  compare hashes, but does not explicitly require reusing `_archive_text` and
  `message_content_hash`; a sync implementation that hashes raw `message.text`
  differently will mark every message changed and trigger full rebuilds. Also
  Task 6A triggers a full paged rebuild for every detected edit/delete; the
  plan does not discuss the cost/alternative of targeted message/chunk updates
  for large archives.
- **Доказательство:** `core/collect.py:650-656`; `core/rag/chunking.py:60-62`;
  `service/rag_index.py:61-79, 115-126`; `docs/plan.md:222-227, 320-329`.
- **Почему это важно:** normalization drift causes false staleness/full
  rebuilds; repeated full rebuilds on every edit can be expensive in reader
  requests and CPU for 100-day archives.
- **Рекомендуемое исправление:** state that sync uses the same
  `_archive_text`/strip and `message_content_hash` path (expose the existing
  helper rather than adding a second normalization), add a round-trip test
  with an unchanged message, and record the full-rebuild cost/alternative
  (targeted update or bounded pass) as an explicit accepted risk.

### 25. Task 1's README reference and top-up-button wording are minor but should be corrected

- **Важность:** улучшение
- **Место:** `docs/plan.md` Task 1 step 4 (lines 146-149), Normative billing
  rules (lines 87-91); `README.md` (RAG section lines 54-68, limitations
  166-169); `service/runner_ui.py:118-131`.
- **Суть:** the plan says README currently says archive questions never spend
  the message quota; the README has no such sentence (the actual stale claims
  are lines 168-169 about edits/deletes and no dialog memory). Also the
  normative rule says a denied finite-quota user gets "a top-up button", but
  `_quota_topup_kb` returns `None` when `cfg.payments_enabled` is false
  (`service/runner_ui.py:118-131`), so the button exists only when payments
  are enabled.
- **Доказательство:** `README.md:54-68, 166-169`; `service/runner_ui.py:118-131`;
  `docs/plan.md:87-91, 146-149`.
- **Почему это важно:** the plan's file-level instructions should point to
  actual text; the billing rule should match the existing payments kill
  switch behavior.
- **Рекомендуемое исправление:** replace the README reference with the actual
  lines 168-169 (covered by Task 6A/6B) and say "top-up button when payments
  are enabled" in the normative rule/UI test.
