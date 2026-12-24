# Audit of `docs/plan.md` (RAG over the chat archive)

Audited: `docs/plan.md`, updated 2026-12-22.
Scope: only the plan's claims, conclusions and implementation pointers were checked
against directly related project artifacts (`service/`, `core/`, `main.py`,
`bot_service.py`, config files, tests, `docs/AlgDescription.md`,
`docs/backup.md`). No application code was changed.

Overall: the plan is directionally sound and mostly consistent with the service
architecture (SQLite WAL, additive schema, mixin DB layout, admin-only rollout,
no new vector service, privacy separation of RAG tables from the CSV backup).
The findings below are concrete mismatches, gaps and unverified assumptions that
should be resolved before implementation. No `критично` finding was confirmed.

---

## Findings

### 1. Backup restore does not recreate empty RAG tables on an existing database

- **Importance:** важно
- **Location:** `docs/plan.md` lines 53-55 and 116-124 (Cleanup and backup)
- **Issue:** The plan says the RAG index is excluded from `backup.TABLE_COLUMNS`
  and that "A restore recreates empty RAG tables; the owner can re-index." This
  is true for a fresh database only. On an existing database, `restore --force`
  deletes only tables listed in `TABLE_COLUMNS`; `rag_*` tables would not be
  touched and would keep old message text, chunks and vectors.
- **Evidence:**
  - `service/backup.py::restore` lines 399-401 delete rows only inside
    `for table in TABLE_COLUMNS`; `events` is deleted explicitly at lines 430-431.
  - `docs/backup.md` lines 204-207 explicitly state: "с `--force` все таблицы из
    снимка и журнал очищаются... Таблицы, которых в снимке нет (`ui_nav`), не
    трогаются."
  - `service/db.py` lines 42-48 execute `SCHEMA` on connect, so a fresh DB gets
    the new tables; an existing DB keeps their old rows.
- **Why it matters:** A restore on an existing DB would silently retain private
  indexed messages that are not represented in the snapshot, and the restored
  state could disagree with the RAG tables. It also makes the plan's stated
  invariant false.
- **Recommended fix:** Make `restore --force` explicitly clear all `rag_*` tables
  (state, messages, chunks, FTS), or document and test the intended behavior.
  Update `docs/backup.md` alongside the plan, because it is the canonical format
  document and currently lists only `ui_nav` as a non-snapshot table. Add tests
  for restore into both a fresh DB and an existing DB with RAG rows.

### 2. `collect_messages` does not support the required fields or the incremental cursor

- **Importance:** важно
- **Location:** `docs/plan.md` lines 80-93 (`rag_messages`), 128-143 (Chunking),
  165-173 (Indexing job)
- **Issue:** The plan says the collector output is the input, but the existing
  collector returns only `sender` (a display-name string), `text`, `date`,
  `message_id`, `reply_to`. It has no `sender_id`, `permalink` or `topic_id`,
  which the proposed `rag_messages` schema requires. It also has no
  `last_message_id`/`min_id` parameter, so "collect ... from `last_message_id`
  forward" cannot be done through this path as written. The collector additionally
  loads reply-parent messages (up to 50) and appends them to the result; in an
  incremental job this can re-include old messages outside the cursor window.
- **Evidence:**
  - `core/collect.py::collect_messages` signature line 402: only `hours`, `days`,
    `limit`, `range_start`, `range_end`, `time_range_start`, `time_range_end`,
    `client`, `forum_topic_id`.
  - Returned dict keys: lines 466-472, 499-505, 524-530, 567-573, 608-614
    (`sender`, `text`, `date`, `message_id`, `reply_to`).
  - `_iter_source` line 252 calls `reader.iter_messages(chat_id)` without
    `min_id`; forum topics are capped by `TOPIC_READ_LIMIT = 500` (lines 274,
    293, 309-311).
  - Parent re-loading: lines 589-615.
- **Why it matters:** The indexing job cannot populate the declared schema or
  resume incrementally using the stated collector seam without a hidden
  second collector implementation; parent re-loading would also make cursor
  semantics and batch caps non-deterministic.
- **Recommended fix:** Specify an indexing adapter/collector that either extends
  the existing collector with a cursor parameter and structured message fields,
  or reuses the existing reader/`_iter_source` seam directly while capturing
  `sender.id`, permalink (public username vs `t.me/c/<id>/<msg>`), and the
  indexed `topic_id`. Decide explicitly whether reply parents outside the
  requested window are stored; do not silently include them in an incremental
  batch.

### 3. Excluded-user/noise rules are not applied by the collector

- **Importance:** важно
- **Location:** `docs/plan.md` lines 90-93 (rag_messages)
- **Issue:** The plan says the collector output is the input and that the archive
  must respect the same excluded-user rules as the summary pipeline. In the
  current code, excluded users and noise are filtered later, in
  `optimize_messages`, not in `collect_messages`. The summary rule also keeps
  excluded parent messages when another message replies to them, and drops
  short/noise messages; the plan does not define how these exceptions map to an
  archive that stores raw messages.
- **Evidence:**
  - `core/collect.py::optimize_messages` lines 108-139 applies
    `core.excluded_users`/per-user `excluded_users`, keeps referenced parents
    regardless of the filter (lines 115-123), and drops `is_noise_message`
    (lines 131-133).
  - Per-chat lists are loaded by `service/runner.py` lines 998-999 via
    `db.list_filters(owner_id, chat_id, "excluded"/"priority")`.
  - `collect_messages` itself has no excluded-user or noise filtering.
- **Why it matters:** Without an explicit filtering step, excluded users'
  messages (and noise) would be stored and potentially returned in answers,
  contradicting the stated rule and the summary privacy expectations.
- **Recommended fix:** Add an explicit normalization/filter stage in
  `service/rag_index.py` using the per-chat `filters` table (or state that RAG
  intentionally ignores the summary noise filter and keeps raw messages).
  Define the behavior for excluded reply parents and test it.

### 4. Topic changes and `rag_chat_state` cleanup are missing from the cleanup rules

- **Importance:** важно
- **Location:** `docs/plan.md` lines 73 (topic_id) and 116-124 (Cleanup and backup)
- **Issue:** The plan states that a topic change requires a rebuild, but the
  cleanup section only covers deleting/disabling a chat's archive and chat
  removal. Changing or clearing the topic pin is a normal UI action and would
  leave an index built from the old topic (or whole chat) still marked ready.
  The cleanup list also names messages, chunks and FTS rows but omits the
  `rag_chat_state` row itself.
- **Evidence:**
  - `service/ui.py` lines 1525 and 1546 call `db.set_chat_topic(...)` when a
    topic is set or cleared.
  - `service/db_chats.py::set_chat_topic` lines 235-251 updates
    `chats.topic_id/topic_title`; no RAG hook exists or is planned.
  - `docs/AlgDescription.md` lines 87-114 document that the topic pin is read by
    every run path.
- **Why it matters:** A user who changes the topic can receive answers grounded
  in the wrong conversation while the UI shows the index as current.
- **Recommended fix:** Invalidate/delete the chat's RAG state and rows (or mark
  `needs_reindex`) whenever `chats.topic_id` changes, including clearing it to
  the whole chat. Include `rag_chat_state` in deletion/trigger cleanup and add
  tests for topic set, topic clear, archive disable/delete.

### 5. Chat removal has more than one path; the trigger option is the safe default

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 120-122 (Cleanup and backup)
- **Issue:** The plan says all chat-removal paths must call a cleanup hook, or
  use an `AFTER DELETE` trigger on `chats`. The concrete removal paths are
  already at least three, and one is outside the chat UI; an incomplete hook
  list would leak RAG rows.
- **Evidence:**
  - `service/db_chats.py::delete_chat` deletes from `chats` at line 343 (UI path
    `service/ui.py` line 1419).
  - `service/db_outreach.py::delete_outreach_target` deletes from `chats` at
    lines 117-120 (campaign plan cleanup).
  - `service/db_users.py::delete_user` deletes the user's `chats` rows in the
    loop at lines 103-107 (admin user deletion path, `service/ui.py` line 4721).
- **Why it matters:** Missing any path leaves orphaned raw messages/chunks and
  vectors after a chat or user is removed.
- **Recommended fix:** Prefer the `AFTER DELETE` trigger on `chats` keyed by
  `(owner_id, chat_id)` to delete `rag_chat_state`, `rag_messages`, `rag_chunks`
  and FTS rows, or explicitly cover all three paths and add a test for each.
  (SQLite triggers fire on all `DELETE FROM chats` statements regardless of the
  caller, which matches the plan's own fallback suggestion.)

### 6. Reusing `RunnerState.in_flight` with owner ids can break the shutdown drain

- **Importance:** важно
- **Location:** `docs/plan.md` lines 177-180 (Concurrency and shutdown)
- **Issue:** The plan says to run indexing through existing run guards and
  `RunnerState.in_flight` so the graceful-shutdown drain waits for it. In the
  current implementation `in_flight` is a `set` of `owner_id` integers used by
  summary runs. If an indexing job for the same owner adds/discards the same
  `owner_id`, the two jobs collide: one finishing removes the id while the other
  is still running, and `wait_for_running` stops waiting. Adding indexing to
  `active_summaries` would instead hit the one-summary-per-owner queue/refusal
  semantics. There is also no existing per-reader job lock for the stated "one
  indexing job per reader account" rule.
- **Evidence:**
  - `service/runner.py` lines 79-84: `active_summaries`, `in_flight`,
    `publish_in_flight` are plain sets.
  - `run_for_owner` lines 519-534: `in_flight.add(owner_id)` /
    `discard(owner_id)`.
  - `active_summaries` guard lines 899-928; `wait_for_running` lines 1588-1605
    loops while `runner_state.in_flight` is truthy.
- **Why it matters:** A restart can close reader sessions while an index job is
  still running (corrupting/aborting it), or indexing can block the owner's
  summaries unexpectedly.
- **Recommended fix:** Use a distinct slot/key space for indexing (for example
  `index_in_flight: set[(owner_id, chat_id)]`), include it in
  `in_flight_counts`/`wait_for_running`, and keep a separate per-reader lock.
  Do not reuse `active_summaries` for indexing.

### 7. Chunker version and rebuild semantics are not represented consistently

- **Importance:** важно
- **Location:** `docs/plan.md` lines 95-107 (`rag_chunks`) and 139-143 (Chunking)
- **Issue:** The plan says the chunk key includes a chunker version, message ids
  and content hashes and that this "forces a rebuild after a chunking change",
  but the table has no `chunker_version` column and its unique key is only
  `(owner_id, chat_id, content_hash)`. If the version is folded into
  `content_hash`, new chunks get new hashes while old chunks remain; retrieval
  does not filter by version, so stale old chunks can be returned alongside new
  ones. The plan also says "On failure, keep the previous committed index" while
  "Reindex rebuilds the chat snapshot"; it does not say whether old rows are
  deleted before a rebuild (which would lose the old index on failure) or how a
  successful rebuild swaps atomically. Per-batch commits plus cursor updates are
  also described as separate steps; the transaction boundary should be explicit.
- **Evidence:** Plan lines 107, 139-140, 142-143, 169-173; schema description
  lines 95-107; no existing code for RAG.
- **Why it matters:** After a chunker change or a failed reindex the index can
  contain duplicate/stale chunks, or lose the previous working index. The
  "idempotent" claim is only true if the hash inputs and replacement rules are
  defined.
- **Recommended fix:** Add `chunker_version` to `rag_chunks`, include
  `chunker_version`, message ids and message content hashes in the chunk key
  definition, and define retrieval filtering/deletion of old versions. Specify
  that a reindex builds a new generation/staging snapshot (or a single
  transaction) and swaps only on success; state that chunk+FTS+cursor updates
  for a batch are committed atomically.

### 8. Privacy statement omits that all indexed text is sent to the embedding provider

- **Importance:** важно
- **Location:** `docs/plan.md` lines 145-158 (Embeddings) and 267-269 (Cost and
  privacy controls)
- **Issue:** The plan says "retrieved fragments are sent only to the configured
  model provider." In fact indexing must send every indexed chunk's text to the
  embedding provider in batches, not only retrieved fragments; that is a second
  external transfer and may be a different provider from the chat-answer model.
  The UI disclosure requirement ("The UI states this before the first index")
  does not say what must be disclosed.
- **Evidence:** Plan lines 145-158 describe batching all chunks through the
  embedding seam; lines 267-269 make the narrower retrieved-fragments statement.
  Existing provider endpoints are external (`core/config.py` lines 41-47), and
  secrets/config are described as separate in the plan lines 151-152.
- **Why it matters:** Users consenting to local indexing may not expect all
  message text to leave the server for embeddings; the privacy statement is
  materially incomplete.
- **Recommended fix:** State explicitly that indexing uploads all indexed chunk
  text to the configured embedding provider, and answers upload retrieved
  fragments (plus question) to the chat model provider. Name both providers in
  the pre-index disclosure and in the privacy section; make clear whether the
  embedding provider can differ from the role model provider.

### 9. `PROMPT.txt` is not editable at runtime

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 362-363 (Open decisions)
- **Issue:** The open decision asks whether `RAG_PROMPT.txt` should be editable
  at runtime "like `PROMPT.txt`", then assumes tracked, restart-loaded. The
  premise is wrong: `PROMPT.txt` is read once at module import and has no
  runtime reload path. The plan's assumption ("tracked, restart-loaded") matches
  the actual behavior of `PROMPT.txt`.
- **Evidence:**
  - `core/config.py` lines 346-349: `ANALYSIS_PROMPT =
    load_prompt_from_file(PROMPT_FILE)` at import time.
  - `core/files.py::load_prompt_from_file` lines 52-71 simply reads the file when
    called; no watcher/reload/admin editor was found by search.
- **Why it matters:** The decision framing could lead to implementing a runtime
  reload mechanism for `RAG_PROMPT.txt` under a false assumption of parity, or
  to expecting edits to `PROMPT.txt` to take effect without restart.
- **Recommended fix:** Reword the open decision: both prompts are currently
  restart-loaded; decide whether `RAG_PROMPT.txt` should add a new hot-reload
  mechanism or follow the existing restart-loaded pattern.

### 10. Embedding provider/model placement contradicts the `MODEL_CONFIG.txt` convention

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 151-152 (Embeddings), 256 (flags), and
  284-285 (Code placement)
- **Issue:** The plan puts embedding provider/model (non-secret knobs) in
  `BOT_CONFIG.txt`, while the repository convention is that all model/provider
  parameters live in `MODEL_CONFIG.txt` and `BOT_CONFIG.txt` is for service
  flags/limits. The proposed flags `RAG_ENABLED` / `RAG_ADMIN_ONLY` also lack the
  `BOT_` prefix used by all existing tracked service flags, and new keys must be
  added to `SERVICE_SETTING_KEYS` or `load_settings` will ignore them.
- **Evidence:**
  - `MODEL_CONFIG.txt` lines 1-12: "All MODEL / TEMPERATURE / REASONING_EFFORT /
    CHUNK_MAX_CHARS live here, per provider."
  - `BOT_CONFIG.txt` lines 1-12: "Модель и её параметры — по-прежнему в
    MODEL_CONFIG.txt."
  - `chatsum.env.example` lines 13-16: model parameters live in
    `MODEL_CONFIG.txt` per provider.
  - `service/config.py` lines 32-119 define `SERVICE_SETTING_KEYS`; lines 123-149
    load only known keys.
- **Why it matters:** Splitting model settings into a second file contradicts the
  documented operational convention and makes the `/model`/model-management
  picture harder to reason about; unprefixed flags would be ignored by the
  existing loader.
- **Recommended fix:** Put embedding provider/model/dimension/endpoint settings
  in `MODEL_CONFIG.txt` (new section) per the existing convention; keep
  `RAG_ENABLED`/`RAG_ADMIN_ONLY` and retrieval/indexing limits in `BOT_CONFIG.txt`
  as `BOT_RAG_*` keys registered in `SERVICE_SETTING_KEYS` and `Config`. Update
  the Code placement section accordingly.

### 11. UI wiring and menu visibility do not match the existing UI architecture

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 242-258 (UI and access)
- **Issue:** The plan says to add `service/ui_rag.py` and "include its router from
  the existing UI wiring", and to make `/ask` visible only when the flag is on
  and the user is allowed. The codebase has a single `Router` built in
  `service/ui.py::build_router`; `service/ui_*.py` files are helper modules mixed
  into that router, not separate routers. The bot command list is a static
  `MENU_COMMANDS` registered globally per language at startup; Telegram does not
  vary it per user without per-chat command scopes. Only the inline main-menu
  keyboard is per-user (`main_menu_kb(is_admin, ...)`). An existing test asserts
  the exact `MENU_COMMANDS` list, so adding `/ask` will require updating it.
- **Evidence:**
  - `service/ui.py` line 324 creates the only `Router`; `bot_service.py` lines
    382-386 include it once.
  - `service/ui_profile.py` lines 27-36 (`MENU_COMMANDS`), lines 68-89
    (`setup_menu` calls `set_my_commands(language_code=...)`).
  - `service/ui_keyboards.py` lines 23-60 (`main_menu_kb`).
  - `tests/test_bot_service.py` lines 15136-15139 assert the exact command list.
- **Why it matters:** "Include its router" points at a wiring mechanism that
  does not exist, and the visibility requirement for `/ask` cannot be satisfied
  for the bot command menu as described without extra Bot API scope work.
- **Recommended fix:** State that handlers are added to `ui.build_router` (or a
  sub-router explicitly included in `bot_service.py`). Clarify visibility: the
  inline menu button can be conditional on flag/admin; the `/ask` handler must
  gate access; either register `/ask` globally (with handler-side gate) or use
  per-chat command scopes. Update the `MENU_COMMANDS` test if `/ask` is added to
  the global list.

### 12. "Model change marks the chat for rebuild" has no representation in the state model

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 75 (`status`), 155-156 (Embeddings), and
  254-255 (UI)
- **Issue:** The plan says a model change marks the chat for rebuild and the UI
  shows "needs reindex", but `rag_chat_state.status` is only
  `idle | indexing | failed`. The mismatch can be derived from
  `embedding_model != current model`, but "marks" is not defined; if it is
  intended as a stored flag, it is missing. The plan should also state what
  retrieval does meanwhile (old vectors ignored, lexical still active).
- **Evidence:** Plan lines 75, 155-156, 254-255; schema description lines 68-78.
- **Why it matters:** Implementers could leave a stale model index shown as
  ready, or accidentally query mixed vectors; the UI state rule needs one
  deterministic source.
- **Recommended fix:** Either add `needs_reindex` to the status enum/state
  table, or explicitly derive it from `rag_chat_state.embedding_model` and the
  configured model and test that derivation; document lexical fallback while
  vectors are ignored.

### 13. Claim about `summaries` table is imprecise

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 35-37 (Key decisions #1)
- **Issue:** The plan says the `summaries` table stores delivery artifacts, "not
  a searchable text body". It is true there is no normalized searchable body,
  but `summaries.pub_payload` stores the JSON snapshot of delivered rich
  messages (which can contain the summary text), and `file_path` points to saved
  reports. The conclusion to index raw messages is still valid because summaries
  are lossy and lack message-level citations.
- **Evidence:**
  - `service/db_schema.py` lines 475-496: `summaries` has `links`, `file_path`,
    `pub_payload`; comment lines 480-482 say `pub_payload` is the JSON of what
    the publish button posts (delivered rich messages, links, files).
  - `service/backup.py` lines 327-330 exports `summaries.pub_payload` separately;
    `tests/test_bot_service.py` fixture around line 17238 stores
    `{"rich_parts": ["<p>hi</p>"]}`.
- **Why it matters:** Minor factual overstatement; it does not change the chosen
  architecture, but the document should not claim the table has no summary text
  at all.
- **Recommended fix:** Reword to "stores delivery artifacts (links, report file
  paths and a JSON publish snapshot), not a normalized searchable text corpus
  with message-level provenance."

### 14. "60k-character summary chunker" is inaccurate

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 130-131 (Chunking)
- **Issue:** The plan says not to reuse "the 60k-character summary chunker".
  `60000` is only the fallback constant; the summary path uses per-provider
  `chunk_max_chars` from `MODEL_CONFIG.txt`, which in the tracked config is
  40k–100k characters.
- **Evidence:**
  - `core/config.py` lines 260-275: `DEFAULT_CHUNK_MAX_CHARS = 60000` is a
    fallback.
  - `main.py` lines 554 and 614 use `model_config['chunk_max_chars']`.
  - `core/generation.py` lines 195-225 load per-provider chunk limits;
    `MODEL_CONFIG.txt` lines 23, 37, 56, 71, 77 set Gemini 40000, OpenRouter
    80000, OpenCode 100000, TokenHarbor 100000, NVIDIA 40000.
- **Why it matters:** The reason for a separate RAG chunker is granularity
  (about 3,000 chars / 20 messages / 2-message overlap and message-level
  citations), not a fixed 60k limit. The wording is stale and could mislead
  sizing/tuning.
- **Recommended fix:** Say "do not reuse the summary chunker
  (`split_messages_by_chars`, large per-provider character budgets 40k–100k in
  the tracked config)"; keep the RAG-specific chunking rationale.

### 15. Scale gate threshold is not backed by measurement; exact scan risk is unconfirmed

- **Importance:** вопрос
- **Location:** `docs/plan.md` lines 209-216 (Scale gate)
- **Issue:** The plan asserts exact cosine scan is acceptable up to roughly 50k
  chunks and targets p95 < 1.5 s excluding the LLM, but no benchmark or
  dependency for fast numeric scanning exists yet. This is an unconfirmed
  assumption, not a proven error: the plan does require a synthetic benchmark,
  but the 50k threshold is stated before measuring. There is no `numpy`/`scipy`
  in `requirements.txt`/`requirements.lock`; pure-Python float32 unpacking and
  dot products over 50k × embedding-dimension vectors may exceed 1.5 s, and the
  VPS DB is on an HDD (`service/db_schema.py` lines 10-12 note the HDD and WAL
  tuning). Memory for 50k × 1536 float32 is about 300 MB of blobs.
- **Evidence:** `requirements.txt` (no numeric library); `requirements.lock`
  (no numpy/scipy/sqlite-vec); `docs/plan.md` lines 209-216.
- **Why it matters:** If the threshold is wrong by a factor, the "no new service"
  decision may fail on latency earlier than planned; choosing `sqlite-vec` or
  adding a numeric dependency later is easier if measured in the spike/early
  benchmark.
- **Recommended fix:** Treat the 50k/1.5 s numbers as a hypothesis to validate in
  the Phase 1 spike or an early synthetic benchmark with the chosen embedding
  dimension; lower the threshold or plan a numeric dependency/vector index if
  measured latency exceeds the budget.

### 16. Answer language, refusal wording and "factual claims" detection are underspecified

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 10-16 (Goal), 218-240 (Answer generation and
  citations)
- **Issue:** The goal promises an answer in the user's language and an explicit
  refusal wording, but the answer section does not say how the user's language
  reaches the prompt (the existing service resolves it via
  `i18n.lang_for_user`) or how the exact refusal wording is localized. It also
  says to reject an answer that "contains factual claims but no valid citation"
  without defining a deterministic rule for detecting factual claims; that could
  produce inconsistent refusals or let uncited claims through.
- **Evidence:** `docs/plan.md` lines 13, 218-240; `service/i18n.py` lines 91-104
  (`lang_for_user`), used e.g. in `service/runner.py` line 989; no RAG code
  exists yet.
- **Why it matters:** Without a language parameter and deterministic validation
  rule, the promised behavior depends on model compliance, and tests cannot pin
  the refusal/citation behavior reliably.
- **Recommended fix:** Specify passing the resolved user language (and the
  localized refusal text) into prompt assembly/validation, and define the rule
  for "factual claim without citation" (for example: any non-empty answer other
  than the exact localized refusal must contain at least one valid `[S#]`, or
  treat all non-refusal content as needing a citation). Add tests for both
  languages.

### 17. Embedding token accounting is not specified enough to implement

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 157-158 (Embeddings)
- **Issue:** "Record embedding token usage where the existing usage accounting
  permits" leaves the mapping open. The existing `token_usage` table is keyed by
  `(tg_user_id, day)` and has `runs`, prompt/completion/total tokens and errors;
  the campaign probe already books model calls with `runs=0`. The plan should say
  whether indexing/query embedding usage is recorded there (and under which
  owner/day), or in a separate table, and what to do when the embedding provider
  returns no usage counters.
- **Evidence:** `service/db_schema.py` lines 463-473; `service/db_journal.py`
  lines 144-164 (`add_token_usage`); `service/outreach.py` lines 923-934 (probe
  accounting with `runs=0`); `docs/plan.md` lines 157-158.
- **Why it matters:** Without a defined sink, embedding costs can become
  invisible or accidentally count as summaries in the admin panel.
- **Recommended fix:** Specify the exact accounting path (for example
  `add_token_usage(owner_id, day_key, prompt_tokens=..., total_tokens=...,
  runs=0)` or a dedicated `embedding_usage` table), and define fallback behavior
  when the provider omits usage.

### 18. Implementation pointers / completeness details

- **Importance:** улучшение
- **Location:** `docs/plan.md` lines 160-168 (Indexing job), 273-288 (Code
  placement), 334-337 (Spike)
- **Issue:** Several small pointers do not match the current layout:
  - The topic is not resolved through `service/engine.py`; it lives on
    `chats.topic_id` and is read via `db.get_chat_topic` (and chat rows), while
    `engine.py` resolves chat/reader/membership.
  - Adding a `RagQueries` mixin requires adding it to the `Database` base list in
    `service/db.py` (line 36), which is not mentioned in Code placement.
  - The FTS5 table is planned inside `db_schema.py`; `Database.connect` executes
    `SCHEMA` unconditionally (lines 42-48). The Phase 1 spike covers FTS5
    availability, but the plan states a stop rule only for a missing embedding
    endpoint; if FTS5 is unavailable, merging the schema would break service
    startup even with RAG disabled. Local verification here shows SQLite 3.46.1
    with `ENABLE_FTS5`, but the deployed environment must be checked and the
    failure rule stated.
  - The plan relies on "existing Telegram-safe delivery helpers" for long
    answers; the available splitter is `main._split_telegram_html` (line 328),
    which splits on newlines, and `BotApiPublisher._split` (private, lines
    546-560) handles long single lines. Name the public helper or plan to expose
    one.
- **Evidence:** `service/db_chats.py` lines 253-266; `service/runner.py` lines
  218/746 etc.; `service/db.py` lines 36, 42-48; `core/render.py` lines 328-344;
  `service/publisher.py` lines 546-560; `docs/plan.md` lines 334-337.
- **Why it matters:** These are small but concrete implementation traps that can
  cause avoidable wiring/startup/delivery defects.
- **Recommended fix:** Update the pointers: topic via `db.get_chat_topic`/chat
  row, add `RagQueries` to `Database` in `service/db.py`, define FTS5-unavailable
  behavior (and consider gating FTS DDL on support/feature), and name/expose the
  answer-splitting helper.

---

## Verified claims (for contrast)

The following claims in the plan were checked and are accurate as of this audit:

- SQLite is opened with WAL mode (`service/db_schema.py` line 9; executed on
  connect in `service/db.py` lines 42-48).
- `SCHEMA` uses `CREATE TABLE IF NOT EXISTS`, so new tables are additive on
  connect (`service/db_schema.py`; `service/db.py` lines 42-48).
- The database layer already uses mixins on `Database` (`service/db.py` line 36).
- `summaries` has no normalized searchable text column (but see finding 13).
- `TOPIC_READ_LIMIT = 500` exists for forum-topic reads (`core/collect.py` lines
  271-274).
- `PROMPT.txt` is tracked and loaded at import (`core/config.py` lines 346-349);
  see finding 9 for the runtime-editability wording.
- The HTML-safety test rejects raw `<` in i18n catalogs and both ru/en catalogs
  must have the same keys (`tests/test_bot_service.py` lines 16782-16876).
- The existing test suite is run through `./venv/bin/python -m pytest -q
  tests/test_bot_service.py` (single pytest entry at the end of
  `tests/test_bot_service.py`), matching the plan's verification command.
- No RAG implementation exists in the repository yet (targeted search found no
  `rag_*`/embedding code), matching "no code written yet".
