# RAG implementation report

Date: 2026-12-22.
Scope: `docs/plan.md` — RAG over opted-in chat archives.

## What was done

- **Config and profile**
  - Added the RAG embedding profile to `MODEL_CONFIG.txt` (`RAG_EMBEDDING_*`,
    `RAG_CHUNKER_VERSION`) and parsing/rewrite preservation in
    `core/config.py` / `core/generation.py`. `/model` rewrites keep the profile.
  - Added `BOT_RAG_*` flags and hard limits to `BOT_CONFIG.txt`,
    `SERVICE_SETTING_KEYS`, `Config.from_env`, the redacted `Config.__repr__`.
    Defaults: feature off, admin-only, 1 ONNX thread, batch 16, chunk target
    375 tokens, final 10 chunks, query cap 500, answer cap 1200 tokens.
- **Storage**
  - Added `rag_chat_state`, `rag_messages`, `rag_chunks` and gated
    `rag_chunks_fts` + cleanup triggers in `service/db_schema.py`.
  - Added `service/db_rag.py` mixin (`RagQueries` on `Database`): archive
    CRUD, atomic batch store, generation swap/discard, message pruning on
    successful rebuild, owner/chat/date filters, lexical and vector candidate
    queries, context windows and coverage stats.
  - FTS5 support is probed on connect and on backup restore; a build without
    FTS5 still starts and lexical retrieval degrades safely.
  - Triggers invalidate RAG rows on chat deletion (manual delete, campaign
    target deletion, user deletion) and on topic set/change/clear, including
    FTS rows.
  - `service/backup.py::restore --force` explicitly clears all RAG tables and
    FTS before import; `rag_*` tables stay out of `TABLE_COLUMNS`. Updated
    `docs/backup.md`.
- **Collection, chunking, embeddings**
  - Added `core.collect.collect_archive_messages`: structured sender id/name,
    permalink, `reply_to`, topic id, `min_id` cursor, period/limit reads, flood
    wait retry, same reader/`_iter_source` seam, no automatic reply-parent load.
  - Added `service/rag_index.py` normalization/filter stage: per-chat excluded
    users with global fallback, no summary noise filter, excluded replies never
    stored (only id kept in `reply_to`).
  - Added pure `core/rag/chunking.py`: tokenizer-aware chunking, 2-message
    overlap, max 20 messages, continuation pieces for long messages, stable
    hashes including chunker version/message ids/content hashes.
  - Added `core/embeddings.py`: local ONNX Runtime encoder with E5 prefixes
    from the profile, mean/CLS pooling, attention mask, L2 normalization,
    packed float32 vectors, manifest checksum/revision/variant/dimension
    validation, lazy single session, single-worker executor + semaphore,
    bounded batches and warm-up.
  - Added `tools/rag_model.py` download/verify helper (manifest with hashes,
    no model in git or backup) and ignored `models/` in `.gitignore`.
- **Indexing**
  - `service/rag_index.py::run_index_job`: resolves chat/reader/membership via
    `service/engine.py`, reads topic via `db.get_chat_topic`, full rebuild into
    a new generation with atomic swap, incremental cursor only on committed
    batches, retry after failure, discard failed generation, per-chat and
    per-reader concurrency guards, throttled progress, local embedding logs
    without message text/vectors and no token-ledger billing.
  - Extended `RunnerState` with `index_in_flight` and per-reader locks;
    `in_flight_counts`/`wait_for_running` and shutdown drain include indexing
    without touching summary slots.
- **Retrieval, answers, UI**
  - Added pure `core/rag/retrieval.py`: quoted FTS query builder, exact cosine
    ranking, RRF (k=60), overlap dedupe, chat diversification, context cap.
  - Added `core/rag/answer.py` + `RAG_PROMPT.txt`: numbered evidence prompt,
    untrusted chat data rule, localized refusal/language, deterministic
    citation validation (unknown markers removed, uncited answers refused,
    exact refusal accepted).
  - Added `service/rag_query.py`: owner-scoped hybrid retrieval, stale-vector
    fallback to lexical, no model call without evidence, existing role/provider
    path, `runs=0` MSK token ledger, documented character-estimate fallback,
    HTML-safe rendering with citation links built from stored ids.
  - Added public `core.render.split_telegram_html` (used by publisher and RAG).
  - Added `service/ui_rag.py` registered in `ui.build_router`: the question
    button is in each chat's own menu, so a question searches that chat's whole
    archive without a filter screen; answer is a `<tg-spoiler>` with linked
    source quotes under it. Admin-only rebuild/delete index screens remain;
    new ru/en i18n keys. `/ask` was not added to `MENU_COMMANDS`.
  - RAG is enabled for all chats by default; the first successful summary
    enqueues a full archive build and later ones an incremental refresh through
    `service/rag_queue.py` (one low-priority worker, duplicate enqueue
    coalescing, pauses between batches while summaries are in flight).
  - Added archive limits executed by the queue worker: per-chat chunk cap
    (`BOT_RAG_MAX_CHUNKS_PER_CHAT=1500`), global SQLite cap
    (`BOT_RAG_DB_MAX_MB=500`, prune oldest chunks + VACUUM when crossed), age
    retention (`BOT_RAG_RETENTION_DAYS=100`). Campaign/outreach chats
    (`chats.campaign`) are never archived.
  - Added `tools/rag_eval.py` offline evaluation harness (recall@10, MRR,
    citation/refusal rates, latency, lexical/vector/hybrid modes).
  - Wired `LocalEmbedder` warm-up/shutdown into `bot_service.py`; missing or
    invalid model logs a clear error and leaves lexical-only mode instead of
    crashing.
  - Updated `requirements.txt` / `requirements.lock` with `numpy`,
    `onnxruntime`, `tokenizers` (no `torch`/`transformers`).
- **Tests**
  - Added RAG groups to `tests/test_bot_service.py`: config/profile rewrite,
    chunking/overlap/long message/hash, collector cursor/fields, embeddings
    (prefixes, pooling, normalization, truncation, validation, missing model,
    tampered manifest, single worker, optional real-model smoke), DB/FTS5/
    owner isolation/generation cleanup/topic invalidation/all chat deletion
    paths/backup restore, retrieval/RRF/dedupe/diversity, indexing rebuild/
    incremental/failure/resume/concurrency/drain/no billing, answers/citations/
    escaping/links/no-evidence/refusal/language, token usage with `runs=0` and
    estimate fallback, UI gates/menu visibility/chat-card button.

## Checks run

- `./venv/bin/python -m pytest -q tests/test_bot_service.py` → **passed**
  (`1 passed, 3 warnings in 221.08s`; warnings are existing Pydantic
  `model_fields` deprecation notices in `htmlsafe.py`).
- Targeted `BOT_TESTS_ONLY=test_rag ...` → passed.
- Optional local model smoke `BOT_RAG_LOCAL_SMOKE=1 ...` → passed against the
  quantized `models/multilingual-e5-small/model_int8.onnx` (Russian query
  ranked the relevant passage first).
- `tools/rag_model.py --verify-only` → manifest checksums and profile verified;
  `model_int8.onnx` (113 MB) is the active model under gitignored `models/`.
  It is produced by `tools/rag_model.py` from the upstream fp32 ONNX with
  dynamic int8 quantization; the AVX512-only upstream file is not used.
- `tools/rag_eval.py` CLI smoke with an empty evaluation set → valid report;
  `--help` OK. A synthetic end-to-end run (temporary DB, 10 Russian messages,
  real E5 embeddings, 2 chunks) through `run_index_job` + `tools/rag_eval.py`
  in retrieval-only mode gave recall@10 = 1.0 and MRR = 0.364 in all three
  modes (hybrid/lexical/vector); warm query latency p50 ≈ 0.075 s, while the
  first query in a fresh process includes ~12 s model load (the service warms
  up at startup when enabled).
- Production interpreter check: `./venv/bin/python` is Python 3.14.4 with
  SQLite 3.46.1, `ENABLE_FTS5=1`, and a live in-memory FTS5 `MATCH` query
  succeeded on Russian text.
- FTS5 confirmed in workspace SQLite `3.46.1`
  (`sqlite_compileoption_used('ENABLE_FTS5') == 1`).
- Real ONNX benchmark in workspace (3 vCPU, ~8 GB RAM):
  - `model_int8.onnx`: load ~2.3 s, query embed ~0.07 s, batch 16 ~0.26 s for
    one small chunk; similarity rankings on Russian smoke questions matched
    fp32, with scores within ~0.01.
  - fp32 `model.onnx` (comparison only, removed from the model directory):
    load ~7.7 s, query ~0.11 s, batch 16 ~15.4 s, 50k×384 cosine scan ~0.007 s,
    peak RSS ~1.25 GB.
  - The upstream AVX512 `qint8_avx512_vnni` was not used: the CPU has no
    AVX512 flags; `model_int8.onnx` is a dynamic int8 build that runs on
    AVX2/SSE.
- `git diff --check` clean.

## Real RAG evaluation baseline (2026-12-24)

Scope: first real retrieval-only evaluation against a copy of the production
database (`bot_service.db` copied to `/tmp/opencode/rag_eval/eval.db`), owner
`2000000001`, 7 indexed chats (~13.8k messages, 3023 chunks), embedding profile
`intfloat/multilingual-e5-small` (`model_int8.onnx`, fingerprint
`4dfe8acb08ebf571eb6152d15f59180f`, chunker `1`).

### Evaluation set

Stored outside the repository because it contains private chat question texts
and message ids: `/tmp/opencode/rag_eval/questions.json` (temporary path; do
not commit). 40 Russian questions in the schema consumed by `tools/rag_eval.py`
(`question`, `gold_message_ids`, `answerable`, `chat_ids`, `lang`, plus
auditing fields `kind`, `gold_text`):

- 30 answerable (75%): paraphrase 10, fact 9, date 4, discussion 4, name 3;
  every gold id exists in the named chat and its `gold_text` was verified as an
  exact substring of `rag_messages.text`.
- 10 unanswerable (25%): exact office address and bootcamp price for
  «Просто Devops», Hyperliquid taker/maker fee, `$VAR` contract address,
  Windows 12 release/requirements, season 3 of «Атака титанов», BTC price at
  24.12.2026 12:00 MSK, Cursor Pro price, BTC halving date/block, Artemis III
  date; checked against FTS5/LIKE searches of the indexed snapshot.
- All 7 indexed chats are covered; answerable questions are scoped to one chat
  (matching the current per-chat UI), except two unanswerable questions scoped
  to all chats.

### Harness fixes made before the run

- `recall@10`/`hit@10`/`MRR` now use the top-10 **retrieved chunks** matched
  by their stored `message_ids`; the previous code used the first 10 expanded
  source messages (effectively one chunk). Added `context_recall` for whether
  gold appears anywhere in the expanded evidence passed to the model.
- Rows now record `answer` and full `sources` with `[S#]` number, text,
  metadata and a `cited` flag, so manual answer/citation grading is possible.
- `local_embedder` is warmed up before timed questions so model loading is
  excluded from latency; `--retrieval-only` leaves answer metrics `null`.
- `ask_archive` exposes `diagnostics.selected_chunk_ids`;
  `service/db_rag.py` adds owner-scoped `rag_chunk_message_ids`. New unit
  coverage in `test_rag_db` and `test_rag_eval`.

### Retrieval results (40 questions, 30 with gold, real E5 embeddings)

Report saved outside the repository:
`/tmp/opencode/rag_eval/report_retrieval.json`.

| mode | recall@10 | hit@10 | MRR | context_recall | p50 s | p95 s |
|---|---:|---:|---:|---:|---:|---:|
| hybrid | 1.000 | 1.000 | 0.889 | 1.000 | 0.184 | 0.313 |
| lexical | 1.000 | 1.000 | 0.879 | 1.000 | 0.067 | 0.088 |
| vector | 0.900 | 0.900 | 0.744 | 0.900 | 0.156 | 0.209 |

- Hybrid found gold in top-1 for 25/30 questions, top-3 for 28/30.
- Vector missed 3/30: TeleGolem spam statistics, BTC/ETH levels in the
  Sentiment check post, and the Astra-vs-Opus time comparison.
- Mean expanded evidence was ~10.5k characters (max ~16.5k) per question;
  all 10 unanswerable questions still returned `status=evidence` because the
  retrieval layer found candidates — refusal on unanswerable input is entirely
  the answer prompt's/LLM's responsibility and is not tested by
  `--retrieval-only`.
- Caveats: questions are mostly chat-scoped, many paraphrase questions still
  contain distinctive entities/names from news posts, and the archive snapshot
  is 2000 messages per chat. The result is a favourable first baseline, not a
  hard stress test; harder paraphrases without entity names and global
  cross-chat questions should be added later.

### Answer mode and manual grading (not run locally)

The LLM answer half was not measured: the local environment has no provider
keys (`/etc/chatsum/chatsum.env` is not readable by the working user). Answer
mode writes token usage, so it must run against a DB copy on the server:

```bash
./venv/bin/python tools/rag_eval.py \
  --eval /path/outside/questions.json --owner 2000000001 \
  --db /tmp/rag_eval_copy.db --modes hybrid,lexical,vector \
  --out /tmp/rag_eval_report.json
```

It yields `answers_with_valid_citation`, `refusal_rate_unanswerable`, total and
retrieval latency, and per-row `answer` + `sources` for manual marking
(confirmed / partial / unsupported) and checking that each `[S#]` source
actually supports the claim. Factual correctness and citation support remain
manual because the harness only validates citation syntax/range.

### Checks run

- `./venv/bin/python -m pytest -q tests/test_bot_service.py` → **206 passed,
  3 warnings in 261.16s** (warnings are existing Pydantic `model_fields`
  deprecation notices in `htmlsafe.py`).
- Retrieval-only run on the DB copy: 40 questions × 3 modes, no production DB
  or `token_usage` changes.

## Remaining risks / open items

- **Evaluation set partially run:** the 30–50-question retrieval baseline is
  measured (above), but answer/citation precision grading, refusal on
  unanswerable questions, E5-vs-MiniLM comparison and guest-acceptance gates
  remain unmeasured. The default is now the quantized `model_int8.onnx`.
- **Resource cost on the VPS:** int8 model is ~113 MB on disk and loads in
  ~2.3 s; indexing still uses CPU and a large archive job can take minutes.
  Model warm-up runs at startup when RAG is enabled. Every successful summary
  enqueues its chat's archive refresh; one low-priority worker coalesces
  duplicate enqueues, pauses while summaries are in flight, and never starts
  a stale-model full rebuild. Full rebuilds are an explicit admin action.
- **Live Telegram check not performed:** collector data, flood-wait retry and
  UI index/question flow are unit-tested, not exercised against live Telegram
  accounts.
- **Deploy SQLite FTS5 check:** verified in the workspace environment; still
  confirm the exact production service SQLite build at deploy. The DDL gate
  prevents startup failure without FTS5, but lexical search would be disabled.
- **Answer provider path:** tested with mocks (token accounting/estimate and
  validation); no live external model call was made in tests. The existing
  provider/key/deadline/retry layer is reused.
- **v1 limitations by design:** no edit/delete tracking (reindex required), no
  conversational memory, no per-user query limit for guests yet, and model
  directory must be downloaded on the deployment host with
  `tools/rag_model.py` (local `models/` is gitignored and not in backup).
- **Enabled in tracked config, pending restart:** `BOT_RAG_ENABLED=1` and
  `BOT_RAG_ADMIN_ONLY=0`; the running service loads them after an explicit
  restart, which creates the RAG tables and starts the queue worker.
