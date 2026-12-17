# Auto Mode v1: Phase 1 report (Router)

Status: implemented in the Router, tested offline and committed locally. Nothing was pushed or deployed, no migration was applied and no paid provider call was made. The App (Phase 2) has not changed.

All figures below come from `tools/auto_eval.py` on the held-out evaluation set (100 examples). The raw output is in `docs/auto-mode-v1-phase1-results.json`. Rerun it with:

```
.venv/Scripts/python.exe -m tools.auto_dataset_check
.venv/Scripts/python.exe -m tools.auto_train          # train on train, calibrate and tune on validation
.venv/Scripts/python.exe -m tools.auto_eval --json docs/auto-mode-v1-phase1-results.json
.venv/Scripts/python.exe -m pytest -q
```

## 1. Summary

- **Implemented:**
  - an authenticated `POST /v1/route` that returns up to three ranked candidates, requirements, a reason and a decision id;
  - a CPU classifier with selective escalation to a cheap LLM classifier;
  - deterministic ranking from the registry;
  - idempotent decisions shared across instances;
  - spending guards;
  - processor rebinding for pre-hold fallbacks.
- **Ranking is not the bottleneck.** Given the true labels, the ranker picks an acceptable model for 100% of evaluation requests (99% when Anthropic is disallowed).
- **The classifier is the bottleneck.** The production path without an LLM gives 86% acceptable selection, 5% under-provisioning and 9% unnecessary escalation, below the brief's targets (≥95%, ≤2%, ≤10%).
  - With a perfect LLM on the 27% of requests it escalates, the result is 96% / 3% / 1%. That is an upper bound; the real LLM classifier can't be measured offline.
- **Zero capability, permission or consent violations** in every scenario: full credit, low credit, Alibaba not consented and Anthropic disallowed.
- **Warm deterministic latency:** p95 is 3.95 ms against a 50 ms target. Cold start adds about 0.3 s, once per instance and only on the first `/v1/route` call.
- **Paid classification would run on 27% of requests** (target under 40%, moving towards 20%), at about $0.0001 each.
- **Production mode has no candidates yet.** No model profile is evaluated, so production `profile_mode: "evaluated"` returns `no_eligible_model` by design. Every profile is a `benchmark_prior`; founders and development can use `profile_mode: "provisional"` (on by default outside production, off in production unless `AUTO_ALLOW_PROVISIONAL_PROFILES=true`).

## 2. Architecture as built

```
POST /v1/route  (Bearer auth, Idempotency-Key = App request UUID)
 ├─ validate profile (no file contents; prompt ≤ 16k chars)        auto/route.py
 ├─ ledger.route_begin(key, sha256(engine + profile))
 │    owner → decide │ decided → replay │ pending → wait ≤1.5 s, then 409 route_in_progress │ conflict → 409
 ├─ language + explicit model request from the user's own opening (first 160 chars)   auto/features.py
 ├─ CPU classifier: 4 calibrated heads + multi-signal escalation                      auto/classifier.py
 │    escalated and durable and workspace allows anthropic/openai:
 │      ledger.route_reserve (daily USD cap + per-minute rate, one advisory lock)
 │      LLM classifier (Haiku 5.5, else GPT-6 Luna), 1.2 s deadline, structured output
 │      failure/timeout/cap → conservative CPU labels (harder, never easier)
 ├─ rank                                                                              auto/rank.py
 │    gate: eligible ∩ registry ∩ usable ∩ catalog status ∩ user exclusions
 │    hard capabilities: attachments, explicit image/file, context fit
 │    revalidate inferred search/file/image; project search "off" wins
 │    explicit request honoured when permitted and capable
 │    Auto pool by profile mode → inferred capabilities → dominance pruning
 │    quality floor → cost ceiling → minimum hold vs budget
 │    score = E[cost] × (1 + 0.5·failure) × latency penalty; continuity within 15%
 │    up to 3 candidates, preferring distinct processors
 └─ ledger.route_finish (first decision wins) → response
```

**Files**
- `auto/`
  - `taxonomy.py`, `features.py`, `linear.py`, `classifier.py`, `cost.py`, `profiles.py`, `rank.py`, `route.py`, `dataset.py`.
  - Data: `policy.json` (version `auto-policy-1`) and `weights.json` (`auto-cpu-1`).
- `tools/`: `auto_train.py`, `auto_eval.py`, `auto_profiles.py`, `auto_dataset_check.py`.
- `datasets/auto/`: train, validation, evaluation and README.
- `datasets/benchmarks/snapshot.json`: the public benchmark snapshot, CC BY 4.0.
- `sql/auto_routing.sql`: **not applied**.
- `tests/test_auto.py`.

**Changes to existing code**
- `config.Model.auto` holds the profile and classifier role, validated when the registry loads.
- New settings:
  - `AUTO_CLASSIFIER_DAILY_USD` (default 1.00);
  - `AUTO_CLASSIFIER_RPM` (120);
  - `AUTO_CLASSIFIER_TIMEOUT_SECONDS` (1.2);
  - `AUTO_ALLOW_PROVISIONAL_PROFILES`.
- `/v1/contract` adds `auto_route: true`.
- `bind_processor` now allows a request key to move to another processor only when all of these hold:
  - a stored route decision lists that processor among its candidates;
  - nothing has been admitted under that key;
  - the key isn't sealed.
- Both ledgers gained `route_begin`, `route_reserve`, `route_finish`, `route_get` and `route_rebind`.
- Manual chat, quotes, holds, admission, billing and settlement are otherwise unchanged. Manual traffic doesn't import the classifier at all.

**Response (abridged)**

```json
{"status": "routed", "decision_id": "…", "engine": "auto-v1.0", "policy_version": "auto-policy-1",
 "classifier_version": "auto-cpu-1", "durable": true, "category": "coding",
 "classifier": {"used": "cpu|llm|fallback", "escalation": ["task"], "model": null, "cost_usd": null},
 "requirements": {"task": "coding", "difficulty": 3, "search": "none", "output": "text", "language": "en",
                  "category": "coding", "reasoning": "high", "confidence": {…}, "escalation": [], "tasks": []},
 "candidates": [{"model": "…", "provider": "…", "reason_code": "lowest_cost", "level": 3,
                 "profile_status": "benchmark_prior", "expected_cost_usd": "…", "minimum_hold_usd": "…", "cache_hit": 0.0}],
 "reason": {"code": "lowest_cost", "text": "Coding · demanding: the lowest-cost model that meets this level."},
 "notes": [], "excluded": {"dominated": 19}}
```

**Other statuses**

| Status | Meaning | `candidates` | `alternatives` |
|---|---|---|---|
| `no_eligible_model` | No model in the Auto pool is available or capable | empty | none |
| `no_qualifying_model` | Models exist, but none meets the request's level | empty | marked `requires_confirmation` |
| `cost_ceiling` | Every qualifying model costs more than the workspace's Auto limit | empty | marked `requires_confirmation` |
| `insufficient_budget` | The remaining budget doesn't cover a qualifying model's minimum hold | empty | marked `requires_confirmation` |

Nothing is ever silently downgraded.

**Storage:** only non-content metadata — labels, ids, costs and the fingerprint hash. Prompts, excerpts and text features are never stored.

## 3. Deviations from the Phase 0 design

| Phase 0 | Phase 1 | Why |
|---|---|---|
| Step the floor down one level (`best_available`) when nothing qualifies | Never step down; return `no_qualifying_model` with alternatives requiring confirmation | Phase 1 decision: no silent downgrade |
| Budget check with the default-output hold ceiling | Minimum hold: 4,096 output tokens + thinking bound, ×1.3 input margin, plus search, container or image | Matches the App's affordable-output re-quote; a model isn't rejected for its default maximum hold |
| `continuity_bonus` subtracted from the score | Cache saving counted once, inside the previous model's expected input price; the previous model is kept if within 15% of the best score | Avoids double-counting; continuity can't lock in an expensive model |
| scikit-learn dev script; ordinal difficulty head; reasoning head | Pure-Python AdaGrad trainer; four softmax heads (task, difficulty, search, output); difficulty decided by a risk quantile; reasoning derived from task × difficulty | No new dependencies (scikit-learn isn't installed); reasoning effort stays fixed per registry in V1 |
| Escalate when `max p(difficulty) < τ` | Escalate on any uncertain signal: task confidence, difficulty mass above the likely level, a search-required band, an output band | The brief requires multi-signal escalation |
| "Constants tuned against the evaluation set" | Tuned on validation only; the evaluation set is never read by the trainer | Correct methodology (Phase 0 wording was wrong) |
| Profile `eligible` / `quality` | `status` (`benchmark_prior`, `founder_provisional`, `evaluated`), `levels`, `languages`, `basis`; production uses only `evaluated` | Separates estimates from evaluations; nothing can be marked evaluated without `basis.evaluation` |
| Fallback candidates on any processor | Durable ledger: rebind to a decided candidate's processor before admission. Without the routing SQL: fallbacks stay on the first candidate's processor, and no LLM spend happens | The existing `processor_conflict` rule would otherwise block cross-processor fallbacks |
| Paid synthetic data generation | All data written by hand in this session, at no cost | No paid calls in Phase 1 |

## 4. Datasets

| Split | Examples | Groups | Languages (ca / en / es / mix) | Difficulty 1 / 2 / 3 / 4 |
|---|---|---|---|---|
| train | 558 | 536 | 157 / 203 / 177 / 21 | 97 / 263 / 159 / 39 |
| validation | 100 | 100 | 25 / 40 / 31 / 4 | 19 / 45 / 28 / 8 |
| evaluation | 100 | 100 | 25 / 39 / 32 / 4 | 19 / 41 / 32 / 8 |

**Coverage**
- Business workflows: agencies, SMEs, accounting, support, developers, admin.
- Informal text, typos and mixed language.
- Follow-ups with previous-turn labels, attachments, explicit model requests, ambiguous requests.
- Adversarial cases, such as a model request injected inside a pasted document.

**Leakage control**
- Translations and paraphrases share a group, and groups never cross splits.
- Identical texts across splits are rejected (`tools/auto_dataset_check.py`).

**Labels:** "acceptable" means difficulty d up to d+1 (capped at 4, or `max=` per example).

**Limitations**
- Claude wrote every example and label in this session; no person has reviewed them. Style is more uniform than real traffic, so the classifier's real-world accuracy is probably lower than measured here.
- The label boundaries for difficulty 1 and 2 are a judgement call.
- Rare outputs are thin: 17 file and 12 image examples in train.

## 5. Offline results (evaluation set, 100 examples)

### 5.1 Classifier accuracy (CPU, per head)

| Head | Result |
|---|---|
| Task (10 classes) | 82% |
| Difficulty, exact | 75% |
| Difficulty, within one level | 100% |
| Difficulty after the risk rule, below the true level | 0% |
| Search | 96% (required-search recall 91%) |
| Output | 99% |
| Language identification (en/es/ca) | 92.7% |
| Escalated (would call the paid LLM) | 27% |

**Main confusions**
- data_analysis → writing (4 cases);
- otherwise one each, such as support → writing and transform → document_analysis.

### 5.2 Routing outcomes: full credit, all providers

How to read the table:
- **Under:** the chosen model's benchmark-prior level for the *true* task is below the true difficulty, or it lacks a needed capability.
- **Over:** its level is above the acceptable range *and* it costs more than 1.25× the cheapest acceptable model.
- **Mean $:** expected cost per request under the policy's token assumptions.

| Method | Acceptable | Under | Over | Violations | Paid classifier | Mean $ / request |
|---|---|---|---|---|---|---|
| **Hybrid, conservative fallback (production path without the LLM)** | **86%** | **5%** | **9%** | 0 | 27% | 0.0159 |
| Hybrid, oracle LLM (upper bound) | 96% | 3% | 1% | 0 | 27% | 0.0139 |
| CPU, risk rule, no escalation | 90% | 5% | 5% | 0 | 0% | 0.0152 |
| CPU, argmax | 89% | 11% | 0% | 0 | 0% | 0.0112 |
| Old rule router (ported regexes, same ranker) | 59% | 41% | 0% | 0 | 0% | 0.0059 |
| Cheapest capable | 57% | 43% | 0% | 0 | 0% | 0.0055 |
| Fixed mid (Sonnet 5.5) | 65% | 17% | 18% | 0 | 0% | 0.0411 |
| Strongest | 39% | 4% | 57% | 0 | 0% | 0.0614 |
| Random | 54% | 27% | 19% | 0 | 0% | 0.0475 |
| Ranker with true labels | 100% | 0% | 0% | 0 | — | 0.0113 |

**Findings**
- **The no-LLM fallback is worse than plain CPU.** CPU-only with the risk rule (90%) beats the hybrid's conservative fallback (86%). The fallback trades under-provisioning for over-provisioning: its search rule marks search as required too readily (see §7).
- **Cost:** Auto's expected spend is about a quarter of always using the strongest model, and about 40% of always using Sonnet 5.5.

### 5.3 Other scenarios (hybrid conservative / hybrid oracle)

| Scenario | Acceptable | Under | Over | Declined | Violations |
|---|---|---|---|---|---|
| Low credit ($0.02 budget) | 39% / 56% | 3% / 3% | 1% / 0% | 57% / 41% | 0 |
| Alibaba not consented | 78% / 90% | 4% / 3% | 18% / 7% | 0 | 0 |
| Anthropic disallowed | 84% / 94% | 7% / 5% | 9% / 1% | 0 | 0 |

**Low credit:** "declined" means `insufficient_budget` with alternatives marked `requires_confirmation`, not a downgrade. Even with true labels the ranker declines 29%, because the minimum hold doesn't fit. Fixed baselines decline 100%.

**Alibaba not consented:** removing the cheapest mid-level models (Qwen) raises over-provisioning, because the next-cheapest qualifying models are above the acceptable range.

### 5.4 Per language (full credit)

| Language | n | Hybrid conservative (acc / under / over) | Hybrid oracle (acc / under / over) | Old rules (acc / under) |
|---|---|---|---|---|
| Catalan | 25 | 80% / 0% / 20% | 96% / 0% / 4% | 60% / 40% |
| English | 39 | 87% / 5% / 8% | 97% / 3% / 0% | 64% / 36% |
| Spanish | 32 | 88% / 9% / 3% | 94% / 6% / 0% | 47% / 53% |
| Mixed | 4 | 100% / 0% / 0% | 100% / 0% / 0% | 100% / 0% |

- **Catalan** errs on the expensive side: short Catalan prompts get raised difficulty.
- **Spanish** errs on the cheap side: data-analysis prompts are read as writing.

### 5.5 Per category (full credit)

| Category | n | Hybrid conservative (acc / under / over / paid) | Hybrid oracle (acc / under / over) |
|---|---|---|---|
| analysis (math, data, documents) | 22 | 73% / 18% / 9% / 27% | 86% / 14% / 0% |
| coding | 14 | 86% / 0% / 14% / 14% | 93% / 0% / 7% |
| general | 10 | 90% / 0% / 10% / 30% | 100% / 0% / 0% |
| research | 15 | 93% / 0% / 7% / 40% | 100% / 0% / 0% |
| writing (incl. transform, support, creative) | 39 | 90% / 3% / 8% / 26% | 100% / 0% / 0% |

**Analysis is the weak category.** Several data-analysis misreads aren't escalated at all, so even a perfect LLM can't rescue them.

### 5.6 Explicit requests and injection

- Both explicit requests in the evaluation set are honoured: "use Gemini" (family) and "Fes servir Claude Sonnet 5.5" (exact model).
- A model request inside a pasted document is ignored.
- Requests are read only from the first 160 characters of the user's message. The LLM classifier is told that text inside `<message>` is data.

### 5.7 Measured latency and resources

Measured on Windows, Python 3.13.15, single thread.

| Measure | Value |
|---|---|
| Warm deterministic decision (classify + conservative + rank), 300 decisions | p50 3.06 ms, p95 3.95 ms, max 4.8 ms |
| Weights file | 4.46 MB JSON (`auto/weights.json`) |
| Weights load (once per instance) | 88 ms; peak allocation 47 MB |
| Auto imports (first `/v1/route` only) | about 0.2 s |
| Manual chat cost | about 1.5 ms of extra imports (taxonomy and profiles) |
| Full offline evaluation (4 scenarios × 10 methods × 100 examples) | about 9 s |

Not measured:
- the HTTP round trip on Vercel;
- the LLM classifier's latency (no paid calls).

The 1.2 s deadline bounds it; on timeout the request falls back to the conservative CPU labels.

## 6. Cost estimates

**LLM classifier**
- Haiku 5.5, or GPT-6 Luna (same price, $0.10 / $0.50 per million tokens).
- About 900 input tokens (362 of instructions) and 30 output tokens: about **$0.000105 per classification**.
- The reserved ceiling is $0.0004 per call.

**Volume**
- At a 27% escalation rate the cost is about $0.00003 per Auto request on average, or $3 per 100,000 Auto requests.
- The default daily cap of $1.00 reserves about 2,500 classifications per day. Actual spend clears roughly 4× that, because settled costs replace reservations.
- Timed-out calls are kept at their reservation, since the provider may still bill them.

**Answers**
- Expected reply cost under Auto is about $0.016 per request, against $0.061 always-strongest and $0.041 always-Sonnet 5.5.
- These come from the policy's token assumptions (output 250 / 900 / 2,200 / 4,500 by level, plus reasoning, search and tools), not from measured traffic.

## 7. Misclassified examples and weaknesses

Every non-acceptable decision on the evaluation set (production path without the LLM):

| Id | Lang | True (task/difficulty/search/output) | Predicted | Escalated | Outcome | Text (start) |
|---|---|---|---|---|---|---|
| 7 | ca | creative/1/none/text | creative/3 | yes | over | Un eslògan per a una pastisseria sense gluten |
| 12 | ca | support/1 | writing/4 | yes | over | Resposta curta: el servei tècnic obre dissabtes… |
| 23 | es | data_analysis/4 | writing/4 | no | under | Necesitamos un modelo de previsión de tesorería a 13 semanas… |
| 27 | ca | coding/1 | research/3/required | no | over | Com miro quina versió de Node tinc instal·lada? |
| 37 | en | document_analysis/2 | document_analysis/4/required | yes | over | What are the cancellation conditions in this booking… |
| 40 | en | document_analysis/1 | document_analysis/4/required | yes | over | What does the sign in this picture say? |
| 42 | es | transform/2 | document_analysis/3 | yes | over | Haz un resumen de esta transcripción de la reunión… |
| 45 | es | data_analysis/3 | writing/3 | no | under | Tengo una academia con 120 alumnos a 75 €/mes… |
| 52 | ca | conversation/2 | conversation/4/required | yes | over | Quins consells em donaries per parlar en públic… |
| 58 | en | data_analysis/3 | math_reasoning/3 | no | under | what if rent goes up by 20%? (follow-up) |
| 62 | es | writing/2/file | writing/3/text | yes | under | Hazme un Excel para registrar las horas… |
| 78 | en | coding/1 | coding/3 | yes | over | how to make a comment in python |
| 81 | ca | research/1/required | research/3/required | yes | over | Quin temps fa ara a Tarragona? |
| 97 | en | data_analysis/2 | writing/3 | yes | under | If my costs go up 6% and I keep prices the same… |

**Weaknesses**

1. **The conservative fallback over-provisions.**
   - It raises difficulty to the 5% risk quantile. It also marks search as required whenever p(required) ≥ `search_low`, which the tuning lowered to 0.05.
   - Cases 37, 40 and 52 became "expert + required search" for simple questions.
   - Its search rule should use its own threshold, tuned on validation.
2. **Data analysis is confused with writing and maths.** Four of the five under-provisioned cases are data-analysis requests. Three weren't escalated, because the classifier was confidently wrong.
   - A "plausible tasks" floor (a model must meet the level for every task with p ≥ τ) is implemented, but it is off (`task_alternative` 1.01): on validation it didn't reduce under-provisioning at any τ.
   - More, and more varied, data-analysis training examples are the real fix.
3. **Short prompts get inflated difficulty**, especially in Catalan. The risk quantile (0.1) on an uncertain difficulty distribution lifts one-liners to level 3.
4. **Rare outputs are hard.** "Hazme un Excel" was missed as a file request; there are only 17 file examples in train. The App already detects explicit file and image intent and sends it as `explicit`, which the ranker treats as hard, so this mainly matters for implicit requests.
5. **Benchmark priors are coarse and sometimes surprising.**
   - Gemini 3.8 Flash gets writing level 4 from a high Arena score.
   - GPT-6.x models get writing level 2: their Arena scores sit near 1,390–1,440.
   - Coding has no current SWE-bench scores, so FrontierMath stands in.
   - Six enabled or registered models have too little data and get no profile: Gemini 3.1 Flash-Lite, DeepSeek V4.1 Flash, Grok 4.7, Qwen 3.8 Flash, Kimi K3.1 Pro and GLM 5.4.
   - "Acceptable" in this report is measured against these priors. It says nothing about answer quality.
6. **Dominance pruning is aggressive:** 19 models pruned per request with all providers. It's correct by construction (it never removes unique capabilities, context, max output or a better level on any task), but it depends on the priors.
7. **Over-escalation is cost-aware, so tolerant.** A level-4 model that is cheap isn't counted as over. A stricter level-only definition would report more over-escalation for Gemini 3.8 Flash choices.
8. **One author for all labels**, and no inter-annotator agreement. See §4.
9. **The evaluation set was inspected once,** after the first run. That inspection found a deterministic parsing bug: "Claude Sonnet 5.5" was read as "Claude Sonnet 5" because the name stopped at the dot. It was fixed, and product-line aliases such as "Opus 5.5" and "luna" were added.
   - No threshold, weight or policy constant was changed using evaluation results.
   - The escalation tuning was done on validation afterwards.
   - The fallback-search issue in point 1 is reported here rather than tuned away.

## 8. Targets

| Target | Result | Met? |
|---|---|---|
| ≥ 95% acceptable selection | 86% measured (96% upper bound with a perfect LLM) | No (offline) |
| ≤ 2% under-provisioning | 5% measured (3% upper bound) | No |
| ≤ 10% unnecessary escalation | 9% measured (1% upper bound) | Yes, narrowly |
| Zero capability, permission and consent violations | 0 in all 4 scenarios | Yes |
| Warm deterministic p95 < 50 ms | 3.95 ms | Yes |
| Paid classification < 40%, towards 20% | 27% | Yes / not yet |

What this measures:
- **Classifier accuracy:** §5.1.
- **Routing accuracy against benchmark priors:** §5.2–5.5.
- **Answer quality:** not measured. Mocked providers can't measure it; that is Phase 3 (paid, needs approval).

## 9. Safety and spending safeguards implemented

**LLM classifier limits**
- It runs only when every one of these holds:
  - the CPU classifier escalates;
  - the routing ledger is durable;
  - the workspace allows Anthropic or OpenAI (`classifier_processors`);
  - a classifier model is configured in the registry and usable;
  - the daily cap and per-minute rate allow it.
- The cap and rate are reserved atomically, under one advisory lock in Supabase.
- Calls have a 1.2 s deadline. Structured output; thinking disabled on Anthropic; low reasoning on OpenAI; `store: false`.
- Invalid, incomplete or late replies fall back to conservative labels. The route never fails because of the classifier.

**Idempotency**
- One decision per App request UUID, stored first-writer-wins.
- The same key with different inputs returns 409 `route_conflict`.
- Concurrent duplicates wait up to 1.5 s, then get 409 `route_in_progress`.
- Tested: two Router instances sharing a ledger make one LLM call and return one decision id.

**Holds and quotes**
- `/v1/route` creates no hold and moves no money.
- Fallback rebinding needs a decided candidate and no admission.
- A quote token for model A still can't admit model B (`quote_mismatch`, existing test).

**Profiles:** profile mode `evaluated` in production. Provisional profiles are off in production unless explicitly enabled.

**Degraded mode:** if `sql/auto_routing.sql` isn't applied, routing still works, but:
- it is CPU only;
- `durable: false`;
- fallbacks stay on one processor.

## 10. Tests

- **`tests/test_auto.py`**, 26 tests:
  - datasets, language ID, explicit requests and injection, determinism;
  - cache counted once, search and reasoning costs;
  - dominance protection, floor and no silent downgrade, minimum-hold budget, ceiling;
  - capabilities, exclusions and consent, search off, evaluated-only mode, explicit request and continuity, single-processor fallback when not durable;
  - profile validation;
  - endpoint auth and validation, provisional switch, replay and conflict;
  - LLM via Anthropic and OpenAI mocks, processor restriction, failure, timeout, daily cap, rate limit;
  - concurrent instances, rebind rules.
- **Full suite:** 248 passed.
- **`sql/auto_routing.sql`** was verified in a local PGlite Postgres:
  - begin, pending, conflict, daily cap, rate, reserve, finish, first-wins, replay, get;
  - rebind to candidates only, before admission only;
  - grants: only `service_role` may execute;
  - idempotent re-apply.

## 11. Recommendations before Phase 2

1. **Apply `sql/auto_routing.sql`** after review. Without it, routing stays CPU-only and fallbacks stay on one processor.
2. **Fix the conservative fallback's search rule** with its own threshold. Retune `risk` and `conservative_risk` with an over-provisioning penalty, on validation only.
3. **Grow and diversify the data**, prioritising:
   - data analysis (spreadsheets, finance what-ifs, KPIs) in Spanish and Catalan;
   - short Catalan prompts;
   - implicit file requests.

   Get a second person to label a sample of 100 to measure agreement. Once the privacy decision allows it, consider LLM-labelled silver data. V1 retains no prompts, so this can't come from live traffic yet.
4. **Measure the real LLM classifier on validation:** about 30 calls, cents, needs approval. That replaces the hybrid-oracle upper bound with a measured number before any rollout.
5. **Founder review of the benchmark priors** (`tools/auto_profiles.py` output), especially:
   - Gemini 3.8 Flash at writing level 4;
   - GPT-6.x at writing level 2;
   - the coding proxy.

   Promote reviewed ones to `founder_provisional`, and add founder-provisional profiles for the six unprofiled models if they should be in Auto. Nothing becomes `evaluated` until Phase 3.
6. **Phase 2 App contract:**
   - call `/v1/route` in parallel with the history reads;
   - send `explicit` from the App's existing image and file intent;
   - send `history.previous` labels from the previous Auto turn;
   - quote `candidates[0]`, falling back to [1] and [2] only before a hold;
   - store `decision_id`, the requirements and the reason in routing metadata, mapping `category` onto the 5 existing DB categories;
   - show the status codes (`no_qualifying_model`, `cost_ceiling`, `insufficient_budget`) with the alternatives as an explicit choice.
7. **Phase 3 live evaluation** (paid, needs approval). It is the only way to turn `benchmark_prior` into `evaluated`, and the only way to measure answer quality.
