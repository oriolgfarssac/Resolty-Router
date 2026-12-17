# Auto Mode v1: Phase 1.5 report (accuracy and optimization, Router only)

Branch `codex/gemini-wallet-holds`. Frozen system: commit `4683e91` (classifier `auto-cpu-2`, policy `auto-policy-2`, profiles `auto-profiles-2`). Nothing was pushed or deployed. No migrations were applied and the App is unchanged.

## 0. How to read the numbers

| Kind | What it is | Where |
|---|---|---|
| **Measured** | Real API calls, real timings | LLM classifier accuracy, latency, tokens and cost (§3); CPU latency (§4.6); spend (§3.4) |
| **Simulated** | Offline routing of synthetic examples with the real ranker, registry and policy. "Hybrid (measured labels)" plugs the real Haiku replies into the escalated requests. | All routing outcomes (§4) |
| **Theoretical upper bound** | The LLM is replaced by the true labels (hybrid oracle), or every label is true (oracle) | Marked "upper bound" |

The routing judge is unchanged from Phase 1:
- **Under-provisioning:** the chosen model's level for the true task is below the true difficulty, or a capability is missing.
- **Over-escalation:** the level is above the acceptable maximum and the cost is more than 1.25 × the cheapest acceptable model's.

All examples are synthetic. Claude wrote and labelled them, so real traffic will be harder (§8).

## 1. Summary

**Holdout results.** The fresh 200-example holdout was evaluated once, with everything frozen. Full credit, all providers:

| Routing mode | Acceptable | Under | Over | Paid share |
|---|---|---|---|---|
| Hybrid, measured Haiku labels (production path) | **0.970** | **0.015** | **0.015** | 9% |
| Degraded (no LLM; conservative fallback) | 0.940 | 0.040 | 0.020 | 0% |
| CPU only | 0.955 | 0.035 | 0.010 | 0% |
| Hybrid oracle (upper bound) | 0.980 | 0.010 | 0.010 | 9% |
| Phase 1 system on the same holdout (hybrid conservative) | 0.885 | 0.065 | 0.050 | 28% |

- **Targets.** Hybrid meets every Phase 1.5 target on the holdout: ≥ 95% acceptable, ≤ 2% under, ≤ 10% over, ≥ 90% per language, zero violations, p95 < 50 ms and paid share < 30%. Degraded and CPU-only miss the under-provisioning target.
- **Classifier choice.** Haiku 5.5 beat GPT-6 Luna on the same 200 validation prompts on every measure except cost per call (§3). It is now classifier 1 with a 1.5 s deadline. Luna is the fallback, with 2.5 s.
- **Spend.** Actual paid spend for the whole phase was **$0.0386786** of the approved $0.10.
- **Regression still open.** The conservative fallback still scores below CPU-only, on all three splits. The gap narrowed but did not close. §7 recommends using the plain CPU labels in degraded mode, which needs a founder decision.

## 2. What changed

**Data**
- Train grew from 450 to 1,105 examples: ca 356, en 324, es 379, mixed 46. 190 of them are data analysis.
- Validation grew from 100 to 200 examples.
- New `holdout` split of 200 examples (ca 60, en 66, es 61, mixed 13). It was written before any tuning and not inspected until the final run.
- The Phase 1 evaluation set (100) is kept for regression only, because it was inspected during Phase 1.
- No split shares a group or a text (`tools.auto_dataset_check`).

**Classifier** (`auto/decision.py`, new; shared by the Router and the trainer)
- **Difficulty by expected loss.** The level is chosen by expected loss: under-provisioning costs 3×, being two levels too high costs 1×, and each level adds a small price cost. This replaced the fixed quantile; the tuner chose it.
- **Separate fallback search threshold.** The conservative fallback has its own `conservative_search` threshold (0.3). Before, the escalation band's low edge (0.05) also forced search on every unsure request, which was the main cause of the Phase 1 regression.
- **Follow-ups.** Short follow-ups lean towards the previous turn's task and level (α = 0.2).
- **Error detector.** A small head was trained on out-of-fold predictions to flag requests whose CPU labels would misroute; its calibrated ECE is 0.022. The tuner found no threshold that helped, so it is **off** (`error: 1.01`). It is kept for Phase 3 data.
- **Merge rule.** "llm" (trust the LLM) or "safe" (never below the CPU's likely level). The tuner chose "llm".
- **Tuning.** Every threshold was set by coordinate descent on validation routing outcomes. The objective was 3·under + over for hybrid, plus half that for degraded, plus 0.1 × escalation, with escalation capped at 35%.

**Profiles** (`tools/auto_profiles.py`, rules `auto-profiles-2`; still `benchmark_prior` only)
- Each task's level now comes with a confidence (high / medium / low / none), stored in `models.json`.
- Coding no longer uses the FrontierMath proxy for every model. §5 has the rules.

**Ranking**
- Dominance pruning compares models within one processor only, so a pruned model never costs a cross-processor fallback.
- The previous model is never pruned, because its warm cache can make it cheaper than its list prices (`auto-policy-2`).

**Reliability**
- The route fingerprint ignores `budget_usd`, `model_stats` and `history.idle_seconds`. An App retry after the balance moved now replays the decision instead of returning 409 `route_conflict`.
- A concurrent duplicate now waits for the classifier deadline cap + 1 s. It used to wait a fixed 1.5 s, which was shorter than the new 1.5 s classifier deadline plus ranking time. This change came after the freeze and affects no routing decision.
- Each classifier model sets its own deadline in the registry (`timeout_ms`). `AUTO_CLASSIFIER_TIMEOUT_SECONDS` is now the cap; its default is 2.5 s.

**Tools**
- `tools/auto_llm_eval.py`: the capped paid comparison.
  - It refuses a limit above $0.10.
  - It books each call's worst case before sending it.
  - `--only-escalated` sends only the requests the frozen CPU classifier would escalate.
- `tools/auto_eval.py`: reports CPU-only, degraded, hybrid with measured labels and hybrid oracle side by side. New flags: `--llm`, `--weights` and `--dominance`.

## 3. Paid classifier comparison (measured)

**Setup**
- The same 200 validation prompts went to each model.
- The prompt, schema and settings were the production ones: structured output, thinking disabled on Anthropic, low reasoning on OpenAI, `store: false`, and 160 output tokens.
- The measurement timeout was 10 s, so the latency tail is visible.

### 3.1 Results

| | Claude Haiku 5.5 | GPT-6 Luna |
|---|---|---|
| Valid replies | 200 / 200 | 198 / 200 (2 incomplete: reasoning used the token cap) |
| Task accuracy | **0.795** | 0.727 |
| Difficulty exact | **0.770** | 0.641 |
| Difficulty within 1 | **1.000** | 0.985 |
| Difficulty under-estimated | **0.185** | 0.333 |
| Search accuracy | 0.885 | **0.904** |
| Required-search recall | 0.944 | **1.000** |
| Output accuracy | 0.985 | **1.000** |
| Latency p50 / p95 | **911 / 1,147 ms** | 1,211 / 2,323 ms |
| Within 1.2 s / 1.5 s / 2.5 s | 96.5% / 97.5% / 100% | 49% / 73% / 96% |
| Tokens in / out (mean) | 950 / 29 | 447 / 59 |
| Cost per call (mean) | $0.000109 | **$0.000074** |
| Timeouts at 10 s | 0 | 0 |
| Malformed replies | 0 | 2 |

**Choice: Haiku 5.5**, first in the registry, with a 1.5 s deadline. It is more accurate, much faster and under-estimates difficulty half as often. Its one disadvantage is about 47% more cost per call: about 3 thousandths of a cent.

**Luna stays second**, for workspaces that don't allow Anthropic. Its deadline is 2.5 s, because at 1.2 s half of its replies would be discarded.

### 3.2 Hybrid routing with each classifier (validation, simulated with measured labels)

The thresholds were tuned with Haiku's labels, and validation is the tuning split, so these numbers are optimistic.

| | Acceptable | Under | Over |
|---|---|---|---|
| Haiku labels (195 of 200 within 1.5 s) | 0.965 | 0.025 | 0.010 |
| Hybrid oracle (upper bound) | 0.970 | 0.020 | 0.010 |

### 3.3 Holdout: escalated requests only (measured)

- 18 of 200 holdout requests escalate under the frozen classifier. Haiku classified all 18.
  - Task accuracy 0.611; difficulty exact 0.556, within 1: 1.0.
  - Latency p50 885 ms, p95 1,404 ms; 17 of 18 replies arrived within 1.5 s.
  - Cost $0.0019742.
- These are the hard cases by construction, which is why accuracy is lower than on all of validation. Even so, hybrid routing on the holdout is within 1 point of the oracle upper bound (§1).

### 3.4 Actual spend (whole phase)

| Run | Calls | Billed |
|---|---|---|
| First run: Haiku | 200 | $0 (every call rejected with 401; the old key in `.env` was invalid) |
| First run: Luna (validation) | 200 | $0.0148215 |
| Haiku rerun (validation) | 200 | $0.0218829 |
| Haiku (holdout, escalated only) | 18 | $0.0019742 |
| **Total** | | **$0.0386786** of $0.10 |

The script's own counter for the first run reads $0.0770889. It books unanswered calls at their worst case, so that figure is conservative. Only the two keys were read from `.env`, and neither was printed or saved.

## 4. Routing results (simulated)

### 4.1 Before and after: full credit, all providers

**Before** is the Phase 1 classifier and thresholds, run under the same current profiles and policy, so only the classifier differs. Phase 1 had no LLM labels, so its "hybrid" is the conservative fallback.

| Split | System | Hybrid (measured) | Degraded | CPU only | Hybrid oracle (bound) | Escalation |
|---|---|---|---|---|---|---|
| Validation (tuning split) | Before | — | 0.865 / 0.050 / 0.085 | 0.870 / 0.060 / 0.070 | 0.975 / 0.015 / 0.010 | 27.5% |
| | After | **0.965 / 0.025 / 0.010** | 0.935 / 0.040 / 0.025 | 0.945 / 0.045 / 0.010 | 0.970 / 0.020 / 0.010 | 11% |
| Evaluation (regression; no LLM labels) | Before | — | 0.890 / 0.020 / 0.090 | 0.920 / 0.020 / 0.060 | 0.980 / 0.010 / 0.010 | 27% |
| | After | — | 0.910 / 0.050 / 0.040 | 0.940 / 0.050 / 0.010 | 0.940 / 0.050 / 0.010 | 11% |
| **Holdout (frozen, once)** | Before | — | 0.885 / 0.065 / 0.050 | 0.890 / 0.065 / 0.045 | 0.975 / 0.020 / 0.005 | 28% |
| | After | **0.970 / 0.015 / 0.015** | 0.940 / 0.040 / 0.020 | 0.955 / 0.035 / 0.010 | 0.980 / 0.010 / 0.010 | 9% |

Each cell is acceptable / under / over. There were zero hard-constraint violations in every run.

- **The Phase 1 report's own figures** (old profiles, old evaluation set): hybrid conservative 0.86, CPU-risk 0.90, hybrid oracle 0.96.
- **Evaluation-set under-provisioning rose from 2% to 5%** (5 examples): four research and data requests the CPU labels as one level too easy. They are mostly not escalated now, so their outcome is the same with or without an LLM (hybrid oracle 0.94 = CPU only). This is the cost of escalating 11% instead of 27%.

### 4.2 Per language (holdout, full credit)

| Language | Hybrid (measured) | Degraded | CPU only | Before (hybrid conservative) |
|---|---|---|---|---|
| Catalan (60) | 0.983 | 0.950 | 0.950 | 0.883 |
| English (66) | 0.955 | **0.894** | 0.924 | 0.924 |
| Spanish (61) | 0.967 | 0.967 | 0.984 | 0.836 |
| Mixed (13) | 1.000 | 1.000 | 1.000 | 0.923 |

Hybrid is ≥ 90% in every language. Degraded English is below 90%.

### 4.3 Per category (holdout, full credit, hybrid measured; before in brackets)

| Category | Acceptable | Under | Over |
|---|---|---|---|
| Analysis (document and data) | 0.960 (0.920) | 0.000 | 0.040 |
| Coding | 1.000 (0.929) | 0.000 | 0.000 |
| General | 0.958 (0.917) | 0.000 | 0.042 |
| Research | 0.917 (0.792) | 0.083 | 0.000 |
| Writing | 0.986 (0.865) | 0.014 | 0.000 |

**Data analysis.** On validation, data analysis was confused with writing 6 times and with maths 6 times by the Phase 1 classifier; the new one confuses it with writing once, maths twice and coding once. On the holdout the analysis category reaches 0.96.

### 4.4 Other scenarios (holdout, hybrid measured / degraded / CPU only)

| Scenario | Acceptable | Under | Declined |
|---|---|---|---|
| Alibaba not consented | 0.970 / 0.945 / 0.960 | 0.015 / 0.035 / 0.030 | 0 |
| Anthropic disallowed (Luna not used: no labels measured for this path) | 0.965 / 0.945 / 0.960 | 0.020 / 0.035 / 0.030 | 0 |
| Low credit ($0.02) | 0.640 / 0.620 / 0.640 | 0.005 / 0.015 / 0.015 | 0.355 / 0.365 / 0.345 |

In the low-credit scenario, even the hybrid oracle declines 33%. The hold floor causes most of these declines (§6.2).

### 4.5 Dominance pruning

On validation, hybrid outcomes are identical with pruning off, within one processor (the new default) and across processors. Pruning removes only models the ranker would never pick, so it is a candidate-list and speed measure, not a quality lever. "Same processor" is kept because it can't remove a fallback on another processor.

### 4.6 CPU performance (measured, this machine, Python 3.13)

| | Phase 1 | Phase 1.5 |
|---|---|---|
| Weights file | 4.46 MB | 6.68 MB |
| Load time / peak memory | 72 ms / 47 MB | 112 ms / 68 MB |
| Decision p50 / p95 / max | 2.27 / 2.94 / 4.2 ms | 2.42 / 3.32 / 4.9 ms |

## 5. Profile review

**Rules (`auto-profiles-2`).** Each level comes from the most direct evidence available; a task without evidence gets level 0, so the model is never selected for it.

| Task | Evidence | Confidence |
|---|---|---|
| Language tasks (conversation, writing, transform, support, creative) | LMArena text, banded by the gap to the best enabled model: ≤ 45 → 4, ≤ 105 → 3, ≤ 165 → 2. Level 4 also needs reasoning ≥ 3. | medium |
| Maths and reasoning | FrontierMath (0.50 / 0.75 / 0.88) | high |
| | GPQA Diamond, capped at 3 (it saturates) | medium |
| Coding | SWE-bench Verified (0.70 / 0.78 / 0.84) | high |
| | Reasoning proxy, capped at 3 (below) | low |
| Research | SimpleQA Verified (0.40 / 0.55 / 0.70); no proxy | medium |
| Document analysis | The lower of the language and reasoning levels | low |
| Data analysis | The reasoning level, capped at 3 unless coding is 4 | low |

**Coding proxy**
- Only six models have a SWE-bench score, and none reaches the expert band: the best is Opus 4.7 at 0.835.
- With a pure cap at 3, no model could take a level-4 coding or data request. That made the oracle decline 4% of validation, which I saw before tuning.
- So a "frontier generalist" (FrontierMath ≥ 0.88 and language level ≥ 3) may reach coding and data level 4 by proxy, at low confidence. Eleven models qualify.
- This is a judgement, not a measurement. Phase 3 must evaluate coding directly.

**Specific audit points**
- **GPT writing levels.** GPT-6.x models sit 100–160 Elo below the best model on Arena text, so they get writing 2 or 3. Arena is a chat-preference vote, mostly in English, and it may undervalue them for business writing. It is the only writing evidence available, so it stays medium confidence and is flagged for Phase 3.
- **Gemini writing.**
  - Gemini 3.8 Flash (1499) is 47 Elo from the top. It drops from 4 to 3 because the band edge is 45 and its reasoning level is only 2.
  - The Gemini 4 models stay at 4.
- **Models with little or no evidence**
  - No benchmarks at all, so no levels and never in the Auto pool: DeepSeek V4.1 Flash, Grok 4.7 (also disabled) and Qwen 3.8 Flash.
  - Partial evidence, selectable only where they have it:
    - Kimi K3.1 Pro: Arena only, so language tasks.
    - Gemini 3.1 Flash-Lite: no Arena score, so no language tasks.
    - GLM-5.4: no Arena score.
    - Qwen 3.7 Plus and Haiku 4.5: no SimpleQA score, so no research.
- **Dominance pruning:** see §4.5.

**Comparison table.** The registry's capabilities and every level. Confidence marks: none = high, · = medium, ? = low, – = none.

| Model | Enabled | Capabilities | Arena | FM | GPQA | SWE | SimpleQA | conv | write | xform | supp | creat | code | math | rsrch | doc | data |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| GPT-6.3 Astra | yes | img pdf office txt search files imggen | 1546 | 0.94 | 0.97 | — | 0.76 | 4· | 4· | 4· | 4· | 4· | 4? | 4 | 4· | 4? | 4? |
| GPT-6.2 Sol | yes | img pdf office txt search files imggen | 1415 | 0.93 | 0.96 | — | 0.71 | 2· | 2· | 2· | 2· | 2· | 3? | 4 | 4· | 2? | 3? |
| GPT-6.2 Astra | yes | img pdf office txt search files imggen | 1406 | 0.93 | 0.97 | — | 0.79 | 2· | 2· | 2· | 2· | 2· | 3? | 4 | 4· | 2? | 3? |
| GPT-6.1 Terra | yes | img pdf office txt search files imggen | 1424 | 0.91 | 0.94 | — | 0.57 | 2· | 2· | 2· | 2· | 2· | 3? | 4 | 3· | 2? | 3? |
| GPT-6.1 Sol | yes | img pdf office txt search files imggen | 1446 | 0.94 | 0.95 | — | 0.74 | 3· | 3· | 3· | 3· | 3· | 4? | 4 | 4· | 3? | 4? |
| GPT-6 Luna | yes | img pdf office txt search files imggen | 1389 | 0.79 | 0.90 | — | 0.41 | 2· | 2· | 2· | 2· | 2· | 3? | 3 | 2· | 2? | 3? |
| GPT-6 Sol | yes | img pdf office txt search files imggen | 1399 | 0.90 | 0.94 | — | 0.61 | 2· | 2· | 2· | 2· | 2· | 3? | 4 | 3· | 2? | 3? |
| GPT-6 Astra | yes | img pdf office txt search files imggen | 1444 | 0.94 | 0.96 | — | 0.76 | 3· | 3· | 3· | 3· | 3· | 4? | 4 | 4· | 3? | 4? |
| GPT-5.6 Sol | yes | img pdf office txt search files imggen | 1458 | 0.89 | 0.94 | — | 0.70 | 3· | 3· | 3· | 3· | 3· | 4? | 4 | 3· | 3? | 4? |
| GPT-5.6 Terra | yes | img pdf office txt search files imggen | 1449 | 0.86 | 0.93 | — | 0.43 | 3· | 3· | 3· | 3· | 3· | 3? | 3 | 2· | 3? | 3? |
| GPT-5.6 Luna | yes | img pdf office txt search files imggen | 1431 | 0.82 | 0.92 | — | 0.41 | 2· | 2· | 2· | 2· | 2· | 3? | 3 | 2· | 2? | 3? |
| GPT-5.5 | yes | img pdf office txt search files imggen | 1466 | 0.85 | — | — | 0.63 | 3· | 3· | 3· | 3· | 3· | 3? | 3 | 3· | 3? | 3? |
| GPT-5.4 | yes | img pdf office txt search files imggen | 1452 | 0.79 | 0.93 | 0.77 | 0.45 | 3· | 3· | 3· | 3· | 3· | 2 | 3 | 2· | 3? | 3? |
| GPT-5.4 mini | yes | img pdf office txt search files imggen | 1412 | 0.51 | 0.87 | — | 0.29 | 2· | 2· | 2· | 2· | 2· | 2? | 2 | 1· | 2? | 2? |
| GPT-5.2 | yes | img pdf office txt search files imggen | 1412 | 0.67 | 0.91 | 0.74 | 0.37 | 2· | 2· | 2· | 2· | 2· | 2 | 2 | 1· | 2? | 2? |
| Claude Fable 5.2 | yes | img pdf txt search files | 1481 | 0.95 | 0.94 | — | 0.94 | 3· | 3· | 3· | 3· | 3· | 4? | 4 | 4· | 3? | 4? |
| Claude Fable 5.1 | yes | img pdf txt search files | 1510 | 0.90 | — | — | 0.71 | 4· | 4· | 4· | 4· | 4· | 4? | 4 | 4· | 4? | 4? |
| Claude Fable 5 | yes | img pdf txt search files | 1492 | 0.87 | 0.86 | — | 0.71 | 3· | 3· | 3· | 3· | 3· | 3? | 3 | 4· | 3? | 3? |
| Claude Opus 5.5 | yes | img pdf txt search files | 1511 | 0.91 | 0.91 | — | 0.72 | 4· | 4· | 4· | 4· | 4· | 4? | 4 | 4· | 4? | 4? |
| Claude Opus 5 | yes | img pdf txt search files | 1502 | 0.86 | 0.94 | — | 0.60 | 4· | 4· | 4· | 4· | 4· | 3? | 3 | 3· | 3? | 3? |
| Claude Opus 4.8 | yes | img pdf txt search files | 1453 | 0.80 | 0.91 | — | 0.53 | 3· | 3· | 3· | 3· | 3· | 3? | 3 | 2· | 3? | 3? |
| Claude Opus 4.7 | yes | img pdf txt search files | 1483 | 0.70 | 0.86 | 0.83 | 0.52 | 3· | 3· | 3· | 3· | 3· | 3 | 2 | 2· | 2? | 2? |
| Claude Opus 4.6 | yes | img pdf txt search files | 1497 | 0.66 | 0.88 | 0.76 | 0.47 | 3· | 3· | 3· | 3· | 3· | 2 | 2 | 2· | 2? | 2? |
| Claude Sonnet 5.5 | yes | img pdf txt search files | 1469 | 0.89 | 0.96 | — | 0.47 | 3· | 3· | 3· | 3· | 3· | 4? | 4 | 2· | 3? | 4? |
| Claude Sonnet 5 | yes | img pdf txt search files | 1442 | 0.66 | 0.80 | — | 0.34 | 3· | 3· | 3· | 3· | 3· | 2? | 2 | 1· | 2? | 2? |
| Claude Sonnet 4.6 | yes | img pdf txt search files | 1458 | — | 0.79 | 0.75 | 0.33 | 3· | 3· | 3· | 3· | 3· | 2 | 1· | 1· | 1? | 1? |
| Claude Haiku 5.5 | yes | img pdf txt search files | 1399 | 0.75 | 0.90 | — | 0.24 | 2· | 2· | 2· | 2· | 2· | 3? | 3 | 1· | 2? | 3? |
| Claude Haiku 4.5 | yes | img pdf txt search files | 1396 | — | 0.60 | — | — | 2· | 2· | 2· | 2· | 2· | 1? | 1· | 0– | 1? | 1? |
| Gemini 4 Carbon | yes | img pdf txt search imggen | 1538 | 0.91 | 0.97 | — | 0.78 | 4· | 4· | 4· | 4· | 4· | 4? | 4 | 4· | 4? | 4? |
| Gemini 4 Neon | yes | img pdf txt search imggen | 1521 | 0.91 | 0.96 | — | 0.75 | 4· | 4· | 4· | 4· | 4· | 4? | 4 | 4· | 4? | 4? |
| Gemini 4 Hydrogen | yes | img pdf txt search imggen | 1507 | 0.88 | 0.97 | — | 0.71 | 4· | 4· | 4· | 4· | 4· | 4? | 4 | 4· | 4? | 4? |
| Gemini 3.8 Flash | yes | img pdf txt search imggen | 1499 | 0.68 | 0.95 | — | 0.70 | 3· | 3· | 3· | 3· | 3· | 2? | 2 | 3· | 2? | 2? |
| Gemini 3.6 Flash | yes | img pdf txt search imggen | 1479 | 0.59 | 0.94 | — | 0.66 | 3· | 3· | 3· | 3· | 3· | 2? | 2 | 3· | 2? | 2? |
| Gemini 3.5 Flash-Lite | yes | img pdf txt search imggen | 1435 | 0.26 | 0.83 | — | — | 2· | 2· | 2· | 2· | 2· | 1? | 1 | 0– | 1? | 1? |
| Gemini 3.1 Flash-Lite | yes | img pdf txt search imggen | — | 0.28 | 0.82 | — | — | 0– | 0– | 0– | 0– | 0– | 1? | 1 | 0– | 0– | 1? |
| DeepSeek V4.1 Flash | yes | img txt search | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — |
| DeepSeek V4 Pro | yes | txt | 1452 | 0.45 | 0.90 | 0.78 | 0.47 | 3· | 3· | 3· | 3· | 3· | 2 | 1 | 2· | 1? | 1? |
| Grok 4.7 | no | img | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — |
| Qwen 3.8 Flash | yes | img txt search | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — |
| Qwen 3.8 Max | yes | img txt search | 1486 | 0.75 | 0.93 | — | 0.46 | 3· | 3· | 3· | 3· | 3· | 2? | 2 | 2· | 2? | 2? |
| Qwen 3.7 Plus | yes | img txt search | 1454 | — | 0.88 | — | — | 3· | 3· | 3· | 3· | 3· | 2? | 2· | 0– | 2? | 2? |
| Kimi K3.1 Pro | yes | img txt search | 1460 | — | — | — | — | 3· | 3· | 3· | 3· | 3· | 0– | 0– | 0– | 0– | 0– |
| Kimi K3 | yes | img txt search | 1475 | 0.72 | 0.93 | — | 0.51 | 3· | 3· | 3· | 3· | 3· | 2? | 2 | 2· | 2? | 2? |
| GLM-5.4 | yes | img txt | — | 0.67 | 0.91 | — | 0.37 | 0– | 0– | 0– | 0– | 0– | 2? | 2 | 1· | 0– | 2? |

Every model listed also has text and reasoning. Benchmark sources and dates are in `datasets/benchmarks/snapshot.json`. No Resolty evaluation exists yet, so no profile is `evaluated`.

## 6. Reliability review

### 6.1 Routing path

| Area | Status |
|---|---|
| Routing SQL | `sql/auto_routing.sql` re-verified in PGlite: begin and replay, rate limit, reserve and finish, first decision wins, rebind only to a candidate before admission, `service_role` only, idempotent re-apply. Not applied. |
| Idempotency | Fixed: balance and live stats no longer change the fingerprint (tested). The prompt, attachments, eligibility and limits still do, so a genuinely different request on the same key still returns 409. |
| Concurrency | Fixed: a duplicate's wait now outlasts the slowest allowed classifier call. Two instances still make one decision and one LLM call (test). |
| Spending limits | Unchanged and tested: daily USD cap and per-minute rate are reserved atomically before each call. At the measured $0.00011 per call and 9–11% escalation, the default $1/day covers about 9,000 escalations, roughly 80,000 Auto requests a day. |
| Rebind and fallback | Unchanged. A candidate list exists before any hold. If the first processor fails before admission, the App can rebind to candidate 2 or 3. |
| Degraded mode | Without the routing SQL, routing is CPU only, decisions are not durable, and fallbacks stay on one processor. Measured above as "degraded" / "CPU only". |

### 6.2 Does the 4,096-token minimum hold over-reject?

Yes, at low balances. These are the declines with true labels on validation, so the classifier plays no part. The minimum output reserved per request is 4,096 (current) / 2,048 / 1,024 tokens.

| Balance | 4,096 | 2,048 | 1,024 |
|---|---|---|---|
| $0.005 | 33.0% | 32.5% | 32.5% |
| $0.01 | 29.0% | 29.0% | 27.5% |
| $0.02 | 23.0% | 21.5% | **9.5%** |
| $0.05 | 6.5% | 6.0% | **3.0%** |

- **Expected output.** The policy's expected output for difficulty 1 is 250 tokens, and for difficulty 2 it is 900.
- **What 4,096 costs.** A difficulty-1 request on Sonnet 5.5 holds $0.047 at 4,096 tokens, against $0.017 at 1,024.
- **Recommendation for Phase 2.** Let the App use a 1,024-token floor for difficulty ≤ 2, so the Router's hold model and the App's re-quote floor match.
- **Why not now.** The Router's policy keeps 4,096, because the App's affordable re-quote floor is also 4,096. Lowering only one side would let Auto choose a model the App then refuses.

**Gemini at low balances**
- Gemini models reserve a 65,536-token thinking bound in every hold. That puts their minimum hold at about $0.25–0.52, so no Gemini model is routable below a balance of about $0.50.
- This comes from the existing manual-chat pricing (`thinking_bound`), not from Auto. It is worth a separate look, since it also affects manual chat.

## 7. Remaining misclassifications (holdout, hybrid measured: 6 of 200)

| Id | Outcome | True labels | Routed as | Cause |
|---|---|---|---|---|
| holdout:98 | under | research, difficulty 2, search optional | writing 3 (CPU, not escalated) → Qwen 3.7 Plus | Wrong task, and Qwen has no research evidence (level 0). A confident wrong task the error detector didn't catch. |
| holdout:102 | under | research, difficulty 4, search required (EU AI regulation, Spanish) | research 3 (Haiku) | Haiku under-estimated difficulty by one level. |
| holdout:142 | under | writing 3, a 10-slide PowerPoint | writing 3 → Qwen 3.7 Plus | File output not detected, so the model lacks office output. |
| holdout:110 | over | document analysis 2 (lease summary with a PDF) | document analysis 3 → Gemini 4 Hydrogen | Attachments push the difficulty up by one. |
| holdout:114 | over | document analysis 2 (a tax letter, Spanish) | document analysis 3 (Haiku) → Gemini 4 Hydrogen | Same, from the LLM. |
| holdout:180 | over | conversation 1, "gràcies!! ara funciona" | conversation 3 | A short follow-up inherits the previous turn's difficulty-3 level. α = 0.2 still pulls a thank-you up. |

**Remaining weak points**
- **Degraded mode below CPU-only.** The conservative fallback still scores below the plain CPU labels: holdout 0.940 vs 0.955, evaluation 0.910 vs 0.940, validation 0.935 vs 0.945. It doesn't reduce under-provisioning either: 0.040 vs 0.035 on the holdout.
  - Recommendation: in degraded mode, use the CPU labels as they are, and keep the conservative fallback only for a classifier failure on an escalated request.
  - This changes the frozen policy, so it waits for a founder decision and a fresh test set.
- **Research.** Under-provisioning is 8% in this category on both the holdout and validation. Several cheap models have no research evidence.
- **Error detector.** Trained and calibrated, but no threshold helped on validation, so it is off.
- **File-output detection.** It misses slide decks phrased as "make a … deck".

## 8. Limits of these results

- All examples are synthetic. Claude wrote and labelled the datasets and also wrote the classifier, so real traffic will score lower. The holdout protects against tuning leakage, not against this shared authorship.
- Validation numbers are optimistic, because it is the tuning split. The holdout is the honest one, but at 200 examples one example is 0.5 points, so 0.970 has roughly a ±2.5-point 95% interval.
- Profiles are public-benchmark priors. Coding and data levels 4 rest on a proxy.
- The Anthropic-disallowed path (Luna as classifier) was not simulated with measured labels; its numbers fall back to conservative labels.

## 9. Recommended configurations

**Production (before Phase 3)**
- `AUTO_ALLOW_PROVISIONAL_PROFILES=false` (the production default).
  - No profile is `evaluated`, so production Auto returns `no_eligible_model` and no customer gets benchmark-prior routing.
  - This is intended until Phase 3.
- Apply `sql/auto_routing.sql` before Phase 2 goes live, so decisions are durable and the LLM classifier can run. I'll provide it to run in Supabase; I won't apply it myself.
- Classifier settings: `AUTO_CLASSIFIER_DAILY_USD=1.00`, `AUTO_CLASSIFIER_RPM=120`, `AUTO_CLASSIFIER_TIMEOUT_SECONDS=2.5` (the cap). The per-model deadlines in the registry are Haiku 1.5 s and Luna 2.5 s.

**Founder testing**
- Allow provisional profiles in the Router, and have the App send `profile_mode: "provisional"` only for founder workspaces.
- Founders see `profile_status: "benchmark_prior"` on every candidate.
- Spending is still bounded by the daily cap.

## 10. Phase 2 readiness and integration contract

**Ready:** the Router endpoint, the classifier, ranking, idempotency, spend limits and fallbacks are built, tested (254 tests pass) and measured.

**Before Phase 2 starts, the founders need to decide:**
1. Degraded-mode labels (§7).
2. The 1,024-token floor for difficulty ≤ 2 (§6.2).
3. Who gets provisional profiles.

**Contract for the App (Phase 2)**

1. **Call.**
   - `POST /v1/route`, with Bearer auth and `Idempotency-Key: <the chat request UUID>`. Use the same UUID later for the quote, hold and admission.
   - Body fields:
     - `prompt`: the user's latest message, ≤ 16k characters; no file contents.
     - `attachments`: kinds only.
     - `explicit`: `{image, file, search}`.
     - `history`: `previous`, `previous_model`, `previous_user`, `tokens`, `messages`, `idle_seconds`.
     - `eligible`: the model ids the workspace may use.
     - `excluded_models` and `excluded_creators`.
     - `budget_usd`: the available balance.
     - `cost_ceiling_usd`: the workspace's Auto limit, or null.
     - `classifier_processors`: the subset of `anthropic` / `openai` the workspace allows.
     - `profile_mode`.
     - `model_stats`: optional.
2. **Routed.**
   - Take `candidates[0].model` and run the existing quote, hold and chat flow unchanged.
   - If that processor fails before admission, call `bind_processor` with `candidates[1]` and then `[2]`. The Router accepts only listed candidates.
3. **Not routed** (`no_eligible_model`, `no_qualifying_model`, `cost_ceiling`, `insufficient_budget`).
   - Show `reason.text`.
   - Offer `alternatives` only with explicit user confirmation, because they are marked `requires_confirmation`.
   - Never pick one silently.
4. **Retries.** Retrying with the same key returns the stored decision, even if the balance changed. A different request on the same key returns 409 `route_conflict`, so use a new UUID. A 409 `route_in_progress` means retry after about 1 s.
5. **Show.**
   - The chosen model, `reason.text` and `category`.
   - `classifier.used` (`cpu`, `llm` or `fallback`), so the founders can watch LLM usage.
   - Store the `decision_id` with the message for Phase 3 evaluation.
6. **Versions.** Pin on `engine` (`auto-v1.0`), `policy_version` (`auto-policy-2`) and `classifier_version` (`auto-cpu-2`) in logs. `/v1/contract` reports `auto_route: true`.

Phase 2 was not started.
