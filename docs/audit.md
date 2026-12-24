# Re-audit of rewritten `docs/plan.md`

Date: 2026-12-24. Audited document: `docs/plan.md` (rewritten version, 397 lines).
Production data was inspected read-only (`sqlite3` URI `mode=ro`, `PRAGMA query_only=ON`);
no production file was changed.

## Overall assessment

The rewritten plan addresses all 21 findings from the previous audit in substance.
The no-credentials policy is now explicit, the judge payload and error handling are
separated, aggregation and verdict precedence are specified, the dataset schema and
hygiene rules are concrete, and the timing fix is correctly scoped to include one
additive diagnostic in `service/rag_query.py`.

A few residual ambiguities and one new contradiction remain. They are smaller than
the previous findings but still affect implementation and verdict reproducibility:

- **Local correctness:** one verdict-precedence contradiction for the frozen-dataset
  no-key case, one contradiction in the `no_evidence` defect list, and one ambiguous
  error-gate classification.
- **Integrity:** kappa population (`both` vs three strata) and disputed-item wording
  are not fully consistent; generator/judge model selection is not specified.
- **Soundness:** cleanup on crash and unanswerable decontamination normalization are
  underspecified; provider quota/cost for the larger benchmark is not estimated.

## Status of the previous 21 findings

| # | Status | Note |
|---|---|---|
| 1 | Addressed | Single no-credentials policy; see residual finding R1 for verdict precedence. |
| 2 | Addressed | Judge payload has `answerable`/`stratum`; deterministic errors stay outside judge. |
| 3 | Mostly addressed | Aggregation/citation rules added; kappa/disputed wording still ambiguous (R2). |
| 4 | Addressed | Redundant `unsupported` gate removed; answer-rate gate added. |
| 5 | Addressed | Additive `retrieval_elapsed_sec` in `service/rag_query.py` explicitly allowed. |
| 6 | Addressed | Versioned schema and validation rules added; `lang` required. |
| 7 | Addressed | Scope and stale/missing/error definitions added. |
| 8 | Addressed | Paraphrase limited by shared content unigrams and reported overlap. |
| 9 | Mostly addressed | Hygiene rules concrete; extraction/normalization details remain (R6). |
| 10 | Mostly addressed | Independence by actual pairs; model-selection rule missing (R4). |
| 11 | Mostly addressed | Ordered table added; frozen-dataset and error-gate conflicts remain (R1, R3). |
| 12 | Addressed | No language stratification; per-question `lang` enforced. |
| 13 | Addressed | Explicit `--db`/`--out`/`--run-dir`, inode/symlink guard, report command update. |
| 14 | Addressed | `umask 077`, all files `0600`, stdout not persisted; crash cleanup remains (R5). |
| 15 | Addressed | Build targets, 20/80 split, test minima and insufficient-sample rule added. |
| 16 | Addressed | Defect list now describes the actual metric gaps; see R7 for `no_evidence`. |
| 17 | Addressed | Wilson/bootstrap CIs, manifest fields and `verdict.json` schema added. |
| 18 | Addressed | Retry ownership and distinct exit codes specified. |
| 19 | Addressed | WAL optional, free-space threshold, five-run retention added. |
| 20 | Addressed | `/ask` replaced by the per-chat question flow. |
| 21 | Addressed | Test list expanded to the new contracts. |

## Residual and new findings

### R1. `важно` — Verdict precedence contradicts the frozen-dataset no-key policy

- **Location:** `docs/plan.md:60-63`, `docs/plan.md:359-361`.
- **Problem:** the no-credentials policy says that with a manifest-verified frozen
  dataset supplied via `--dataset`, retrieval-only diagnostics run and are attached
  to a `BLOCKED` verdict. But verdict precedence row 1 says `BLOCKED` for
  "credentials **without** a frozen-dataset diagnostic". If credentials are missing
  **with** a frozen-dataset diagnostic, that condition is false, and no later row
  explicitly maps this case to `BLOCKED` (row 2 can map zero judges to
  `INCONCLUSIVE`, which contradicts the policy).
- **Evidence:** plan lines 60-63 and 359-361; `docs/plan.md:168-170` says zero
  independent judges makes the answer verdict `INCONCLUSIVE`.
- **Why it matters:** the exact path the plan describes for running retrieval
  diagnostics without keys can produce `INCONCLUSIVE` or `BLOCKED` depending on
  implementation order.
- **Recommendation:** make row 1 say that missing credentials always produce
  `BLOCKED`, with optional retrieval-only diagnostics attached when a verified
  frozen dataset is supplied; or add an explicit exception row before row 2.

### R2. `важно` — Kappa population and disputed-item aggregation wording are ambiguous

- **Location:** `docs/plan.md:194-197`, `docs/plan.md:211-214`,
  `docs/plan.md:344-353`.
- **Problem:** the schema defines three strata (`direct`, `paraphrase`,
  `unanswerable`), but agreement says kappa is computed "within each stratum
  separately" and then requires "**both** stratum kappas >= 0.60". It is unclear
  whether the two populations are answerable (`direct + paraphrase`) and
  unanswerable, or three separate strata. Also, line 195 says gate rates "use
  agreed categories only", while the same sentence says disputed items "count as
  not supported/not correct"; that reads as excluding disputed items from the
  denominator in one clause and including them as failures in the next. The
  denominator of `disputed_rate` (all judged test items vs answerable/unanswerable)
  is not stated.
- **Evidence:** schema strata at `docs/plan.md:100`; aggregation at
  `docs/plan.md:194-197`; agreement at `docs/plan.md:211-214`; gates at
  `docs/plan.md:344-353`.
- **Why it matters:** different readings produce different kappa gates and
  supported/refusal rates, so the same judge output can yield different verdicts.
- **Recommendation:** define the exact kappa populations (for example, two:
  answerable and unanswerable, or three: direct, paraphrase, unanswerable), state
  that disputed items remain in the denominator and count only in the failure
  numerator, and define the `disputed_rate` denominator explicitly.

### R3. `важно` — Provider/judge error gates conflict with verdict precedence

- **Location:** `docs/plan.md:337-345`, `docs/plan.md:362-366`.
- **Problem:** deterministic provider error rate and judge error rate are listed
  under "Answer gates" (`<= 0.05`), but verdict precedence puts provider errors
  above threshold and judge errors in row 2 (`INCONCLUSIVE`), while row 3 says any
  applicable retrieval or answer quality gate violation is `FAIL`. It is not clear
  whether exceeding `provider_error_rate_all > 0.05` or `judge_error_rate > 0.05`
  is a quality gate (`FAIL`) or a reliability failure (`INCONCLUSIVE`).
- **Evidence:** plan lines 342-345 and 362-366.
- **Why it matters:** the same error-rate failure can map to two different
  verdicts; the tests for gate outcomes cannot be written unambiguously.
- **Recommendation:** explicitly classify provider/judge error rates as reliability
  gates that always map to `INCONCLUSIVE` (and exclude them from the row 3
  "quality gate" set), or move them out of the "Answer gates" list into a
  separate reliability section.

### R4. `важно` — Generator and judge model selection is not specified

- **Location:** `docs/plan.md:160-172`, `docs/plan.md:250-255`,
  `docs/plan.md:272-275`.
- **Problem:** the plan defines independence requirements and says exact
  provider/model IDs go into the manifest/verdict, but does not define how the
  non-interactive run chooses generator and judge models. `MODEL_CONFIG.txt` has
  active/admin/guest/reserve model slots and provider defaults, but no generator
  or judge slots; the run command has only `--out` and `--seed`. There is no rule
  for which available `(provider, model)` pairs are eligible, in what order they
  are selected, how a model is declared "available", or how to override them.
- **Evidence:** `MODEL_CONFIG.txt` has provider blocks and active/role/reserve
  settings but no generator/judge selection; `docs/plan.md:272-275` command has no
  model flags; plan lines 162-172 rely on "available" pairs.
- **Why it matters:** the tool cannot be configured reproducibly from the
  documented command, and independence conflicts/single-judge outcomes depend on
  an unspecified selection algorithm.
- **Recommendation:** specify the selection rule (config keys/CLI flags, preference
  order, fallback when fewer than two independent pairs exist) and how key
  availability maps to candidate models. Include selected IDs in preflight output
  and tests.

### R5. `важно` — Crash cleanup and the run-directory marker are undefined

- **Location:** `docs/plan.md:285-289`, `docs/plan.md:298-304`.
- **Problem:** the plan says DB copies are "always removed after the verdict" and
  older run directories are pruned only when they contain "the tool's marker
  file", but never defines the marker file name/content or when it is written. If
  the process crashes before the verdict, the copies remain in the run directory;
  if the marker is not written at directory creation, the pruning rule will not
  remove them. The retention logic could also leave stale private copies
  indefinitely after repeated crashes.
- **Evidence:** plan lines 285-289 and 298-304; no marker definition elsewhere in
  the plan.
- **Why it matters:** private message copies and reports can accumulate on disk
  despite the stated privacy/cleanup contract.
- **Recommendation:** define a marker file created immediately after the run
  directory is created (before the DB copy), clean DB copies in a `finally` block
  on both success and failure, and make pruning recognize the marker and current
  user before deleting; test crash-path cleanup.

### R6. `улучшение` — Unanswerable absence check lacks normalization/scope details and is very strict for numbers/dates

- **Location:** `docs/plan.md:147-154`.
- **Problem:** the absence check requires extracting "normalized content tokens,
  numbers and dates" and rejecting if any number/date occurs anywhere in the
  selected owner's `rag_messages`, if a "quoted name or phrase" occurs, or if an
  FTS AND query over "distinctive content tokens" returns any chunk. The rules do
  not define number/date normalization (e.g. `6 700` vs `6700`, `27.09.2026` vs
  Russian date wording), how quoted names/phrases are extracted, which tokens are
  "distinctive", or that the FTS query is restricted to the selected owner's
  active-generation chunks (the FTS table is global).
- **Evidence:** current DB read-only scan of 13 868 `rag_messages` texts found
  1 025 distinct numeric tokens; common values such as `2027` occur 81 times and
  `2026` 129 times, while e.g. `14999` occurs 0 times. Thus a strict "any
  number/date anywhere" rule rejects many natural future/price questions and needs
  explicit normalization to be both reproducible and able to reach the 40-item
  target.
- **Why it matters:** inconsistent extraction can either accept a question whose
  fact exists in the archive (invalid unanswerable item) or reject almost all
  numeric/future questions (target unreachable).
- **Recommendation:** define the exact normalization and extraction rules, scope
  FTS/absence checks to the selected owner and active-generation chunks, record
  the normalized terms/numbers/dates and match counts, and verify on the dev
  split that 40 unanswerable items can actually be produced.

### R7. `улучшение` — `no_evidence` is listed as a defect to fix but retained in the refusal rate

- **Location:** `docs/plan.md:66-72`, `docs/plan.md:236-239`.
- **Problem:** the defect list says "`no_evidence` is grouped with refusals in
  `REFUSED_STATUSES` even though `error` is not" under "Known defects to fix",
  while the tooling section defines `refusal_rate_unanswerable` as including
  `no_evidence`. Either `no_evidence` is a valid refusal for unanswerable items
  (then it should not be in the defect list) or it must be reported separately.
- **Evidence:** plan lines 70-71 and 238-239; current
  `tools/rag_eval.py:50` defines `REFUSED_STATUSES = ("refused",
  "refused_uncited", "no_evidence")`.
- **Why it matters:** the implementer does not know whether to change the metric
  or keep it, and tests for refusal rate will be ambiguous.
- **Recommendation:** decide the semantics explicitly: for unanswerable items,
  `no_evidence` is a deterministic refusal and should be counted as such (remove
  it from the defect list), while for answerable items it should be reported
  separately from model refusals in diagnostics; update the summary keys/tests
  accordingly.

### R8. `улучшение` — Minor contract details remain unspecified

- **Location:** `docs/plan.md:93-94`, `docs/plan.md:118-120`,
  `docs/plan.md:236-242`, `docs/plan.md:282-283`.
- **Problem:** `date_from`/`date_to` format and validation are not defined; the
  20/80 split is stratified per stratum but not by chat, so test may not preserve
  chat coverage; owner auto-selection tie-break is undefined; and
  `valid_citation_rate_answerable` has no explicit numerator/denominator.
- **Evidence:** plan lines 93-94, 108, 118-120, 236-242, 282-283.
- **Why it matters:** these details affect reproducibility and test assertions,
  though they are straightforward to fill in.
- **Recommendation:** specify ISO date format, stratify the split by chat as well
  as stratum (or record chat coverage), define a deterministic owner tie-break
  (`BLOCKED` on a tie is also acceptable), and state the exact formula for
  `valid_citation_rate_answerable`.

### R9. `вопрос` — Provider quota/cost for the larger benchmark and two judges is not estimated

- **Location:** `docs/plan.md:118-124`, `docs/plan.md:174-182`,
  `docs/plan.md:250-255`.
- **Problem:** the plan targets 140 answerable + 40 unanswerable questions,
  answer generation for all of them, plus two judge passes. It does not estimate
  provider calls/tokens or state a budget; the active answer provider is
  TokenHarbor free level, which the config says spends a shared 7-day allowance
  and then returns 429.
- **Evidence:** `MODEL_CONFIG.txt:60-63` describes the free level's shared 7-day
  allowance and 429 behavior; `MODEL_CONFIG.txt:122,131-134` shows active/role
  models on `tokenharbor/deepseek-v4.1-flash:free`.
- **Why it matters:** a run may stop mid-benchmark or mid-judging on quota rather
  than on quality, producing `BLOCKED`/`INCONCLUSIVE` after spending time and
  tokens; the plan does not say how to resume or whether partial results are
  reused.
- **Recommendation:** add a call/token estimate and a provider budget, state
  whether dataset generation and judging are resumable/cached, and document the
  expected outcome when quota is exhausted (prefer a clean `BLOCKED` with progress
  recorded).
