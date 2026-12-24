# RAG verification report: retrieval and answer quality

Date: 2026-12-24.
Plan: `docs/plan.md` (rewritten 2026-12-24).
Run directory: `/tmp/opencode/rag_verify/run-20261224T131739Z`.
Verdict: **`INCONCLUSIVE`** (exit code 3).

> The thresholds in this report are internal project acceptance criteria from
> `docs/plan.md` (KPI hypotheses), not external industry benchmarks. The
> verdict only records whether the run meets those project criteria; it does
> not prove that the thresholds are objectively correct or that RAG is
> useless.

This document contains only aggregated metrics, identifiers and hashes.
Raw questions, message texts and per-row evidence stay outside git in the
`0700` run directory (`0600` files); they are not reproduced here.

## 1. Run context

- Owner: `2000000001`; indexed scope: 7 enabled chats (all non-campaign).
- Seed: `20261224`.
- Tool git revision: `80bdc3b4c046016f0b232c5a63d0ebc3cf2142ae` (dirty worktree).
- Environment: Python `3.14.4`, SQLite `3.46.1`.
- Embedding profile: `intfloat/multilingual-e5-small`, revision
  `614241f622f53c4eeff9890bdc4f31cfecc418b3`, variant `model_int8.onnx`,
  dimension `384`, max tokens `512`, fingerprint
  `4dfe8acb08ebf571eb6152d15f59180f`, chunker `1`.
- Production database was copied through the SQLite backup API from a
  read-only connection; `PRAGMA integrity_check` passed. Both DB copies and
  their `-wal`/`-shm` sidecars were removed after the run; cleanup status is
  recorded in `verdict.json`.

## 2. Models and independence

| role | provider/model | reasoning_effort |
|---|---|---|
| answer (existing role path) | `tokenharbor/deepseek-v4.1-flash:free` | configured provider setting (`medium`) |
| generator | `tokenharbor/deepseek-v4.1-flash:free` | `low` |
| judge 1 | `tokenharbor/deepseek-v4.1-flash:free` | `low` |
| judge 2 | `tokenharbor/deepseek-v4.1-flash:free` | `high` |

**Single-provider diagnostic mode.** Only one provider key/model pair was
available in the execution environment. The run therefore deliberately used
one model with different reasoning efforts for the generator and the two
judge passes. This is a resource constraint and is recorded as
`emulate_same_model=true` with `independence_conflict` entries. Different
reasoning efforts are not independent models; answer-quality gates are
excluded from the verdict by the plan's independence rule, so the
answer-quality verdict is `INCONCLUSIVE`.

## 3. Benchmark dataset

Schema version 1, built from the production DB copy by
`tools/rag_eval_build.py`; generator model
`tokenharbor/deepseek-v4.1-flash:free` at `reasoning_effort=low`,
temperature `0`, prompt hash
`c8fbd7e0efa909ca0a19ca7e2c53965178cee2e6cb22514ab412ddafc9c210e0`.

- Targets: 140 answerable (`70 direct`, `70 paraphrase`) + `40 unanswerable`;
  all targets reached, shortfall `0` in every stratum.
- Splits: `dev = 36` (`14 direct`, `14 paraphrase`, `8 unanswerable`);
  `test = 144` (`56 direct`, `56 paraphrase`, `32 unanswerable`).
- Per-chat split counts (`dev/test`):
  `-1000000000001` 6/20, `-1000000000002` 5/21,
  `-1000000000003` 5/21, `-1000000000004` 5/21,
  `-1000000000005` 5/21, `-1000000000006` 5/20,
  `-1000000000007` 5/20.
- Dataset hash:
  `73a593c727c2a4826f0ee50286ebc24d72297bee8d8114135670371507301597`.
- Manifest hash:
  `ce5fc7db84b74f2ee7af5095fbd6af388a69cf39a35fa0458e5ab09ac0ad3525`.
- Normalization: NFKC, casefold, `ё -> е`, token pattern `[^\W_]+`,
  content tokens ≥ 2 chars, frozen stopword list of 365 entries; stopword
  hash `52bf596e3c732af684e5f75b5d1788541bf04bfefa46e31613169f2d19741ec1`,
  normalization hash
  `4935603bfcd90fc023f7c07a8ef2a64c11b7d2c1260d7f043f4249840099ba00`.
- Generation: 184 attempts, 180 accepted; rejected reasons:
  `absence_failed=1`, `near_duplicate=2`, `duplicate_question=1`;
  `paraphrase` rejections `0`; usage `72 918` prompt / `73 665` completion /
  `146 583` total tokens.
- Unanswerable absence checks: 41 checked, 40 accepted, 1 rejected;
  `fts_matches=0`, `message_matches=3`; 13 868 owner messages scanned.
- Overlap statistics:
  - direct: mean shared content unigrams `3.1` (max `9`), mean shared
    four-grams `0.129` (max `3`);
  - paraphrase: mean shared content unigrams `0.271` (max `1`), shared
    four-grams `0` (max `0`);
  - unanswerable: `0` overlap.
- Near-duplicate threshold: cosine `0.95` using the configured local
  embedding profile.

## 4. Retrieval results

All modes run with `--retrieval-only`; metrics are over answerable items
with gold ids (dev 28, test 112). Latency is after embedder warm-up.

### Test split (112 gold items)

| mode | recall@10 | hit@10 | MRR | context_recall | p50 s | p95 s |
|---|---:|---:|---:|---:|---:|---:|
| hybrid | 0.6108 | 0.6607 | 0.5147 | 0.6379 | 0.181 | 0.235 |
| lexical | 0.5266 | 0.5446 | 0.4371 | 0.5502 | 0.066 | 0.098 |
| vector | 0.6171 | 0.6696 | 0.5050 | 0.6366 | 0.179 | 0.249 |

- Paraphrase stratum vector `recall@10`: `0.3624` (56 items).
- Hybrid vs lexical: `recall@10` +0.0842, MRR +0.0776 (both within the
  "not worse than lexical by more than 0.02" rule).
- Hybrid retrieval p95 latency: `0.235 s` (gate `<= 2.0 s`).

### Dev split (28 gold items)

| mode | recall@10 | hit@10 | MRR | context_recall | p50 s | p95 s |
|---|---:|---:|---:|---:|---:|---:|
| hybrid | 0.7262 | 0.7500 | 0.5260 | 0.6875 | 0.212 | 0.304 |
| lexical | 0.5714 | 0.5714 | 0.4726 | 0.5714 | 0.062 | 0.086 |
| vector | 0.7347 | 0.7500 | 0.5498 | 0.7500 | 0.161 | 0.191 |

## 5. Answer results

Hybrid mode on the test split (144 items), using the existing provider/role
path on the answer DB copy:

- answer rate on answerable items: `0.7679` (86/112; gate `>= 0.95`);
- deterministic valid-citation rate on answerable items: `0.7679`;
- rows with removed markers: `0`; removed markers total: `0`;
- refusal rate on unanswerable items: `1.0` (32/32);
- `no_evidence_count`: `0`;
- provider error rate on all items: `0.0`; on answerable items: `0.0`;
- judge error rate (before judge aggregation): `0.0`;
- retrieval latency: p50 `0.187 s`, p95 `0.264 s`;
- answer latency (total tool wall time): p50 `2.5034 s`, p95 `6.1855 s`;
- retrieval metrics in answer mode match the test hybrid run
  (`recall@10 = 0.6108`, `context_recall = 0.6379`, `MRR = 0.5147`).

## 6. Automated judging

Two judge passes were executed (same provider/model, `low` and `high`
reasoning). Because of the recorded independence conflict, the gate
aggregation excludes all 144 items (`judged_total = 0`); the following
values are **diagnostic only**, explicitly excluded from gate decisions.

- Judged items: 144 (112 answerable, 32 unanswerable); judge errors: 0.
- Answerable labels: `supported 64`, `partially_supported 12`,
  `unsupported 1`, `refused_or_empty 26`.
- Unanswerable labels: `correct_refusal 32`, `false_answer 0`.
- `supported` rate: `0.5714` (95% Wilson CI `0.4789–0.6592`).
- `supported + partially_supported`: `0.6786` (95% CI `0.5874–0.7579`).
- Citation precision: `0.8907` over 183 citation tuples
  (95% Wilson CI `0.8372–0.9281`).
- `correct_refusal`: `1.0` (95% CI `0.8928–1.0`);
  `false_answer`: `0.0` (95% CI `0.0–0.1072`).
- Disputed rate: `0.0625` (9/144; 95% CI `0.0332–0.1145`);
  exact agreement: `0.9375` (answerable `0.9196`, unanswerable `1.0`).
- Unweighted Cohen's kappa: answerable `0.8554`
  (bootstrap 95% CI `0.7555–0.9376`, n=112); unanswerable `1.0`
  (n=32).
- Gate aggregation (`judgments.json`): all judge-derived rates are absent
  because every test item is marked as an independence conflict.

## 7. Gate table and verdict

Ordered precedence: missing precondition -> `BLOCKED`; insufficient sample /
reliability failure (including independence conflict) -> `INCONCLUSIVE`;
quality gate violation -> `FAIL`; all applicable gates pass -> `PASS`.

| gate | actual | threshold | n | denominator | status |
|---|---:|---|---:|---:|---|
| recall@10 | 0.6108 | >= 0.85 | 112 | 112 | FAIL |
| context_recall | 0.6379 | >= 0.95 | 112 | 112 | FAIL |
| MRR | 0.5147 | >= 0.60 | 112 | 112 | FAIL |
| hybrid vs lexical recall@10 | +0.0842 | >= -0.02 | — | — | PASS |
| hybrid vs lexical MRR | +0.0776 | >= -0.02 | — | — | PASS |
| paraphrase vector recall@10 | 0.3624 | >= 0.70 | 56 | 56 | FAIL |
| retrieval p95 latency | 0.235 s | <= 2.0 s | 144 | 144 | PASS |
| answer rate answerable | 0.7679 | >= 0.95 | 86 | 112 | FAIL |
| provider error rate all | 0.0 | <= 0.05 | 0 | 144 | PASS |
| judge error rate | 0.0 | <= 0.05 | 0 | 144 | PASS |
| kappa answerable | — | >= 0.60 | 0 | 0 | INCONCLUSIVE |
| kappa unanswerable | — | >= 0.60 | 0 | 0 | INCONCLUSIVE |
| disputed rate | — | <= 0.10 | 0 | 0 | INCONCLUSIVE |
| two independent judges | 0 | == 2 | — | — | INCONCLUSIVE |
| independence conflict | 144 | == 0 | 144 | 144 | INCONCLUSIVE |
| supported | — | >= 0.75 | 0 | 0 | INCONCLUSIVE |
| supported + partially_supported | — | >= 0.90 | 0 | 0 | INCONCLUSIVE |
| citation precision | — | >= 0.90 | 0 | 0 | INCONCLUSIVE |
| correct_refusal | — | >= 0.85 | 0 | 0 | INCONCLUSIVE |
| false_answer | — | <= 0.10 | 0 | 0 | INCONCLUSIVE |

**Verdict interpretation.** The verdict is `INCONCLUSIVE` because the
independence conflict makes the judge reliability gates inconclusive by
precedence. Independently of that, the retrieval quality gates and the
deterministic answer-rate gate also failed; if independent judges were
available, the same run would proceed to `FAIL` unless those quality gates
were fixed.

## 8. Limitations

- Synthetic questions and model judges are proxies, not human ground truth.
- Different reasoning efforts of the same provider/model are not independent
  models.
- Single-model diagnostic mode was chosen deliberately because only one
  provider key/model pair was available in the execution environment; the
  answer-quality verdict is `INCONCLUSIVE` by the plan's independence rules.
- The synthetic benchmark can still overestimate retrieval compared with
  real user phrasing; real questions from the per-chat archive-question flow
  are not included.

## 9. Evidence bundle

Raw evidence stays outside git under the `0700` run directory; files are
`0600`. The evidence index (`evidence.json`) records:

| file | bytes | SHA-256 |
|---|---:|---|
| `verdict.json` | 8997 | `d2df623008fa59f9f2f8e92678e91f8be98c384684683120f410c79038adbe00` |
| `report.md` | 4441 | `3c098a95d021a4e159adfbb6cf83ecd57ffe7c7f2e86e772aebfd22e2963496b` |
| `dataset.json` | 247420 | `42a7996f0f0f906f72e5b54bf839ca308d84f252a463a9b98a627e0224435d65` |
| `dataset.json.manifest.json` | 88217 | `8b4bec33438cf2df93bdd4cb6d92d9a4f2ee66a1c5a00fd2ec57f6d6c80fa0a7` |
| `retrieval.json` | 29307890 | `61bb177a52b873123e3dc5373d635c623d911ae3646588e6bfe63b48c262f3ac` |
| `answers.json` | 7804388 | `a41f02787949f815c321fb68d8c2d6fb7c77db0cdc2c93dd96c5920904dfad55` |
| `judgments.json` | 19401 | `78958cfcef1a9f9c7ded958315b46d3fb607d037f77ec5a5c7adf30e6d322bbd` |

DB copies `retrieval.db` and `answer.db` (and SQLite sidecars) were removed;
`cleanup.db_copies_removed = true` in `verdict.json`.

## 10. Reproducibility checks

- Full unit suite before the measured run:
  `./venv/bin/python -m pytest -q tests/test_bot_service.py` -> `206 passed`,
  3 existing Pydantic warnings.
- Targeted re-run after the final wording edit:
  `BOT_TESTS_ONLY=test_rag_eval ./venv/bin/python -m pytest -q tests/test_bot_service.py`
  -> passed.
- `py_compile` for all evaluation tools and `service/rag_query.py`, and
  `git diff --check` -> clean.
- Measured run command (provider key supplied through the environment, never
  printed):

```bash
./venv/bin/python tools/rag_verify.py \
  --out /tmp/opencode/rag_verify/run-$(date -u +%Y%m%dT%H%M%SZ) \
  --seed 20261224 \
  --emulate-same-model \
  --generator-model 'tokenharbor/deepseek-v4.1-flash:free@low' \
  --judge-model 'tokenharbor/deepseek-v4.1-flash:free@low' \
  --judge-model 'tokenharbor/deepseek-v4.1-flash:free@high'
```

## 11. Implemented artifacts

- `tools/rag_eval.py` — versioned dataset validation, path guard, explicit
  metric denominators, separated retrieval/answer timings.
- `tools/rag_eval_build.py` — benchmark builder, hygiene/decontamination,
  deterministic split, manifest and checkpoints.
- `tools/rag_eval_judge.py` — blinded payloads, strict JSON validation,
  aggregation, agreement/kappa, Wilson/bootstrap CIs.
- `tools/rag_verify.py` — orchestrator, preflight, SQLite backup copies,
  gates, ordered verdict, evidence index, cleanup.
- `tools/rag_eval_common.py` — shared provider/model helpers.
- `service/rag_query.py` — additive `retrieval_elapsed_sec` diagnostic on
  every return path; no answer/status behavior change.
- `tests/test_bot_service.py` — extended `test_rag_eval` coverage.
- `docs/plan.md` — documented single-provider diagnostic mode and the
  resource-constrained limitation.
