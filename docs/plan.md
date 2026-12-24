# Plan: unattended evaluation of RAG retrieval and answers

Date: 2026-12-24.
Scope: verify RAG retrieval and grounded answers on copies of the production
database without asking the owner to author questions, label answers, approve
steps or supply keys interactively. The run writes an evidence bundle and a
verdict under `/tmp/opencode/rag_verify/`; production data and RAG behavior are
not changed.

Allowed changes: evaluation tooling, tests, documentation of the evaluation
command, and one additive diagnostic timestamp in `service/rag_query.py`
(`retrieval_elapsed_sec`) needed to measure retrieval latency in answer mode.
No retrieval, prompt, model or UI behavior changes.

## Goals and definition of done

One non-interactive command runs preflight, database copy, benchmark creation
or frozen-dataset validation, retrieval measurement, answer generation, blind
automated judging and gate calculation. Done means:

- production `bot_service.db` is untouched (explicit copy paths and a guard
  against the configured production file; the live service is not stopped or
  restarted);
- the benchmark is frozen and validated before the measured run, never built
  from retrieval results;
- retrieval, answer and judge results are stored per question with model IDs,
  statuses, denominators, confidence intervals and evidence hashes;
- the final verdict is one of `PASS`, `FAIL`, `INCONCLUSIVE`, `BLOCKED`, with
  a documented ordered decision rule and distinct exit codes;
- new pure logic has unit tests and `tests/test_bot_service.py` stays green;
- no commit or push is made; message texts, reports and copies stay outside
  git with directory mode `0700` and file mode `0600`.

## Non-goals

- Tuning retrieval, prompts, models or gates during the verification run.
- Replacing a human-authored benchmark with synthetic questions. The synthetic
  set verifies the pipeline and compares modes; it is not proof of real-user
  satisfaction.
- New UI, deployment or systemd changes.

## Environment constraints

- `bot_service.db` uses SQLite WAL. A plain file copy can miss committed WAL
  pages. Copy through the SQLite backup API from a read-only connection; the
  `-wal` file is optional (a checkpointed database has none) and must not be a
  precondition.
- `Database.connect()` updates schema/triggers on every connect, and answer
  mode writes `token_usage` rows. Both are allowed only in copies.
- Provider secrets live in `/etc/chatsum/chatsum.env` (`chatsum:chatsum 0600`).
  The current deploy account cannot read it and has no non-interactive sudo.
  Preflight checks key availability by environment variable name only and never
  prints values.
- **No-credentials policy (exactly one behaviour):**
  - Without provider keys and without a supplied manifest-verified frozen
    dataset, `rag_verify.py` performs preflight only, does not copy the
    database, writes a `BLOCKED` verdict naming the missing key variables and
    exits with the blocked code. No retrieval, answer or judge measurement is
    attempted or reported.
  - If a manifest-verified frozen dataset is supplied via `--dataset`, preflight
    and the copy still run; retrieval-only diagnostics may run and are attached
    to a `BLOCKED` verdict. They are explicitly diagnostic and cannot become
    `PASS` or `FAIL`.
  - No interactive prompt, no fabrication and no fallback to the existing
    world-readable `/tmp/opencode/rag_eval` questions for a gate result.
- Known `tools/rag_eval.py` defects to fix: in answer mode
  `diagnostics["elapsed_sec"]` is recorded after the model call and is missing
  on early returns/errors; `answers_with_valid_citation` is a count over
  answerable rows (including errors) rather than a rate; there is no separate
  error-rate metric; the dataset is not validated; `--db` defaults to
  `bot_service.db`. `no_evidence` stays in `refusal_rate_unanswerable` for
  unanswerable items (it is a deterministic refusal), but it is reported
  separately from model refusals in per-row status/diagnostics.

## Benchmark contract

### Schema and validation

Versioned JSON file, validated before any run:

```json
{
  "schema_version": 1,
  "items": [{
    "id": "q-0001",
    "split": "test",
    "stratum": "paraphrase",
    "answerable": true,
    "question": "...",
    "gold_message_ids": [123],
    "gold_text": "...",
    "chat_ids": [-100...],
    "lang": "ru",
    "date_from": null,
    "date_to": null
  }]
}
```

Validation rules: `schema_version == 1`; unique non-empty `id`; `split` in
`{dev, test}`; `stratum` in `{direct, paraphrase, unanswerable}`;
`answerable == (stratum != "unanswerable")`; non-empty `question`; required
non-empty `lang` in `{ru, en}` and the expected refusal text for that language
resolved from `service/i18n.py`; `chat_ids` non-empty and all owned by the
selected owner; each gold id present in `rag_messages` for that owner/chat and
included in `message_ids` of an active-generation `rag_chunks` row whose
`rag_chat_state` is enabled and not stale; non-empty `gold_text` for answerable
items and empty `gold_message_ids`/`gold_text` for unanswerable items; no
duplicate normalized question; optional date bounds are `null` or ISO
`YYYY-MM-DD` with `date_from <= date_to`. Reports use the new schema; the tool
loader and tests are updated for it.

### Sampling, quotas and split

Sample evidence segments from enabled indexed chats of the selected owner,
stratified by chat and stratum. There is no stored language column, so there is
no language stratification: the generator records `lang` per question and the
validator enforces localized refusal wording.

Build targets: 140 answerable (70 `direct`, 70 `paraphrase`) plus 40
`unanswerable`. Deterministic stratified 20/80 split per stratum, balanced by
chat within each stratum (record per-chat dev/test counts in the manifest;
expected totals: dev 14+14+8, test 56+56+32). Freeze `dev` for tool smoke tests
and keep `test` untouched until the final run. Gate minima in `test`: at least
30 `direct`, 30 `paraphrase` and 20 `unanswerable`. If fewer are produced after
the bounded generation pool is exhausted, freeze what exists and let the verdict
be `INCONCLUSIVE`; a generator/provider failure with no usable items is
`BLOCKED`.

### Hygiene rules

- Normalization: Unicode NFKC, casefold, `ё` to `е`, tokenize with
  `[^\W_]+` (same term pattern as `core/rag/retrieval.py::query_terms`).
  Content tokens are tokens of at least two characters after removing a frozen
  built-in Russian/English stopword list; its hash is stored in the manifest.
- `paraphrase` questions share at most one content unigram and zero content
  four-grams with the gold message text. `direct` questions may share terms.
  Record shared content unigrams and four-grams per question and report
  lexical-mode recall separately for `direct` and `paraphrase`. Four-gram
  filtering only forbids copied phrases; the shared-unigram limit and reported
  overlap are what limit ordinary word matching, and lexical recall on
  paraphrase is reported as a gate diagnostic rather than claimed to be
  impossible.
- Near-duplicate rejection uses the configured local embedding profile and
  cosine similarity `>= 0.95` against all previously accepted questions; the
  profile/fingerprint is recorded. Missing/unusable embedder is `BLOCKED`.
- Generator: fixed prompt (hash stored), temperature 0, seed recorded if the
  provider supports it. At most three generation attempts per sampled segment;
  invalid/leaky output is discarded and the segment skipped after three
  attempts. No provider-error retries beyond the existing provider layer.
- Unanswerable items use invented, future or public facts only. Other owners'
  chats are never sampled and no other owner's text is sent to a provider.
  Absence is enforced by construction and checked before acceptance. Normalize
  text with NFKC, casefold and `ё -> е`; extract content tokens (at least two
  characters after the frozen stopword list), numbers (collapse spaces and
  separators, e.g. `6 700 -> 6700`) and dates (parse ISO and
  `dd.mm.yyyy`/`dd/mm/yyyy` to canonical `YYYY-MM-DD`). Reject if any normalized
  number or date occurs anywhere in the selected owner's `rag_messages`, if any
  quoted string from the question or any normalized two-token content phrase
  from the question occurs in normalized message text, or if an FTS5 AND query
  over all content tokens of the question (non-stopword, at least two
  characters) returns any chunk of the selected owner's active-generation
  `rag_chunks`/FTS rows. The FTS check requires FTS5; if FTS5 is unavailable the
  build is `BLOCKED`. Record normalized terms/numbers/dates and match counts in
  the manifest; the judge is never asked to prove absence. The dev-split smoke
  must confirm that the unanswerable target is reachable; a shortfall is
  reported as `INCONCLUSIVE` by the gate minima rule above.
- Manifest records: schema version, dataset hash, seed, split counts, per-stratum
  counts, normalization/stopword hash, generator provider/model and prompt hash,
  ambiguity/overlap statistics, embedding model/revision/fingerprint, code git
  revision and dirty flag, tool versions.

## Model independence and automated judging

Independence is checked against actual `(provider, model)` pairs, not only
configured slots. The generator must differ from every actual answer pair and
from both judges; both judges must differ from every actual answer pair, and
should be from distinct providers/model families where available. Answer model
switches to the reserve model are detected from per-row `model`/`provider`.
Any collision in `test` is recorded as `independence_conflict`, excluded from
aggregation and makes the answer verdict `INCONCLUSIVE`. Zero independent
judges (keys exist but only the answer model is available) also makes the
answer verdict `INCONCLUSIVE`; one independent judge is recorded as
`single_judge` and cannot yield `PASS`. Exact provider/model IDs go into the
manifest and verdict.

Model selection: `rag_verify.py` accepts optional
`--generator-model PROVIDER/MODEL` and repeatable
`--judge-model PROVIDER/MODEL`; `--owner` may override automatic owner
selection. Without overrides, candidate pairs are the configured default model
of each provider whose key variable is present in the environment, in the
preference order `google`, `openrouter`, `opencode`, `nvidia`, `tokenharbor`.
The generator is the first candidate pair distinct from every actual answer
pair; the two judges are the next candidate pairs distinct from every answer
pair and from the generator, preferring distinct providers/model families.
Answer pairs come from the existing role-model path for the selected owner.
Preflight records present key variable names (never values), candidate pairs,
selected IDs and any collisions; explicit overrides are honored and then judged
by the same collision rules.

**Single-provider diagnostic mode.** When only one provider key/model pair is
available, `--emulate-same-model` may be used as an explicit diagnostic mode:
the generator and both judges reuse the answer pair with different
`reasoning_effort` values. This is a conscious resource-constrained choice,
recorded as `emulate_same_model=true` and `independence_conflict`; it never
counts as independent judging and the answer-quality verdict is `INCONCLUSIVE`.
The report and `verdict.json` must state this limitation explicitly.

Judge payload contains `answerable` and `stratum` explicitly, the question, the
answer, the full text of each source cited in the answer, and for answerable
items `gold_text`. It does not contain mode, metrics, model names, the other
judge's labels or deterministic status. Unanswerable items are explicitly
marked unanswerable; their absence was proven at dataset build. Order is
shuffled with the fixed seed. Temperature 0, strict JSON schema; up to two
re-asks only for invalid JSON/schema output (provider errors are not retried by
the orchestrator). Failed/invalid output is `judge_error`, excluded from
aggregation and counted.

Deterministic `status`/`error` values remain outside the judge. Rows with
`status == "error"` are not sent to the judge and are reported in a separate
provider-error rate. Judge labels:

- answerable: `supported`, `partially_supported`, `unsupported` or
  `refused_or_empty`;
- unanswerable: `correct_refusal` or `false_answer` only.

Aggregation rules (fixed, tested):

- Two judges: exact category agreement is required per item; a disagreement is
  `disputed`. Gate rates use all judged items in the relevant population
  (answerable or unanswerable) as the denominator; a disputed item remains in
  the denominator and counts in the failure numerator (not supported / not
  correct), never as a success. `disputed_rate` is disputed judged items divided
  by all judged test items; `disputed_rate <= 0.10` is required.
- One judge: all judge-derived gate rates are `INCONCLUSIVE`, never `PASS`.
- Citation precision: each judge rates every remaining `[S#]` against the
  cited source text and its attached claim. For each judge, precision is
  micro-averaged over all `(answer, marker, claim)` tuples in judged items with
  `status == "answered"` and a non-refusal answer; final citation precision is
  the minimum judge value (or the single judge value, which cannot PASS).
  Refusals, zero-citation rows, answer-error rows and items with `judge_error`
  are excluded from this denominator and counted separately. Markers
  removed/unknown during deterministic validation are not in the
  citation-precision denominator; they are reported through
  `rows_with_removed_markers`, `removed_markers_total` and the deterministic
  valid-citation rate. If the citation denominator is zero, citation precision
  is undefined and the answer verdict is `INCONCLUSIVE`.
- Agreement: unweighted Cohen’s kappa computed separately for the two
  populations — answerable (`direct + paraphrase` combined) and unanswerable —
  over items where both judges returned valid labels (judge errors and
  independence conflicts excluded); both population kappas must be `>= 0.60`.
  Report exact agreement, disputed rate and per-stratum counts alongside.
- Deterministic refusal/answer statuses are reported as answer rate over all
  answerable test items (`status == "answered"`), independently of judge labels.

## Tooling changes

1. `service/rag_query.py`: add `retrieval_elapsed_sec` to diagnostics,
   measured from entry until just before the answer call and set on every
   return path, including `no_evidence`, empty/too-long questions and provider
   errors. Keep `elapsed_sec` as total wall time. No status/answer behavior
   change; add unit tests for normal, no-evidence and error paths.
2. `tools/rag_eval.py`:
   - require explicit `--db`, `--out` and `--run-dir`; refuse a symlinked or
     pre-existing non-empty run directory;
   - resolve the production path from `Config.from_env().db_path` relative to
     the repo working directory; reject `--db` equal to it by `os.path.samefile`
     (inode/device) and any path resolving outside `--run-dir`; reject symlinks
     in the resolved path; require `--out` inside `--run-dir`;
   - use `retrieval_elapsed_sec` for retrieval latency, total tool time for
     answer latency, and mark missing timings as errors rather than zero;
   - validate the dataset contract before running; fail fast with field/id
     details;
   - summary keys with explicit denominators: `answer_rate_answerable`,
     `valid_citation_rate_answerable` (answerable rows with
     `status == "answered"` and `removed_markers == 0`, divided by all
     answerable rows), `rows_with_removed_markers`, `removed_markers_total`,
     `refusal_rate_unanswerable` (`refused`/`refused_uncited`/`no_evidence`),
     `no_evidence_count`, `provider_error_rate_all`,
     `provider_error_rate_answerable`, `judge_error_rate`,
     `retrieval_latency_p50_sec`, `retrieval_latency_p95_sec`,
     `answer_latency_p50_sec`, `answer_latency_p95_sec`; keep per-row status,
     model, provider, error, usage and timings.
3. `tools/rag_eval_build.py`: benchmark builder with the schema, sampling,
   hygiene, quotas, absence checks and manifest; provider calls behind an
   injectable callable.
4. `tools/rag_eval_judge.py`: blinded payload builder, JSON validation,
   deterministic exclusion of error/conflict rows, agreement, citation
   precision and aggregation; provider calls injectable.
5. `tools/rag_verify.py`: orchestrator. Existing provider layer owns key
   rotation, retries and request deadlines; the orchestrator adds no retries
   for answer calls and no retries for provider errors in judge/build calls.
   It writes a verdict for `PASS`/`FAIL`/`INCONCLUSIVE`/`BLOCKED`; exit codes:
   `0 PASS`, `1 FAIL`, `3 INCONCLUSIVE`, `4 BLOCKED`, `2` usage/internal crash
   with no verdict.
6. Extend the `test_rag_eval` group in `tests/test_bot_service.py` with stubs
   and temporary databases: consistent copy and untouched source; guard for
   relative paths, symlinks, hard links and configured production path;
   dataset schema validation (duplicates, missing fields, language, ownership,
   active-generation gold ids); dataset build decontamination, absent-fact
   rejection, retry cap and freeze/manifest hash; preflight owner selection and
   key detection without printing; retrieval timing in normal/no-evidence/error
   paths; metric denominators and error accounting; judge payload/blinding,
   aggregation/disagreement, citation denominator, kappa exclusions and error
   handling; permissions; verdict precedence/exit codes; gate failure on a
   refusal-heavy answer set. Update the manual eval command in `docs/report.md`
   or mark it superseded.

## Unattended run sequence

```
./venv/bin/python tools/rag_verify.py \
  --out /tmp/opencode/rag_verify/run-$(date -u +%Y%m%dT%H%M%SZ) \
  --seed 20261224
```

1. **Preflight (read-only).** Set `umask 077`; require a new run directory or
   an empty directory owned by the executing user with mode `0700`, refusing
   symlinks and wider modes. Immediately create the tool marker file
   `.rag_verify_run` (mode `0600`, containing schema version and owner) in the
   run directory before any DB copy; pruning only removes tool-owned directories
   with this marker. Check model manifest/files, configured production DB path,
   free space (`>= 3 * source_db_size + 256 MiB`), and provider key availability
   by variable name only; report whether a WAL file is present. Select the owner
   automatically from enabled `rag_chat_state` rows (unique owner, otherwise the
   one with the most indexed messages; a tie is `BLOCKED` unless `--owner` is
   supplied; record the choice). Apply the no-credentials policy above.
2. **Copy.** Back up the source DB with the SQLite backup API from a read-only
   connection, run `PRAGMA integrity_check`, set delete-journal mode, `chmod
   0600`, record table counts and schema fingerprint. Make a second fresh copy
   for answer mode. Delete both copies after the run or in the failure cleanup
   path, and record that in the evidence index.
3. **Dataset.** Build or validate a supplied frozen dataset; verify manifest
   hash and all schema/ownership/index rules. Freeze hashes before measurement.
   Record the planned provider call/token estimate (generation attempts, answer
   calls, two judge passes) in the manifest; checkpoint generated items and
   judge results per item in the run directory so quota/429 after the existing
   provider layer's retries leaves completed work reusable. Free-tier provider
   keys are flagged in preflight; all-calls-failed is `BLOCKED`, item error rate
   above 0.05 is `INCONCLUSIVE`, and a later run may reuse the frozen dataset
   and checkpoints.
4. **Retrieval.** Warm up the embedder; run `hybrid,lexical,vector` with
   `--retrieval-only` on `dev` as smoke, then on `test` for final numbers.
5. **Answers.** Run only `hybrid` (production path) in answer mode on the
   answer copy; record actual model/provider per row and usage.
6. **Judges.** Build blinded payloads, run independent judges, validate and
   aggregate labels, citation precision and agreement.
7. **Verdict and cleanup.** Write `verdict.json`, `report.md` and evidence
   index with SHA-256 hashes. All created files are `0600`; stdout/stderr of the
   provider layer (which prints masked key fragments) is never persisted to the
   run directory, and only sanitized events go into the report. Retain the
   newest five run directories under the parent directory; prune older ones
   only when they contain the tool marker `.rag_verify_run` and are owned by the
   current user. DB copies are always removed after the verdict and in a
   `finally` cleanup path on failure; the marker remains for later pruning.

## Gate scope and definitions

Scope for index health: all enabled `rag_chat_state` rows of the selected owner
plus every `chat_ids` entry used by test items. Not every chat in `chats` is
expected to have an archive; unindexed chats outside the test scope are
ignored.

- **stale** = `rag_state_needs_reindex(state, profile)` is true;
- **missing** = a test item's chat id has no enabled state with a non-null
  active generation;
- **index_error** = state `status == "failed"` or non-empty `last_error` in
  scope;
- **embedding_error** = any row diagnostics `embeddings_error` or
  `embeddings_unavailable`, failed embedder preflight, or unavailable FTS when
  lexical/hybrid is requested.

Any of these is `BLOCKED` (the measurement would be invalid), not `FAIL`.
Runtime provider failure: all provider calls failing -> `BLOCKED`; item error
rate `> 0.05` -> `INCONCLUSIVE`; individual errors within that rate are
reported, excluded from judging and included in denominators as stated.

Retrieval gates on sealed `test` answerable items, production `hybrid`:

- `recall@10 >= 0.85` and `context_recall >= 0.95`;
- `MRR >= 0.60`;
- hybrid `recall@10` and `MRR` are not lower than lexical by more than 0.02;
- `paraphrase` vector `recall@10 >= 0.70` (at least 30 paraphrase items);
- retrieval p95 latency after warm-up `<= 2.0 s` on the host;
- lexical recall on the paraphrase stratum and content-token overlap are
  reported as diagnostics alongside the gate values.

Answer gates:

- reliability gates (failure maps to `INCONCLUSIVE`, not `FAIL`):
  deterministic provider error rate on all test items `<= 0.05`; judge error
  rate on all test items `<= 0.05`; two independent judges, both population
  kappas (answerable and unanswerable) `>= 0.60`, `disputed_rate <= 0.10`, no
  independence conflicts;
- quality gates:
  - deterministic answer rate on all answerable test items `>= 0.95`
    (`status == "answered"` numerator, all answerable including errors in the
    denominator);
  - on judged answerable items: agreed `supported >= 0.75` and agreed
    `supported + partially_supported >= 0.90` (denominator: all judged
    answerable items; disputed counts against both; separate `unsupported` gate
    is omitted because it is implied by the exhaustive labels and the sum gate);
  - citation precision (minimum judge, micro over cited markers) `>= 0.90`;
  - on judged unanswerable items: agreed `correct_refusal >= 0.85` and agreed
    `false_answer <= 0.10` (denominator: all judged unanswerable items; disputed
    counts as not correct and is covered by `disputed_rate`).

## Verdict precedence

Ordered decision table (first matching row wins; tests cover combinations):

1. Missing precondition -> `BLOCKED`: missing provider credentials (always
   `BLOCKED`; if a manifest-verified frozen dataset was supplied, retrieval-only
   diagnostics are attached to the same verdict), missing model files, copy
   failure, stale/missing/failed index or embedding error in scope, invalid or
   frozen-manifest-mismatched dataset.
2. Insufficient sample (below test minima), judge reliability failure (kappa,
   disputed rate, judge errors, single/zero independent judges, independence
   conflict), or completed run with provider errors above the threshold ->
   `INCONCLUSIVE`. Provider/judge error rates and agreement are reliability
   gates and always map here, never to row 3.
3. Any applicable retrieval or answer **quality** gate violated -> `FAIL`.
4. All applicable gates pass -> `PASS`.

Exit codes follow the verdict (`0` PASS, `1` FAIL, `3` INCONCLUSIVE, `4`
BLOCKED; `2` only for usage/crash without a verdict).

## Reporting contracts

- Confidence intervals at 95%: Wilson intervals for proportions/rates
  (including citation precision and agreement proportions); nonparametric
  bootstrap with 10,000 resamples and fixed seed for mean recall@10,
  `context_recall`, MRR and Cohen’s kappa, reporting n and denominator.
- `verdict.json` schema: `schema_version`, `verdict`, `generated_at`,
  `run_dir`, tool git revision and dirty flag, `gates` list with
  `name/actual/threshold/n/denominator/status`, `sample_sizes`, `models`
  (generator, answer pairs, judges), `missing_preconditions`, `reasons`,
  `limitations`, `evidence` list with `path/sha256/bytes`.
- `report.md` states verdict, gate table with denominators and CIs, model
  independence metadata, cleanup status and the limitations below.

## Residual risks

- Synthetic questions are generated from archive evidence, so they can still
  overestimate retrieval compared with real user phrasing. Replace or
  supplement them with real questions collected from the per-chat
  archive-question flow when available (there is no `/ask` command).
- Judge models can share blind spots. Independent models, blinding,
  deterministic checks and reported agreement expose uncertainty but are not
  human ground truth.
- The current executor has no provider key access, so the default unattended
  outcome today is `BLOCKED` after preflight; retrieval diagnostics are
  available only with a manifest-verified frozen dataset.
