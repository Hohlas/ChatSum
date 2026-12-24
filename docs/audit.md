# Audit of `docs/plan.md`

Date: 2026-12-24. Audited document: `docs/plan.md` (Date: 2026-12-24).
`docs/audit.md` was cleared before this audit and its previous contents were not read.
Production data was inspected read-only (`sqlite3` URI `mode=ro`, `PRAGMA query_only=ON`);
no production file was changed.

## Overall assessment

- **Local correctness:** the plan correctly identifies several real defects in
  `tools/rag_eval.py`, but contains two internal contradictions (no-credentials
  behaviour; scope of the retrieval-timing fix) and one overstated claim about
  four-gram paraphrase filtering. One defect description is imprecise.
- **Integrity:** the plan is not internally consistent about what happens when
  provider keys are unavailable, which is the actual current execution path.
  Several new contracts required by the plan (dataset schema, judge aggregation,
  verdict precedence, run-directory path guard) are not defined.
- **Soundness of approach:** the overall approach (copy, frozen synthetic
  benchmark, blind independent judges, deterministic checks, explicit verdict)
  is reasonable. The main gaps are the judge contract for unanswerable/error
  items, the undefined two-judge aggregation rule, redundant answer gates with
  no refusal bound, underspecified benchmark hygiene, and incomplete privacy
  enforcement.

## Verified facts and evidence

- `bot_service.db` is in WAL mode (`PRAGMA journal_mode` returned `wal`);
  `quick_check` returned `ok`. A temporary WAL database copied with a read-only
  `sqlite3` connection and `Connection.backup()` preserved committed rows and
  `PRAGMA integrity_check` returned `ok`.
- `Database.connect()` runs `SCHEMA` and drops/recreates the RAG cleanup
  triggers on every connect (`service/db.py:44-62`). `ask_archive` writes
  `token_usage` rows in answer mode (`service/rag_query.py:119-123`).
- `/etc/chatsum/chatsum.env` is `-rw------- chatsum:chatsum`; `id` shows
  `uid=1000(chatsum)` with no `chatsum` group; `sudo -n true` fails with
  `sudo: interactive authentication is required`. The current account cannot
  read the secrets file.
- `models/multilingual-e5-small/model_manifest.json` exists and
  `./venv/bin/python tools/rag_model.py --verify-only` succeeds (fingerprint
  `4dfe8acb08ebf571eb6152d15f59180f`).
- Production RAG state: one owner with `rag_chat_state` rows (`2000000001`),
  7 enabled idle states with active generation 1, 3023 chunks, 13 868 messages,
  all messages covered by active-generation chunks, 0 failed states. The same
  owner has 11 rows in `chats`; 4 non-campaign chats have no `rag_chat_state`
  row (`-1001821764807`, `-1001450477114`, `-1001436346492`,
  `-1001182417238`).
- Current `tools/rag_eval.py` has no dataset validation before the run, defaults
  `--db` to `bot_service.db` (`tools/rag_eval.py:219`), and has the timing /
  count issues described in the plan. `ask_archive(answer=False)` returns
  before the provider call (`service/rag_query.py:274-277`), and
  `ask_archive` returns `no_evidence` without a model call when there are no
  candidates or context (`service/rag_query.py:242-245, 269-272`).
- `/tmp/opencode` is mode `0775`; `/tmp/opencode/rag_eval` is mode `0775` and
  its `questions.json` / `report_retrieval.json` are mode `0664`. The plan's
  "leak-prone" description of that path is correct.
- There is no registered `/ask` command handler: `service/ui_rag.py:6-7` says
  the global `/ask` command is not registered, and the test asserts it is not
  in the menu (`tests/test_bot_service.py:24392`). Questions currently come
  from the per-chat UI flow.

## Findings

### 1. `критично` — The no-credentials behaviour contradicts itself

- **Location:** `docs/plan.md:50-53`, `docs/plan.md:179-182`,
  `docs/plan.md:234-237` (also `14-16`, `146-150`).
- **Problem:** line 50 says retrieval and deterministic checks run regardless
  of provider keys; step 3 says to stop with `BLOCKED` before retrieval if no
  provider access exists; the residual-risk section says only retrieval-only
  and offline tests are executable and `rag_verify.py` must say so instead of
  producing a partial verdict. These three statements cannot all be true.
- **Evidence:** the current executor cannot read `/etc/chatsum/chatsum.env`
  (verified above), so this is the actual path today. `tools/rag_eval.py`
  requires `--eval` JSON (`tools/rag_eval.py:217`) and cannot build the
  benchmark itself; `rag_verify.py` needs a generator model for step 3. The
  existing `/tmp/opencode/rag_eval/questions.json` exists but is world-readable
  (`0664` in a `0775` directory), which is why the plan forbids it for a gate
  result.
- **Why it matters:** the implementation cannot satisfy the definition of done
  without deciding whether a no-key run stops before any retrieval, or runs
  retrieval-only on a pre-frozen dataset and emits a diagnostic result. Today
  the plan leaves both behaviours specified.
- **Recommendation:** choose one explicit policy. For example: (a) without
  keys, preflight + copy + frozen-dataset check run, then the tool writes a
  `BLOCKED` verdict naming missing key variables and exits 0; no retrieval or
  answer measurement is claimed; or (b) if a manifest-verified frozen dataset
  is supplied, retrieval-only diagnostics may run and are attached to the
  `BLOCKED` verdict, explicitly not a `PASS`/`FAIL` result. Remove the
  unconditional "retrieval runs regardless" sentence or condition it on a
  reusable frozen dataset.

### 2. `критично` — Judge payload and rubric do not define answerability or handle provider errors

- **Location:** `docs/plan.md:101-110`, `115-118`, `208-217`.
- **Problem:** the judge receives only question, answer text, cited source
  texts, a gold reference for answerable items, and the rubric. It is not told
  whether an item is answerable; for unanswerable items there is no gold
  reference, so the judge must infer the stratum from absence. More seriously,
  answerable labels have no `error` class, while unanswerable labels include
  `error`; provider failures return `status="error"` with the exact refusal
  text as the answer, so the judge will see a refusal and may label it
  `refused_or_empty` or `correct_refusal`, not `error`.
- **Evidence:** `AskOutcome` statuses are `answered | refused | refused_uncited |
  no_evidence | error` (`service/rag_query.py:25-28`). Provider exception path
  returns `AskOutcome(False, "error", answer=refusal, sources=...)`
  (`service/rag_query.py:287-294`); empty/too-long questions also return
  `error` with the refusal text (`service/rag_query.py:148-153`).
  `validate_answer` turns empty/uncited output into a refusal
  (`core/rag/answer.py:149-180`). The plan separately requires a
  provider/error rate gate (`docs/plan.md:215`) and an error-rate metric
  (`docs/plan.md:131`).
- **Why it matters:** automated labels and error rates become ambiguous or
  wrong; provider failures can be scored as correct refusals, and an
  unanswerable item's `error` label is not observable from the stated payload.
  The judge also cannot verify absence from the archive because it sees only
  cited sources, not the whole index; absence must be guaranteed by benchmark
  construction, not inferred by the judge.
- **Recommendation:** send the judge an explicit `answerable` flag (or use two
  separate rubrics/payloads), keep deterministic `status`/`error` outside the
  judge, and exclude deterministic `error` rows from judging with their count
  reported in a separate provider-error rate. Define the exact denominator for
  the answerable gates (judged items vs all answerable items). Remove `error`
  from the judge rubric or define exactly what the judge is expected to see for
  a failed call. For unanswerable items, state that the judge is told the item
  is unanswerable and that decontamination during dataset build is the proof of
  absence.

### 3. `важно` — Two-judge aggregation, citation precision and kappa scope are undefined

- **Location:** `docs/plan.md:111-114`, `143-145`, `190-191`, `208-217`.
- **Problem:** the plan requires two judges and per-item labels, but never says
  how two judges' labels are combined into the final per-item label used by the
  gates (two judges have no majority; consensus, conservative minimum,
  adjudication, or "disagreement -> inconclusive" all produce different
  verdicts). It also does not define how citation precision is aggregated
  across judges, whether it is micro or macro over answers/markers, or what
  happens for refusals/empty answers with zero citations. Kappa is not scoped:
  per stratum or overall, on which items, and how `judge_error` exclusions
  affect it.
- **Evidence:** the plan only says "compute per-item labels, citation precision,
  agreement, errors and CIs" (`docs/plan.md:190-191`) and "each `[S#]` is rated
  separately ... citation precision is supported markers divided by all
  citations" (`docs/plan.md:108-110`). `validate_answer` can remove unknown
  markers and records `valid_citations` and `removed_markers`
  (`core/rag/answer.py:149-180`; `service/rag_query.py:302-315`), but the plan
  does not say whether removed/invalid markers are in the citation-precision
  denominator or only in the deterministic validity rate.
- **Why it matters:** without an aggregation rule the gate calculation is not
  reproducible and the planned tests cannot assert exact outcomes. Citation
  precision can be arbitrarily changed by how refusals/zero-citation rows are
  treated.
- **Recommendation:** specify a decision table per item and per metric: how
  labels combine (for example, require both judges to agree; disagreement is
  counted and either resolved by a fixed rule or makes the item inconclusive),
  whether citation precision is pooled over all judged markers or averaged per
  answer, how zero-citation/refusal items are excluded, how invalid/removed
  markers are counted, and the exact kappa population (per stratum or combined,
  only items with both valid labels). Add tests for agreement, disagreement and
  error-exclusion cases.

### 4. `важно` — Answerable gates are redundant and do not bound refusals

- **Location:** `docs/plan.md:210-215`.
- **Problem:** the four answerable labels (`supported`, `partially_supported`,
  `unsupported`, `refused_or_empty`) are exhaustive. Therefore
  `supported + partially_supported >= 0.90` already implies
  `unsupported + refused_or_empty <= 0.10`; the separate
  `unsupported <= 0.15` gate is strictly weaker and redundant. At the same
  time, `refused_or_empty` can be 0.10 and the plan still passes (for example,
  supported 0.75, partial 0.15, refused 0.10, unsupported 0). The plan adds an
  "answer rate on answerable items" to the summary (`docs/plan.md:129`) but
  does not gate it.
- **Evidence:** label set `docs/plan.md:105-107`; gates `docs/plan.md:210-211`.
  Arithmetic follows directly from exhaustive labels. The provider/error gate
  (`docs/plan.md:215`) is also not tied to a denominator in this section.
- **Why it matters:** a system that refuses or returns empty for a significant
  share of answerable questions can pass the answer-quality gate, while one
  listed threshold has no effect.
- **Recommendation:** define independent gates with explicit denominators, for
  example `supported >= 0.75`, `supported + partially_supported >= 0.90`,
  `refused_or_empty <= 0.05` (or `answer_rate >= 0.95`), and a separate
  provider/error rate over all answerable items or over judged items with the
  denominator stated. Remove or adjust the redundant `unsupported <= 0.15` and
  add a test that catches a refusal-heavy run.

### 5. `важно` — Retrieval-timing fix cannot be done only in `tools/rag_eval.py` as scoped

- **Location:** `docs/plan.md:10`, `54-58`, `126-128`.
- **Problem:** the plan says only evaluation tooling and tests are changed, and
  assigns the timing fix to `tools/rag_eval.py`. But `ask_archive` only records
  `diagnostics["elapsed_sec"]` before the model call in the `not answer`
  branch; in answer mode it records it after the model call, and on the error
  path it returns without recording it at all. `tools/rag_eval.py` calls
  `ask_archive` without an `answer_call` wrapper and receives no retrieval
  timestamp it can use.
- **Evidence:** `service/rag_query.py:273-277` (retrieval-only branch),
  `service/rag_query.py:287-294` (error return before timestamp),
  `service/rag_query.py:316` (timestamp after model call);
  `tools/rag_eval.py:122` reads `diagnostics["elapsed_sec"]`;
  `tools/rag_eval.py:187-194` calls `ask_archive` without `answer_call`.
  `docs/plan.md:10` says only evaluation tooling and tests change.
- **Why it matters:** the stated definition of done (separate retrieval
  latency in both modes) cannot be met by the listed change alone; if the
  implementer instead changes `service/rag_query.py`, that contradicts the
  scope statement and changes runtime behavior.
- **Recommendation:** either (a) explicitly allow a small change to
  `service/rag_query.py` that records a `retrieval_elapsed_sec` diagnostic
  immediately before the answer call (including the error path), and update the
  scope statement and tests; or (b) specify in the plan that `tools/rag_eval.py`
  wraps `answer_call` to timestamp retrieval completion and delegates to the
  existing `generate_grounded_answer`/role resolution seam. Also define total
  answer latency and how missing timings on errors are represented.

### 6. `важно` — Dataset schema and validation contract are missing

- **Location:** `docs/plan.md:64-91`, `133-134`, `151-157`.
- **Problem:** the plan requires validation of schema, duplicate ids,
  gold-id existence, chat ownership, direct/paraphrase strata, and a dev/test
  split, but never defines the dataset JSON schema or field names. The current
  tool consumes `{question, gold_message_ids, answerable, chat_ids?, lang?,
  kind?}` (`tools/rag_eval.py:3-5`) and has no `id` or `split` field; the
  existing 40-question file has keys `question`, `gold_message_ids`,
  `answerable`, `chat_ids`, `lang`, `kind`, `gold_text`, and `kind` values
  `paraphrase/fact/date/discussion/name/unanswerable`, not `direct`.
  `tools/rag_eval.py:232-235` loads JSON without any validation. In addition,
  `lang` defaults to `"en"` when absent (`tools/rag_eval.py:192`), while the
  benchmark is Russian and refusal wording is localized
  (`service/i18n.py:2189, 4178`).
- **Evidence:** current tool docstring and parser (`tools/rag_eval.py:3-5,
  215-235`); existing file keys inspected from
  `/tmp/opencode/rag_eval/questions.json`; localized refusal strings in
  `service/i18n.py`. The plan's own wording uses `kind` nowhere; it introduces
  `direct`/`paraphrase` without saying whether `kind` is reused or replaced.
- **Why it matters:** the implementer cannot write the validator or the
  generator output deterministically; a missing `lang` silently switches
  refusal and language checks to English. The plan also says "gold id
  existence" but not that gold ids must belong to active-generation chunks
  (currently all 13 868 messages are covered, but that is not enforced by the
  schema).
- **Recommendation:** define a versioned dataset schema with at least `id`,
  `split` (`dev`/`test`), `stratum` (`direct`/`paraphrase`/`unanswerable`),
  `answerable`, `question`, `gold_message_ids`, `gold_text`, `chat_ids`,
  `lang` (required), and optional date filters. Validate required fields,
  unique `id`, gold ids present in `rag_messages` **and** active-generation
  `rag_chunks.message_ids`, owner/chat ownership, enabled state, and expected
  refusal per `lang` before any run. Update the CLI/report command and tests
  for the new schema.

### 7. `важно` — "Stale", "missing indexed chats" and "embedding/index errors" are undefined; current data has 4 unindexed owner chats

- **Location:** `docs/plan.md:170-186`, `205`.
- **Problem:** the plan says to verify "no stale chats, embedding errors or
  missing indexed chats" and gates "zero embedding/index errors and zero stale
  indexed chats in scope", but does not define any of these terms or the scope.
  In the current database, stale can only mean the existing model/fingerprint/
  chunker mismatch (`rag_state_needs_reindex`); "missing indexed chats" has no
  defined expected set. If it means all chats of the selected owner, the
  current owner has 11 chats but only 7 have `rag_chat_state` rows, so the gate
  would fail before any benchmark.
- **Evidence:** `service/rag_index.py:91-99` defines
  `rag_state_needs_reindex` as model/fingerprint/chunker mismatch.
  `service/rag_query.py:197-218` records `vector_skipped_stale_chats`,
  `embeddings_error`, `embeddings_unavailable`, `lexical_unavailable`; RAG
  state schema has `status`, `last_error`, `active_generation`
  (`service/db_schema.py:649-662`). Read-only DB query showed owner
  `2000000001` has 7 enabled states (all matching the configured profile, 0
  failed) and 4 non-campaign chats without any `rag_chat_state` row.
- **Why it matters:** the gate can be interpreted as failing the healthy
  baseline or as a vacuous check. Embedding/index errors have several distinct
  sources and no defined aggregation or verdict mapping.
- **Recommendation:** define scope explicitly (for example, "the chats
  referenced by the test dataset and all enabled active states of the selected
  owner"), define stale as `rag_state_needs_reindex` true, missing as a
  test-chat id not present among enabled active states, index error as
  `status='failed'` or non-empty `last_error` in scope, and embedding error as
  any row with `embeddings_error`/`embeddings_unavailable` or a failed
  preflight embedder check. State whether any such condition is `BLOCKED` or
  `FAIL` and add tests.

### 8. `важно` — Four-gram overlap does not stop ordinary word matching; the claim is unsupported

- **Location:** `docs/plan.md:72-76`.
- **Problem:** the plan says rejecting paraphrases that share a content
  four-gram "stops ordinary word matching from looking artificially perfect".
  That does not follow: lexical retrieval builds an OR query from individual
  terms, so a paraphrase that shares one or two content words can still be
  retrieved lexically even with no shared four-gram. The report itself records
  that the previous "paraphrase" questions still contained distinctive
  entities/names and calls the baseline a favourable first result, not a hard
  stress test.
- **Evidence:** `core/rag/retrieval.py:21-44` tokenizes individual words and
  joins them with `" OR "`; `docs/report.md:200-204` states the caveat. In
  `/tmp/opencode/rag_eval/report_retrieval.json`, the old 10-question
  paraphrase stratum had vector recall@10 0.9 and hybrid/lexical recall@10 1.0,
  but that set was entity-heavy and is not the new no-four-gram set.
- **Why it matters:** the benchmark can still overestimate lexical retrieval
  and the gate conclusions will be weaker than the plan implies.
- **Recommendation:** define the paraphrase constraint in terms of individual
  content terms (for example, no shared non-stopword unigram, or at most one
  shared content term) or at least report the content-token overlap per
  question and gate lexical recall on the paraphrase stratum. Reword the
  claim to say what four-gram filtering actually guarantees (no copied phrase,
  not no word-level match).

### 9. `важно` — Benchmark hygiene is underspecified and regeneration is unbounded

- **Location:** `docs/plan.md:72-85`.
- **Problem:** "content four-gram" has no tokenization/normalization/stopword
  definition; "near-duplicates by embedding similarity" has no embedder,
  threshold or comparison set; "reject and regenerate until it does" has no
  retry cap or fallback; "distinctive entity, number or date" has no
  extraction/normalization/search rule. The unanswerable source "facts from
  chats outside the owner's index" is also unspecified: the production DB
  contains many other owners/chats (query showed dozens of owner ids,
  including a 1190-chat campaign owner), and sampling their private text would
  conflict with the plan's privacy constraints.
- **Evidence:** plan lines 72-85; `tools/rag_eval.py` has no build helpers;
  `docs/report.md:158-162` says the old unanswerable set was checked with
  FTS5/LIKE searches, but no method is specified in the plan. DB query
  `SELECT owner_id, COUNT(*) FROM chats GROUP BY owner_id` shows many owners
  besides `2000000001`.
- **Why it matters:** two implementations can produce different datasets and
  different gate results; an unbounded regeneration loop can hang or spend
  provider quota; reading other owners' private chats to build questions is a
  privacy leak.
- **Recommendation:** specify normalization/casefold, punctuation/stopword
  policy, exact four-gram definition, dedup embedder and cosine threshold,
  retry cap and per-item skip/fail policy, generator temperature/seed, and
  exact entity/number/date extraction and decontamination queries. For
  unanswerable items, prefer invented/future/public facts or a controlled
  synthetic source; if using chats outside the owner, explicitly forbid
  exposing other owners' text to the provider and document the privacy
  boundary.

### 10. `важно` — Model independence is incomplete: generator/judge overlap and answer-model switching

- **Location:** `docs/plan.md:68-70`, `98-100`, `131-132`.
- **Problem:** the plan requires the generator to differ from the answer model
  and judges to differ from the answer model, but does not require the
  generator and judges to differ from each other. It also treats the answer
  model as singular, while the production answer path can switch to the reserve
  model when keys are dry. The zero-independent-judge case is not defined
  (only "one independent judge" is defined).
- **Evidence:** `service/rag_query.py:91-96` calls
  `main.resolve_model_with_reserve(core, role)` and records the actual
  `model`/`provider` per outcome; `MODEL_CONFIG.txt` has active provider
  `tokenharbor` (`deepseek-v4.1-flash:free`), role defaults on the same model,
  and reserve `opencode`/`glm-5.3-flash`, with Google, OpenRouter, OpenCode,
  TokenHarbor and NVIDIA blocks available. Plan only says "answer model" and
  "two judge models ... preferred".
- **Why it matters:** a generator that is also a judge creates a direct
  circularity; an answer that switches to the reserve model can accidentally
  be judged by the same model family. With zero independent judges the verdict
  is unspecified.
- **Recommendation:** require generator, all actual answer model/provider
  pairs, and both judges to be distinct where available; check independence
  against per-row `model`/`provider`, not only the configured slot; record
  overlaps in the manifest; define zero independent judges as `BLOCKED` or
  `INCONCLUSIVE`; prefer distinct providers/model families for the two judges
  and record the exact IDs.

### 11. `важно` — Verdict precedence and outage mapping are ambiguous

- **Location:** `docs/plan.md:111-114`, `219-224`.
- **Problem:** the rules do not define precedence when one gate fails and
  another is inconclusive, or when sample size is below the minimum but a
  quality threshold is also violated. "Provider outages or rate limits after
  bounded retries are `BLOCKED` or `INCONCLUSIVE`" does not say which one or at
  what error fraction.
- **Evidence:** `docs/plan.md:219-224`; the answer section separately says
  judge errors over 5% or low kappa make the answer verdict `INCONCLUSIVE`
  (`docs/plan.md:111-114`). The tests are expected to cover all four outcomes
  (`docs/plan.md:155-156`), but no ordered decision table exists.
- **Why it matters:** the same run can legitimately produce different verdicts
  depending on implementation order, and an automation consumer cannot tell
  whether a failure or an insufficient sample takes priority.
- **Recommendation:** define an explicit ordered decision table (for example:
  preconditions -> `BLOCKED`; sample/judge reliability -> `INCONCLUSIVE`;
  any valid quality gate failure -> `FAIL`; otherwise `PASS`, with any
  exception stated), and map provider outage/error fractions to `BLOCKED` vs
  `INCONCLUSIVE` with thresholds. Test combined conditions.

### 12. `важно` — Language stratification has no data source

- **Location:** `docs/plan.md:64-65`.
- **Problem:** the plan requires sampling "stratified by chat and language",
  but neither `rag_messages` nor `chats` stores a language field. The existing
  benchmark has only `lang: "ru"` on all 40 questions; that is the question
  language, not a stored archive language.
- **Evidence:** `service/db_schema.py:649-679` (`rag_messages` columns) and
  `PRAGMA table_info(chats)` (owner_id, chat_id, username, added_at,
  publish_source, seen_summary_id, campaign, reader, topic_id, topic_title,
  left_at) contain no language column; existing
  `/tmp/opencode/rag_eval/questions.json` has all `lang` values `ru`.
- **Why it matters:** the sampling requirement cannot be implemented as stated
  without inventing a language detector or changing the requirement.
- **Recommendation:** either define a deterministic language-detection rule and
  record its output per message/question, or replace the stratification
  dimension with one supported by the schema (for example, chat and
  direct/paraphrase/unanswerable stratum) and record `lang` per question
  explicitly.

### 13. `важно` — Path guard has no defined run directory and conflicts with the documented manual command

- **Location:** `docs/plan.md:135-137`, `174-178`; compare
  `docs/report.md:212-217`.
- **Problem:** `tools/rag_eval.py` has `--db` and `--out` but no `--run-dir`
  (`tools/rag_eval.py:215-230`). "Require the file to be under the run
  directory" is therefore not implementable for the standalone tool without
  defining what the run directory is (the parent of `--out`? a new argument?).
  The documented manual command in `docs/report.md:212-217` uses
  `/tmp/rag_eval_copy.db` and `/tmp/rag_eval_report.json`, which would not be
  under a run directory under the new rule. The production path is also
  configurable (`BOT_DB_PATH=bot_service.db`, `BOT_CONFIG.txt:275`;
  `service/config.py:659, 867`), so "the production path" needs resolution.
- **Evidence:** `tools/rag_eval.py:215-230`; `docs/report.md:212-217`;
  `BOT_CONFIG.txt:275`; `service/config.py:867`. `Path.resolve()` alone does
  not catch a hard link to the same inode; `os.path.samefile`/inode check is
  needed if the guard is meant to be robust.
- **Why it matters:** the safety guard is a core requirement ("production DB
  untouched"), and an undefined or bypassable guard is worse than no guard.
- **Recommendation:** define the exact CLI and rule: resolve `--db` and the
  configured production DB path, refuse same file/inode and any path outside
  the run directory (add an explicit `--run-dir` or define it as the parent of
  `--out`), reject symlinks/relative escapes, and update the manual command in
  `docs/report.md` or state that it is superseded. Add tests for relative
  paths, symlinks, hard links and the configured production path.

### 14. `важно` — Privacy/file-permission requirement is not enforced for all output files

- **Location:** `docs/plan.md:29-30`, `166`, `174-177`, `192-195`.
- **Problem:** the plan creates the run directory `0700` and says `chmod 600`
  for the copied DB, but does not require `0600` for `report.md`,
  `verdict.json`, the dataset/manifest, evidence files or hashes. Under the
  default umask, files created in a `0700` directory are still `0644`; the
  stated done criterion says "0600 files". If `--out` already exists with
  looser permissions or is a symlink, creating the directory does not fix it.
  Also the existing `/tmp/opencode/rag_eval` is `0775` with `0664` files,
  confirming the risk.
- **Evidence:** `stat -c '%a %U:%G %n'` on `/tmp/opencode`,
  `/tmp/opencode/rag_eval`, `questions.json` returned `775`, `775`, `664`;
  plan lines 29-30, 174-177. The provider answer path prints a masked API key
  (`core/llm.py:97-102` and `1728-1730`, called from
  `service/rag_query.py:96`); if stdout is captured into the evidence
  directory, partial key material can be written to disk despite the claim
  "no secrets are written to disk by the tools".
- **Why it matters:** personal message text and question text are private;
  a file permission mistake defeats the stated privacy boundary. Partial key
  output in a captured log is also an avoidable exposure.
- **Recommendation:** set `umask 077` or explicitly `chmod 0600` every file
  and `0700` the run directory, refuse pre-existing paths with wider
  permissions/symlinks, and suppress/redirect the provider layer's masked-key
  print or explicitly document that stdout is never persisted. Add a test for
  directory/file modes.

### 15. `улучшение` — Dev/test split quotas, per-stratum minimum and generator failure handling are unspecified

- **Location:** `docs/plan.md:72`, `87-91`, `204`.
- **Problem:** the target is 100 answerable (50/50 direct/paraphrase) plus 30
  unanswerable; the gates require at least 60 answerable and 20 unanswerable
  in `test`, but the plan does not define the dev/test split ratio or require
  a minimum number of direct/paraphrase items in `test`. A random split can
  leave very few paraphrase items, making the paraphrase vector gate noisy.
  It also does not say what happens if generator rejection leaves fewer than
  100/30 items.
- **Evidence:** plan lines 72, 87-91, 204. The gate
  `paraphrase vector recall@10 >= 0.70` (`docs/plan.md:204`) has no minimum
  stratum size attached.
- **Why it matters:** the same generator can produce a valid dataset that is
  too small or unbalanced in `test`, and the verdict handling for that case is
  unclear (`INCONCLUSIVE` vs `BLOCKED`).
- **Recommendation:** specify exact split counts or a stratified split rule
  preserving chat/language/stratum, add minimum per-stratum counts in `test`
  (for example, at least 30 direct and 30 paraphrase answerable plus 20
  unanswerable), and state the verdict when targets are not met.

### 16. `улучшение` — The "errors not separated from refusals" defect statement is imprecise

- **Location:** `docs/plan.md:54-58`.
- **Problem:** the code does exclude `status="error"` from
  `REFUSED_STATUSES` when computing `refusal_rate_unanswerable`; the actual
  defect is that there is no separate error-rate metric, `answers_with_valid_citation`
  is a count over all answerable rows (including error rows) rather than a
  rate, and `no_evidence` is grouped with refusals. Saying errors are "not
  separated from refusals" can mislead the implementation and tests.
- **Evidence:** `tools/rag_eval.py:50` (`REFUSED_STATUSES` excludes `error`),
  `tools/rag_eval.py:151-158`; statuses in `service/rag_query.py:25-28`.
- **Why it matters:** the fix should target the real accounting gaps and
  preserve the distinction between provider error, refusal, uncited refusal and
  no-evidence.
- **Recommendation:** reword the defect list to name the missing error-rate
  key, the count-vs-rate issue, and the conflation of `no_evidence` with
  refusals; define the new summary keys and denominators explicitly.

### 17. `улучшение` — Confidence intervals, manifest fields and verdict/report schema are underspecified

- **Location:** `docs/plan.md:86-87`, `91-92`, `143-145`, `192-195`.
- **Problem:** "report confidence intervals with every rate" gives no method or
  confidence level; MRR/recall are not simple proportions, and kappa needs its
  own interval method. The manifest records seed, generator model, prompt hash
  and dataset hash, but not answer model(s), judge model(s), code revision,
  schema version or embedding fingerprint; the `verdict.json` schema and
  evidence-index format are not defined.
- **Evidence:** plan lines 86-92, 143-145, 192-195. `docs/report.md` baseline
  records embedding profile/fingerprint and modes, but no judge metadata
  because judges are new.
- **Why it matters:** results are not fully reproducible or machine-readable,
  and confidence intervals can be computed inconsistently.
- **Recommendation:** specify Wilson intervals for proportions and a named
  bootstrap/t-interval for MRR/kappa, define `verdict.json` fields (verdict,
  gate actual/threshold values, sample sizes, reasons, missing preconditions,
  model/judge metadata, evidence hashes), and add answer/judge model IDs,
  embedding fingerprint and code/schema version to the manifest.

### 18. `улучшение` — Retry ownership and exit-code contract need clarification

- **Location:** `docs/plan.md:148-150`, `223-224`.
- **Problem:** the existing provider layer already retries/rotates keys and
  sleeps on overload (`core/llm.py:407+`); the plan adds "bounded retries on
  provider 429/timeouts" in the orchestrator without saying whether the
  orchestrator retries whole items or relies on the existing seam, which can
  multiply attempts and confuse token accounting. Exiting 0 for `BLOCKED` also
  means an unattended caller cannot distinguish a blocked run from a successful
  one by exit code.
- **Evidence:** `core/llm.py` `execute_gemini_request` retry/rotation logic;
  `service/rag_query.py:287-294` catches provider failure into `status=error`;
  plan lines 148-150, 223-224.
- **Why it matters:** retries can be long/unbounded in wall-clock terms or
  duplicate usage accounting; automation may treat `BLOCKED` as success.
- **Recommendation:** state that the provider layer owns key rotation and
  retries, and define the orchestrator's per-item retry/timeout budget (or
  "no extra retries, rely on existing seam"); document exit codes separately
  from the written verdict (for example, 0 for PASS/FAIL/INCONCLUSIVE/BLOCKED
  or distinct codes) and test them.

### 19. `улучшение` — Preflight WAL/free-space/cleanup details are incomplete

- **Location:** `docs/plan.md:170-178`.
- **Problem:** "readable production DB and WAL" may fail on a healthy
  checkpointed database with no `-wal` file; free space is checked but no
  minimum threshold is given; each run makes two ~64 MB copies under
  `/tmp/opencode/rag_verify/` with no cleanup/retention rule. `/tmp` here is a
  3.9 GB tmpfs with 3.2 GB available, so repeated runs can exhaust it.
- **Evidence:** `df -h /tmp` (3.9G, 3.2G avail); `ls -l bot_service.db*`
  currently shows WAL/SHM present; plan lines 170-178.
- **Why it matters:** preflight can reject a valid DB or fail mid-run on disk
  space; stale private evidence directories accumulate.
- **Recommendation:** treat the WAL file as optional (use the SQLite
  connection/backup API and report whether WAL was present), define a minimum
  free-space threshold, and specify cleanup/retention or require an empty new
  run directory.

### 20. `вопрос` — "Real `/ask` questions" do not exist in the current UI

- **Location:** `docs/plan.md:230`.
- **Problem:** the residual-risk bullet says to supplement the benchmark with
  "real `/ask` questions when available". There is no `/ask` command handler;
  questions currently come from the per-chat question button flow, and the
  code explicitly says `/ask` is not registered.
- **Evidence:** `service/ui_rag.py:1-8`; `tests/test_bot_service.py:24392`
  (`rag ui: /ask is not added to the global command menu`); grep finds no
  `/ask` handler in `service/` or `bot_service.py`.
- **Why it matters:** future real-question collection should target the actual
  per-chat flow; naming `/ask` may send implementation work to a non-existent
  surface.
- **Recommendation:** change the wording to "real questions collected from the
  per-chat archive-question flow" (or define `/ask` as a future feature before
  relying on it).

### 21. `улучшение` — Test plan omits several new contracts

- **Location:** `docs/plan.md:151-157`.
- **Problem:** the listed tests cover backup copy, timing, metrics, path guard,
  decontamination, absent-fact rejection, judge parsing/blinding/agreement/
  errors and gate outcomes, but do not explicitly cover dataset schema
  validation (duplicates/ownership/active-generation gold ids), preflight
  owner selection and key detection without printing, manifest/hash freeze,
  report/file permissions, verdict precedence, judge aggregation/disagreement,
  or the actual retrieval timestamp in answer mode.
- **Evidence:** plan lines 133-137, 151-157; existing `test_rag_eval` only
  tests `summarize_rows` (`tests/test_bot_service.py:25476-25517`).
- **Why it matters:** the new logic can be implemented incorrectly without the
  suite catching the exact failures this plan is meant to prevent.
- **Recommendation:** add targeted tests for those contracts, all with stubs
  and temporary databases as the plan requires.

## Summary of required document changes before implementation

1. Resolve the no-key / retrieval-only contradiction and define exactly what
   `rag_verify.py` writes in that case.
2. Define the judge payload (`answerable`, deterministic status/error), the
   two-judge aggregation rule, citation-precision denominator and kappa scope.
3. Fix the answerable gate inequalities and add a refusal/answer-rate bound.
4. Decide how retrieval latency is exposed in answer mode (change
   `service/rag_query.py` or wrap `answer_call`), and update the scope.
5. Specify the dataset schema, language handling, split quotas/minima,
   hygiene thresholds/retry caps and active-generation gold validation.
6. Define stale/missing/error gates against the actual DB state and scope.
7. Clarify path guard/run directory, privacy permissions, verdict precedence,
   retry ownership, confidence-interval method and verdict JSON schema.
