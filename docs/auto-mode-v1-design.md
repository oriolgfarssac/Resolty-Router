# Auto Mode v1 — research and design (Phase 0)

Status: proposal for approval. Nothing here is implemented, deployed or migrated, and no paid provider calls were made.
Date: 2026-12-17. Scope: Resolty Router (this repository) and Resolty App (`../resolty`).

Every figure marked **[est]** is an estimate that has not been measured. Measured values only exist from Phase 1 onwards.

---

## 1. Executive summary

**Recommendation:** a hybrid router, built in three layers.

1. **Deterministic gate (no model call).** Code decides which models are *allowed and able* to answer:
   - workspace policy, processor consent, paid permission and availability;
   - attachment types, image or file generation, search, and context size;
   - the Auto candidate pool and the user's exclusions;
   - an estimate of whether the reply fits the budget.
2. **Requirement classifier.** It estimates what the request *needs*: task family, difficulty (four levels), reasoning depth and search need.
   - It runs first as a local CPU classifier inside the Router: character n-grams plus structural features, about 1–3 ms.
   - When that classifier is unsure, a cheap LLM classifier with a short timeout runs instead.
   - The classifier only labels requirements. It never names a model.
3. **Deterministic ranking.** Among eligible models, pick the **cheapest model whose quality for that task meets the floor for that difficulty**.
   - Ties are broken by reliability, latency and continuity (prompt-cache savings).
   - Quality scores are data in `models.json` (an `auto` profile for each model). They come from the benchmark tables plus our own evaluation, not from preference lists in code.

Everything else stays as it is: quote → hold → stream → settle runs unchanged on the chosen model. Auto only moves to another candidate *before* a hold exists, so it can never charge twice. Each reply shows the model used and a reason built from a template, with no extra LLM call.

**Why this and not something more advanced:**
- Resolty is small. There are no logged preference data, no GPU, and the stack is serverless (Vercel Python and Node).
- The published evidence shows that careful candidate curation and a decent difficulty signal capture most of the gain. LLMRouterBench (2026) found that many recent learned routers, including commercial ones, don't reliably beat simple baselines, and that model curation matters more than the choice of embedding backbone.
- RouteLLM-style routers solve a binary strong/weak choice and are trained on mostly English Chatbot Arena data. Our problem is a choice among many models with hard capability constraints, in three languages.

**Main honest caveat:** fewer than 20% of requests going to the paid classifier is a realistic target *after* the CPU classifier has learned from enough labelled data. On day one, with about 300 labelled prompts, expect roughly 30–50% of requests to need the LLM classifier **[est]**. Section 9 shows that the money is negligible either way (cents per month at today's volume). The real costs are latency on those requests and the privacy of sending the prompt to one more processor.

---

## 2. Repository audit

### 2.1 Model registry, pricing and capabilities (Router)

- `models.json` has 44 entries. Each has:
  - `id`, `provider` (processor: openai, anthropic, google, alibaba, xai), `native`, `context`, `max_input`, `max_output`;
  - `capabilities` ⊂ {text, image, pdf, office, text_file, reasoning, search, files, image_generation};
  - `tier`, `enabled`, pricing (`base`, `long`, `long_after`, cache prices, search and container fees), `source`, `updated`, `version`;
  - optional `reasoning_effort`, `thinking_bound`, `retires_at`, `creator`, `description`.
- `config.py` `Model` loads all of these, and `/v1/models` serves the catalog to the App with availability.
- **Reuse:** the registry stays the single source of truth. Add an `auto` block to each model (§5.4) rather than a new list anywhere else.
- **Finding:** many entries are superseded versions (GPT-5.x, Opus 4.6–4.8, Sonnet 4.6, Gemini 3.1/3.6, and others). Manual users may want them; Auto should not. A dominance rule plus the evaluated flag handles this without hard-coding names (§5.4).

### 2.2 Providers and availability

- Adapters: `providers/openai_responses.py`, `anthropic.py`, `google.py`, `alibaba.py`, `openai_compatible.py`, `deepseek_files.py`.
- `monitoring.py` `ProviderStatus` keeps a per-model status (for example `metadata_accessible`, `model_access_denied`, `provider_temporarily_unavailable`, `unverified`) from background metadata probes. `/internal/availability` exposes it.
- **Gap:** availability is "can we reach it", not "is it failing right now". There is no rolling error rate. Ranking needs a reliability signal, which can be computed from recent `usage_events` status (failed or unavailable) per model (§5.5).

### 2.3 The previous Auto and why it was removed

- It was removed on 2026-12-12 in App commit `2a4b70a`, "Make chat manual-only: remove Auto routing, web search and free models". The details are in `docs/artifact-and-routing-audit.md`.
- **What it was:**
  - `lib/ai/capabilities.ts`: regular expressions in English, Spanish and Catalan for image versus web versus task category, "demanding" prompts and follow-ups;
  - `lib/ai/routing.ts`: preference lists per category, ranking by quality class, then cost, then the previous model;
  - `model-preference.ts`: "use Claude…" commands in the prompt;
  - free OpenRouter models preferred for simple prompts.
- **Why it failed:**
  - the regular expressions misread intent (the audit traces a PowerPoint request routed as plain text to a free model);
  - the model ids went stale as the catalog changed;
  - quality was asserted by list position rather than measured;
  - free third-party models conflicted with the move to official APIs only.
- **Lessons kept:**
  - capability gating before ranking was right;
  - template reasons were well received and cost nothing;
  - continuity preference was right.
- **Lessons rejected:** keyword routing as the *primary* signal, and model names in code.

### 2.4 Conversation context, memory and caching (App)

- `lib/chat/context.ts` `buildContext(history, prompt, modelId, entry, date, output, names, project, memory, recalled)` builds the context **per model**. It uses that model's context window and output, caps history at about 120K tokens, and adds the project system text, saved memories, recalled passages and the search instructions.
  - **Consequence:** routing must finish *before* the context is built and the request is quoted.
- History is plain text with a `modelId` for each turn, so switching models mid-conversation works. Provider thinking blocks are not replayed.
- **Prompt caching:**
  - Anthropic caching is requested only if the conversation was active in the last 5 minutes (`PROMPT_CACHE_WINDOW_MS`);
  - other providers cache automatically;
  - switching model loses the provider cache, a real cost on long conversations (cache reads are about 0.1× the input price).
- **Memory and summaries:** Claude Haiku 5.5 at low effort through `/v1/memory/extract` and `/v1/context/summarize`. These calls already prove the pattern a cheap classifier call needs (structured output, cost recorded and charged).

### 2.5 Workspace policy, consent and permissions

- RPC `workspace_router_policy` returns:
  - `allowedModels` (null means all), `disabledModels` (from founder `platform_model_policy`), `allowedProcessors`, `consentedProcessors`;
  - `paidAllowed` (member flag or owner);
  - `available`, `workspaceRemaining`, `memberRemaining`.
- The App enforces all of these before quoting. The Router enforces the processor again (`authorize_processor`, `bind_processor`).
- **Reuse as is:** Auto's eligible set = the set a member could choose manually, intersected with the Auto pool.

### 2.6 Quote, hold, stream and settle

- **App:** `quoteModel()` → Router `/v1/chat/quote`.
  - The Router counts input tokens with the provider where possible and returns `max_cost_usd` (the hold ceiling), `estimated_cost_usd`, a budget preflight and the search and file allowance.
  - The App retries once with the largest affordable output.
- **Then:** `begin_workspace_context_chat` creates the `usage_events` row and the hold atomically, checking credit and both monthly limits.
- **Then:** `mark_workspace_router_dispatched`, then `/v1/chat/completions`, stream, settle.
- **Hard constraints for Auto:**
  - a quote is for one model (the Router rejects `X-Resolty-Fallback-Models` on both quote and admission);
  - the request id is the provider idempotency key;
  - a provider token count can be a provider network call (latency), so quoting several candidates costs latency and should be avoided.
- Default output budgets are 16K tokens (text) and 32K (tools), so holds on top models are large. For example, Opus 5.5 at 32K output is a hold of about $0.65 plus input.
  - Budget-fit filtering therefore really changes choices for low-balance users.
- **Already in place:**
  - `usage_events.selection_mode` ('auto' or 'manual'), `task_category` ('general', 'writing', 'coding', 'research', 'analysis') and `routing_reason` (1–240 characters, required when the mode is 'auto');
  - the begin RPC's `p_mode`, `p_category` and `p_reason`;
  - the stream's first `accepted` event already carries `reason`, and the UI has `streamInfo.reason`.

### 2.7 Benchmarks, usage and latency

- **Benchmarks:**
  - App migration `20261218090000_learn_benchmarks.sql` holds `benchmark_sources` and `benchmark_results`;
  - synced daily from Epoch AI (GPQA Diamond, OTIS mock AIME, FrontierMath, SWE-bench Verified, SimpleQA Verified) and LMArena text;
  - the mapping lives in `lib/learn/benchmarks.ts` (`EPOCH_MODELS`, `ARENA_MODELS`).
  - **Coverage is incomplete:** DeepSeek V4.1 Flash (1214) and Qwen 3.8 Flash are deliberately unmapped, and several Alibaba-served and older models have no rows.
- **Latency:** `learn_model_latency(p_days)` gives real time-to-first-token and duration per model from Resolty replies, for models with at least 30 replies.
- **Usage:** `usage_events` holds status, cost, tokens and model per request, which is enough for a rolling failure rate and real cost per task category.
- **Risk:** benchmarks measure maths, science, coding and factual recall. Most Resolty traffic (marketing, support, admin writing in Spanish and Catalan) is closest to Arena text, which is English-heavy. Our own evaluation must carry the weight for writing tasks.

### 2.8 Settings, picker, flags, schema

- **Picker:** `components/chat/model-picker.tsx` has search, favorites (in auth `user_metadata.favorite_models` via `/api/favorite-models`, which refreshes the JWT) and provider groups. `chat-panel.tsx` holds `selection: ModelId | null`.
- **Request contract:** `lib/chat/request.ts` accepts `model` or a legacy `selection` envelope, and currently rejects anything other than `mode: "manual"`.
- **Settings:** `app/(workspace)/app/settings/page.tsx` has sections such as Memory, Account and appearance, General, Members and access, AI providers, and Your data. "AI providers" is the natural neighbour for an "Auto mode" card.
- **No feature-flag system exists.** It is needed for the controlled rollout in Phase 4.

### 2.9 Reuse, change and risk summary

| Reuse unchanged | Modify | New |
|---|---|---|
| Policy RPC, processor consent, quote/hold/settle, idempotency, `alternatives`, `accepted.reason`, `selection_mode` / `routing_reason` columns, benchmark and latency data, memory-style Router LLM endpoint | Request contract (`auto`), chat route (route before context), `task_category` check values, picker selection type, `models.json` schema (`auto` block) | Router `/v1/route` + classifier, Auto profiles + evaluation tooling, user Auto preferences table, feature flag, routing decision log |

**Architectural risks:**
- Routing adds a step on the path to the first token.
- The classifier sends the prompt to one more processor.
- Benchmark coverage is uneven.
- Mid-conversation switches lose the cache and change style.
- Under-routing a hard request to a weak model is the most visible failure.

---

## 3. Routing strategies compared

Sources:
- RouteLLM, the repository and Ong et al., arXiv:2406.18665;
- LLMRouterBench, Li et al., arXiv:2601.07206;
- FrugalGPT, Chen, Zaharia and Zou, arXiv:2305.05176.

Only the abstracts and the README were read. Details beyond them are marked as inference.

| Approach | Precision | Multilingual EN/ES/CA | Added latency | Running cost | Vercel fit | Maintenance | Verdict |
|---|---|---|---|---|---|---|---|
| **Deterministic rules** (features, hard constraints) | High for *capabilities* (attachments, image/file request flags, context); poor for difficulty | Neutral (structural) | <1 ms | 0 | ✓ | Low if limited to structure; high if keyword lists grow | **Use for gating only** |
| **CPU statistical classifier** (char 2–5-gram TF-IDF + logistic regression, plus structural features) | Medium; good on task family, weaker on difficulty | Good: character n-grams handle accents, ES/CA closeness and code-switching without tokenizers | 1–3 ms **[est]** | 0 | ✓ (pure Python/NumPy-free scoring from a JSON weight file; a few MB) | Retrain offline when labels grow | **Primary classifier** |
| **Multilingual embeddings + kNN or linear head** (sw_ranking style) | Medium-high | Very good with multilingual models | Local model on Vercel: cold start plus bundle size (ONNX multilingual-e5-small ≈ 120 MB) is impractical. API embeddings: 100–300 ms network **[est]** | API: ~$0.02 per 1M tokens, negligible | Local ✗ / API ✓ | Medium | **Later**, on the RTX 3060 (local, ~5 ms) behind the same interface |
| **Cheap LLM classifier** (Haiku 5.5 / GPT-6 Luna / Qwen 3.8 Flash, structured JSON) | High on nuanced difficulty and intent; occasionally inconsistent | Very good | 300–900 ms TTFT **[est]** | ~$0.00006–0.0001 per call **[est]** | ✓ (Router already calls these) | Low (a prompt) | **Fallback for low confidence** |
| **Learned preference routers** (RouteLLM mf, bert, causal_llm) | Strong *for binary strong/weak* on Arena-like traffic; README claims up to 85% cost cut at 95% GPT-4 quality on MT-Bench | Not evaluated; Arena data mostly English; mf/sw need OpenAI embeddings | Varies | Low | Partial | Needs preference data we don't have; built around two-model pairs | **Not for v1** |
| **Cascades** (FrugalGPT: answer with a cheap model, score it, escalate) | High quality per dollar in the paper (claims up to 98% cost cut matching GPT-4) | Depends on the scorer | Doubles latency on escalation; can't stream the first answer | Pays twice on escalation | ✓ technically | Medium | **Rejected for chat**: conflicts with streaming, the one-hold-per-request rule and the no-duplicate-charges rule |
| **Hybrid** (gate → CPU classifier → LLM if unsure → deterministic ranking) | Highest practical precision for the cost | Good | ~3 ms for most requests; +300–900 ms for the unsure share | Cents per month | ✓ | Medium | **Recommended** |

**What the literature supports, and what it doesn't:**
- **Supported (stated in the abstracts):**
  - routing by query difficulty can cut cost substantially without quality loss (RouteLLM, FrugalGPT);
  - simple baselines are hard to beat, and curating a small candidate set matters more than router sophistication (LLMRouterBench);
  - thresholds must be calibrated on your own traffic (RouteLLM README).
- **Not supported by anything we read:**
  - any multilingual or Catalan routing evidence;
  - routing among 10+ models under hard capability constraints.
- Our evaluation therefore has to establish these for Resolty itself. Published cost-reduction numbers should not be quoted as expectations.

---

## 4. Proposed architecture

### 4.1 Where it runs

The engine lives in the **Router**, as `POST /v1/route`.
- The Router owns the registry, prices, availability and provider access. It is the natural home for the classifier and the future local-inference swap, and it matches the roadmap (Phase 1 = Router).
- The **App** keeps everything that needs user data: policy, attachments, history, budget, preferences. It sends the Router a compact *request profile* rather than raw history.

The prompt text is sent to the Router (it already receives it for inference). History is summarized as numbers: token estimate, previous model, minutes since the last message, and message count.

### 4.2 Decision flow

```
App /api/chat (Auto selected)
 ├─ auth, request, workspace, policy, catalog, duplicate check        (unchanged, parallel)
 ├─ attachments loaded → attachment kinds                              (unchanged)
 ├─ ┌ POST Router /v1/route  ───────────────┐   in parallel with history/project/memory/recall reads
 │  │ 1 gate: eligible = catalog ∩ auto pool  │
 │  │   ∩ policy-permitted ∩ processors       │
 │  │   ∩ user prefs ∩ available ∩ caps       │
 │  │   ∩ context-fit (estimate)              │
 │  │ 2 features (structural, language)       │
 │  │ 3 CPU classifier → requirements + p     │
 │  │   if p < τ: LLM classifier (≤1.2 s)     │
 │  │     on timeout/error: conservative      │
 │  │ 4 rank: cheapest meeting quality floor  │
 │  │   (+ budget estimate, reliability,      │
 │  │    latency, continuity/cache)           │
 │  └→ {candidates[≤3], requirements, reason_code, decision_id}
 ├─ build context for candidates[0] → quote → budget check
 │    on quote failure, context overflow or unaffordable: try candidates[1], then [2]   (no hold exists yet)
 ├─ begin_workspace_context_chat(p_mode='auto', p_category, p_reason)  → hold
 └─ dispatch/stream/settle                                             (unchanged; no automatic model switch after the hold)
```

Latency budget: the route call overlaps with the history, memory and recall reads, which already take tens to hundreds of ms. The added time to first token should therefore be close to zero when the CPU classifier decides. When the LLM classifier runs, the added time is about its latency minus the overlap.

### 4.3 Request profile (App → Router)

```json
{
  "prompt": "…(the user's message, truncated to 8 KB for classification)…",
  "language_hint": "es",                      // UI locale; the classifier detects the language itself
  "attachments": ["image", "pdf"],            // kinds only, never file contents
  "wants": { "image": false, "file": false }, // from existing App intent checks (wantsImage, artifact intent)
  "search": "default|auto|prefer|off",        // the project's search mode
  "history": { "tokens_est": 18400, "messages": 14, "previous_model": "anthropic/claude-sonnet-5.5", "idle_seconds": 95 },
  "eligible": ["…model ids already permitted for this member…"],
  "excluded_by_user": ["…"],
  "budget_usd": "0.84",                       // min(available, workspace remaining, member remaining) converted
  "classifier_processors": ["anthropic","openai"]  // processors this workspace allows; restricts the LLM classifier
}
```

Response:

```json
{
  "decision_id": "uuid", "engine": "auto-v1.0", "classifier": "cpu|llm|fallback",
  "requirements": { "task": "coding", "difficulty": 3, "reasoning": "high", "search": "optional", "language": "ca", "confidence": 0.81 },
  "candidates": [ { "model": "…", "reason_code": "coding_demanding", "est_cost_usd": "0.031" }, … ],
  "reason": { "code": "coding_demanding", "params": { "task": "coding", "level": "demanding" } }
}
```

### 4.4 Classifier interface (swappable)

```python
class RequirementClassifier(Protocol):
    name: str
    async def classify(self, profile: Profile, deadline: float) -> Requirements | None
```

Implementations:
- `LinearCharNgram` (v1, in-process);
- `LlmClassifier` (v1 fallback, via the existing provider adapters);
- `LocalEmbedding` (future, the RTX 3060 behind an HTTP endpoint; the same interface with its own timeout).

The ranking code never changes when a classifier is swapped.

---

## 5. Classification and ranking methodology

### 5.1 Requirements schema (what the classifier outputs)

| Field | Values | Notes |
|---|---|---|
| `task` | conversation, writing, transform (summarize, translate, rewrite, extract), support, coding, math_reasoning, research, document_analysis, data_analysis, creative | Maps onto the five stored `task_category` values, or the check constraint is extended (§6) |
| `difficulty` | 1 trivial · 2 standard · 3 demanding · 4 frontier | The main cost lever |
| `reasoning` | none, low, high | Feeds the reasoning-effort choice later; v1 only uses it in ranking |
| `search` | none, optional, required | Gated by the project's search mode and model `search` capability |
| `language` | en, es, ca, other | Measured, not assumed; used for evaluation slices |
| `confidence` | 0–1 | Calibrated probability from the CPU model; the LLM classifier gets a fixed prior |

**Hard capability requirements are not classified.** They come from deterministic signals:
- attachment MIME types;
- the App's existing image and file intent (`wantsImage`, artifact intent) plus an explicit composer toggle where one exists;
- the context-size estimate.

This is the main correction over the old design, where regular expressions decided capabilities.

### 5.2 Deterministic features (computed in about 1 ms)

- Prompt length in characters and tokens.
- Code fences, stack-trace shapes, file paths and extensions.
- Equation and LaTeX density, numeric density.
- Question count, list structure, explicit output-length asks.
- Pasted-document length (a long prompt with a short instruction is often a "transform" and is usually easy).
- Attachment kinds, conversation depth, previous model and its tier, language identification (character trigram profile).

These are inputs to the classifier, not decisions.

### 5.3 CPU classifier

- **Model:** character 2–5-gram plus word-unigram hashed features (2^18), concatenated with the features above. Two heads, multinomial logistic regression for `task` and ordinal regression for `difficulty`, plus small binary heads for `search` and `reasoning`.
- **Packaging:** trained offline (scikit-learn in a dev-only script) and exported as a sparse weight JSON of 1–3 MB **[est]**. Scored in pure Python at runtime with no new runtime dependency.
- **Confidence:** temperature-scaled on a validation split. If `max(p_difficulty) < τ` (τ calibrated so the estimated under-provisioning rate stays ≤ 3%), the LLM classifier runs.
- **Training data:**
  - the evaluation-style labelled set (§10), plus synthetic, paraphrased and translated variants (generating them is a paid call and needs approval);
  - later, distillation: LLM-classifier labels on live traffic become silver labels. This needs a privacy decision (§12) because it means retaining prompt text for training.

### 5.4 Model Auto profiles (data in `models.json`)

```json
"auto": {
  "eligible": true, "evaluated": "2026-12-20", "eval_version": "auto-eval-1",
  "quality": { "conversation": 3, "writing": 3, "transform": 3, "support": 3, "coding": 2, "math_reasoning": 2,
               "research": 3, "document_analysis": 3, "data_analysis": 2, "creative": 3 },
  "languages": { "es": 0, "ca": -1 },          // adjustment for weaker languages
  "notes": "Catalan formality slips in eval; demote one level for ca."
}
```

- **Quality levels 1–4 mean:** "acceptable up to that difficulty". A model with `coding: 3` is acceptable for coding requests at difficulty ≤ 3.
- **How a level is set** (a script proposes, a founder approves):
  1. **Benchmark prior:** map tasks to benchmarks. Coding → SWE-bench Verified; math_reasoning → OTIS AIME, FrontierMath, GPQA; research → SimpleQA plus GPQA; writing, conversation, support and transform → Arena text. Convert percentile among *current* models into levels.
  2. **Own evaluation:** the model's pass rate on our labelled prompts for that task by difficulty (Phase 3) overrides the prior when it exists.
  3. **No data, no pool:** a model with neither benchmark coverage nor our evaluation has `eligible: false`. New models therefore never enter Auto until evaluated, as required.
- **Dominance pruning** (automatic, no names): exclude model A if an eligible model B, from a processor the workspace allows, has quality ≥ A on every task and an expected price ≤ A. This retires superseded versions (Opus 4.6 versus Opus 5.5, and so on) from Auto without code lists. It runs per request on the *eligible* set, so if a workspace only allows A, A still serves.
- Profiles live in the Router, versioned with the registry. A founder-dashboard view can show them read-only in Phase 2; editing goes through a pull request.

### 5.5 Ranking

Given the requirements (task t, difficulty d, language ℓ) and the eligible models:

1. **Floor:** keep models where `quality[t] + lang_adj[ℓ] ≥ d`. If none, step d down by 1 and mark the reason `best_available`. Never go below d−1 without telling the user (reason `limited_by_policy` or `limited_by_budget`).
2. **Expected cost per request:**
   `E[cost] = in_tokens × p_in(eff) + E[out | t, d] × p_out + E[searches] × p_search`.
   - `in_tokens` = history estimate + prompt; long-context pricing is applied above `long_after`.
   - `p_in(eff)` = the cache-read price for the previous model when the conversation is warm (idle < 5 min, Anthropic; provider-automatic caches use their documented discount), and the full price otherwise.
   - `E[out | t, d]` is the median output from our `usage_events` per task and difficulty (cold start: 600 / 1,200 / 2,500 / 4,000 tokens **[est]**), times a per-model verbosity factor where known.
3. **Budget estimate:** drop models whose *hold ceiling* (the same formula the Router uses, with the default output) exceeds `budget_usd`. The quote stays authoritative; this only avoids obvious failed quotes.
4. **Score among survivors:**
   `score = E[cost] × (1 + 0.5·failure_rate_24h) × latency_penalty − continuity_bonus`.
   - `latency_penalty` = 1 + max(0, (p50_ttft − 2 s) / 20 s), from `learn_model_latency`; it is 1 when there is no data.
   - `continuity_bonus` = the cost saved by the cache when staying on the previous model, so continuity is valued in euros rather than as an arbitrary weight.
   - The previous model also wins exact ties, for consistency of style.
5. **Output:** the top 3 *distinct processors where possible*, so the pre-hold fallbacks don't share an outage.

Every constant above is a parameter in one versioned file (`auto_policy.json`), tuned only against the evaluation set.

### 5.6 Reasons without an LLM

The reason code plus parameters render templates in the App, for example:
- "Coding · demanding — strongest coding level at the lowest cost."
- "Short question — fastest capable model."
- "Kept the same model to reuse the conversation context."
- "Reads your PDF."
- "Within your remaining budget."
- "Search needed — model with live web search."

They are stored in `routing_reason`, which is limited to 240 characters.

---

## 6. Required changes

### Router (Phase 1)
- `auto/`: `features.py`, `classifier_linear.py` + `weights/auto-v1.json`, `classifier_llm.py` (structured output, the processor chosen from `classifier_processors`, 1.2 s deadline, prompt truncated to 4 KB, no logging of prompt text), `rank.py`, `policy.json`.
- `models.json` `auto` blocks, plus a schema check in `config.py`. `/v1/models` exposes `auto.eligible`, so the App can show which models Auto may use.
- `POST /v1/route` (authorized like the other endpoints). It returns candidates, requirements, reason, `decision_id` and classifier cost (if any). It is idempotent on the request id, so a retried App call does not re-classify or re-bill.
- `tools/auto_eval.py`: offline evaluation with mocked providers (§10), and a profile proposer from benchmark exports.
- Classifier cost: returned in USD, like memory and summaries.

### App (Phase 2)
- `lib/chat/request.ts`: accept `selection: { mode: "auto" }` (no model) alongside manual.
- `app/api/chat/route.ts`:
  - when Auto, call `/v1/route` in parallel with the context reads;
  - loop over candidates for context, quote and budget *before* `begin_workspace_context_chat`;
  - pass `p_mode='auto'`, `p_category`, `p_reason`;
  - the `accepted` event already carries the model and reason.
- Picker: an "Auto" row at the top, and the selection type `{ mode: "auto" } | { mode: "manual", model }`. Favorites are untouched.
- Settings: the "Auto mode" card (§7).
- Reply identity: show "Auto → Model name" plus the reason on hover or focus.

### Database (migrations applied manually)
1. `usage_events`: extend `task_category` to the new task set, or keep the five values and store the fine-grained task in a new `routing_decision jsonb`. The jsonb holds engine version, classifier used, requirements, candidates, estimated costs and classifier cost, with **no prompt text**.
2. `auto_model_preferences(user_id, workspace_id, excluded_models text[], excluded_creators text[], updated_at)` with RLS (own rows only). Exclusions are stored, not inclusions, so improvements to the recommended pool reach users automatically. A table rather than `user_metadata`, because `user_metadata` sits in the JWT and favorites already use it.
3. `feature_access(user_id, feature text, enabled boolean)` or a platform setting with an allowlist, for the rollout in Phase 4.
4. `auto_routing_costs` (decision id, workspace, processor, tokens, cost), or a ledger kind, depending on the billing decision in §12.

---

## 7. Settings and UX plan

- **Settings → "Auto mode" card** (beside AI providers, same `SettingsCard` styles, monochrome and ASCII touches, WCAG AA):
  - provider groups (OpenAI, Anthropic, Google, DeepSeek, Qwen, Kimi, GLM) with a switch each, then models nested under them;
  - only models with `auto.eligible` appear; others show as "Not evaluated for Auto yet";
  - models the workspace disables or whose processor isn't consented are shown greyed out, with the reason: "Disabled by your workspace", "Needs Alibaba Cloud consent";
  - "Restore recommended" clears the exclusions.
  - Precedence, strictly: platform and workspace policy → consent → availability → user exclusions → Auto pool. A user can only narrow the pool.
- **Picker:**
  - "Auto" is the first row, with a one-line description: "Picks the most cost-effective model that can do the job well";
  - manual models below exactly as today;
  - the selection persists per conversation as it does now;
  - when "Auto" is selected, the composer chip reads "Auto".
- **Reply:** the model logo and name as today, prefixed with a small "auto" label-mono tag. The reason is shown in the existing reason slot, and a "Retry with a stronger model" action re-runs the message in manual mode with the next-tier candidate (a user-visible escalation, not an automatic one).
- **Defaults:** manual stays the default until Phase 4 approves Auto as the default for new chats.

---

## 8. Privacy, billing and fallback safeguards

- **Privacy:**
  - The CPU classifier runs in the Router and sends nothing anywhere.
  - The LLM classifier only uses a processor in the workspace's `allowedProcessors` and consent. If none qualifies, it is skipped and the conservative fallback is used.
  - It is sent only the truncated prompt, never history or files. Prompts are not logged.
  - The decision log stores labels and numbers only.
  - The privacy policy should mention that a short excerpt may be classified by an allowed processor.
- **Billing:**
  - Routing never creates a hold. Only the final chosen model is quoted and held, so Auto cannot double-charge.
  - Candidate fallbacks happen *before* admission, where no money has moved.
  - After the hold is taken and dispatch is marked, behaviour is the current one: no silent model switch, release or partial settlement as today, and the error shows `alternatives`.
  - Classifier cost (about €0.0001) is either absorbed and recorded internally, or charged as a ledger line like memory (§12).
- **Failure handling:**

| Failure | Behaviour |
|---|---|
| Classifier times out or errors | Conservative requirements: task from the CPU head, difficulty = max(CPU estimate, 3). Reason "Chosen for reliability". Logged. |
| `/v1/route` unavailable | App falls back to the conversation's previous model if it's permitted, otherwise shows "Auto is unavailable, choose a model". It never picks a model in App code. |
| No eligible model | 422 with a clear reason (capability, policy, budget, consent) and the manual alternatives the user *can* pick. |
| Quote fails or context overflows on candidate 1 | Try 2, then 3. Each quote uses the same request id; the Router's idempotent quote handling must be checked for re-quoting with a different model under the same key (Phase 1 task). |
| Insufficient budget | Cheaper candidates within the floor, then d−1 with the reason "Within your remaining budget", then the existing 402 with affordable output. |
| Processor restricted | Filtered at the gate; never attempted. |
| Stream fails after dispatch | Unchanged pipeline (no automatic retry). The user can retry, which runs Auto again and may choose differently. |

---

## 9. Performance and cost targets

| Metric | Target v1 | Notes |
|---|---|---|
| Deterministic route p95 (warm, in Router) | < 50 ms, expected ~5 ms **[est]** | Features + linear scoring + ranking over ≤ 44 models |
| `/v1/route` round trip p95 (warm) | < 120 ms **[est]** | Hidden behind the context reads |
| Added time to first token, p50 / p95 | ≤ 30 ms / ≤ 900 ms | p95 dominated by LLM-classified requests |
| Share of requests using the paid classifier | ≤ 40% at launch, ≤ 20% after distillation | Honest staging (§1) |
| Classifier cost per classified request | ≤ $0.0002 | Haiku 5.5: ~600 in × $0.10/M + ~60 out × $0.50/M ≈ $0.00009 **[est]** |
| Monthly routing cost | At 20k Auto messages/month and 40% classified: 8k × $0.0001 ≈ **$0.80/month** **[est]** | Even 1M messages ≈ $40 |
| Under-provisioning (chose below an acceptable tier) | ≤ 3% offline, ≤ 5% live | The failure users notice |
| Unnecessary escalation (above the top acceptable tier) | ≤ 15% | Wasted money, less visible |
| Acceptable-tier accuracy | ≥ 85% offline (held-out), ≥ 90% after Phase 3 | |
| Cost versus "always strong" baseline | ≥ 50% lower at ≤ 3% quality loss (human-judged) | Measured in Phase 3 only |
| Route-caused failures (no candidate, wrong capability) | < 0.5% of Auto requests | |

The money is negligible. The binding constraints are under-provisioning and tail latency. That is why the threshold τ is tuned on under-provisioning rather than on classifier cost.

---

## 10. Evaluation strategy

### Dataset (`auto-eval-1`)

- **Size:** 100 prompts now, extensible to 300.
- **Languages:** EN 40, ES 35, CA 25, including about 8 mixed-language or code-switched prompts.
- **Domains (≈):** marketing 12, customer support 12, administration 12, programming 16, research and current facts 12 (search), document analysis 12 (PDF, image and office fixtures), general business productivity 12, plus capability and continuity cases 12 (image generation 3, file creation 3, follow-ups 4, long pasted text 2).
- **Labels for each prompt:**
  - hard requirements;
  - `task`, `difficulty`;
  - an **acceptable tier set** (for example {2, 3}) rather than one model;
  - the minimum acceptable tier;
  - notes on what a good answer must contain.
- **Labelling:** two independent labellers, with disagreements resolved by discussion. Cohen's κ is reported for difficulty.
- **Adversarial cases:**
  - short but hard ("prove that …", "fix this race condition");
  - long but easy (summarize this pasted page);
  - polite filler in Catalan or Spanish;
  - "use the most expensive model" (Auto ignores model requests in the prompt; the user picks manual for that);
  - prompt injection in a pasted document.
- **Split:** 70 tuning / 30 held out, stratified by language and domain. The held-out set is never used to tune τ, weights or profiles.

### Offline and mocked-provider evaluation (free)

- `tools/auto_eval.py` runs `/v1/route` logic on every prompt with mocked policy, catalog and budget scenarios (full credit, low credit, Alibaba not consented, Anthropic disallowed). It reports:
  - acceptable-tier accuracy, under- and over-provisioning, and capability violations (must be 0);
  - per-language and per-domain slices;
  - estimated cost;
  - classifier share and latency.
- The LLM classifier's *decision quality* needs its outputs. Offline, a recorded fixture is used, once a single approved labelling run has produced it.
- **Baselines on the same data:**
  - always cheapest capable;
  - always one fixed mid model;
  - always the strongest;
  - rules-only (features → difficulty heuristics);
  - the CPU classifier alone;
  - the LLM classifier alone;
  - random within the capable set;
  - the old regex router re-implemented on today's catalog.
- **Acceptance (Phase 1 → 2):**
  - hybrid ≥ 85% acceptable-tier on held-out;
  - under-provisioning ≤ 3%;
  - 0 capability or policy violations;
  - beats rules-only and cheapest-capable on under-provisioning at equal or lower cost than fixed-mid;
  - deterministic p95 < 50 ms in a local benchmark.

### Live evaluation (Phase 3, paid, needs approval)

- For each prompt, generate the Auto pick and the strongest-model baseline.
- Use blind pairwise human review by two reviewers per item: "Is A acceptable?" and "A vs B: better, same or worse". An LLM judge is only a secondary signal and is calibrated against the human labels.
- **Cost estimate:** average 2K input / 800 output tokens.
  - Baseline Opus-tier ≈ $0.024 per prompt; the Auto pick averages about $0.005; an optional judge ≈ $0.02.
  - About **$5 per 100-prompt run**; 300 prompts × 3 runs ≈ **$45**. Image and file cases add about $0.05–0.20 each **[est]**.
- **Acceptance (Phase 3 → 4):**
  - Auto acceptable on ≥ 95% of items;
  - "worse than baseline" ≤ 10%;
  - cost ≥ 50% below baseline;
  - measured p95 added time to first token ≤ 900 ms.

### Rollout (Phase 4)

- Founders first, then about 10 selected users behind `feature_access`.
- Monitor:
  - escalation clicks ("Retry with a stronger model") — a rate above 5% is a red flag;
  - manual overrides right after an Auto reply;
  - the failure rate, cost per task, and the classifier share.
- Acceptance for general availability: two weeks within the targets in §9, with no billing incidents.

---

## 11. Implementation tasks

### Phase 1 — Router
1. `auto` schema in `models.json`, validation in `config.py`, `auto.eligible` exposed in `/v1/models`.
2. A profile proposer from benchmark exports (App tables → a JSON export), with founder review of initial profiles for current models only.
3. Feature extraction plus language identification, with unit tests.
4. The labelled dataset `auto-eval-1` (100 prompts, two labellers).
5. Training script (dev dependency only) → weight JSON; pure-Python scorer; calibration of τ.
6. The LLM classifier with schema, deadline, processor selection, cost reporting and an idempotency cache.
7. Ranking: floor, expected cost, cache-aware continuity, budget estimate, dominance pruning, reliability and latency inputs (fed by the App or a nightly snapshot).
8. `POST /v1/route` with an auth, contract and version bump (`auto_route` in `/v1/contract`).
9. An offline evaluation harness and baselines, a report in `docs/`, and checks for re-quoting under the same request id.

### Phase 2 — App
1. Request contract `selection.mode = "auto"`, and the chat route's candidate loop before admission.
2. Migrations: `routing_decision`, the `task_category` change, `auto_model_preferences`, `feature_access`.
3. Picker "Auto" row; reply "auto" tag with reason; "Retry with a stronger model".
4. The settings card with provider groups and models, policy greying, and restore.
5. Founder dashboard: an Auto panel with share, classifier share, tier distribution, escalation rate and cost versus a manual counterfactual.
6. Tests: the route with mocked Router (candidate fallback, budget, consent, no double hold), plus a UI accessibility pass.

### Phase 3 — Live evaluation
1. An approved budget, the generation runs, blind human review, a judge calibration.
2. Profile corrections from the results; τ and constants re-tuned on the tuning split only; a final held-out report.
3. Synthetic data expansion (approved) and the first distillation, if the privacy decision allows it.

### Phase 4 — Rollout
1. The allowlist; monitoring dashboards; alert thresholds.
2. Weekly profile review as models change; a rule that a new model needs evaluation before `eligible: true`.
3. The decision on whether Auto becomes the default for new chats.

---

## 12. Risks, tradeoffs and open decisions

**Risks and how they are handled:**

| Risk | Mitigation |
|---|---|
| **Under-routing hard requests.** It is the most damaging failure, because users judge the product by the bad reply. | Calibrate τ on under-provisioning; conservative fallback = difficulty ≥ 3; a visible "Retry with a stronger model". |
| **Benchmark mismatch.** Business writing in Spanish and Catalan isn't what the benchmarks measure. | Our own evaluation overrides benchmark priors; language adjustments per model. |
| **Small labelled data.** A linear model trained on about 300 examples will be weak on difficulty. | The LLM fallback covers the gap; the paid-classifier share drops only as labels grow. If distillation isn't permitted, the share may stay at about 30–40%. That is acceptable cost-wise, but tail latency stays higher. |
| **Profile maintenance.** Levels become stale as models change; this is the same failure mode as the old lists, only better contained. | Profiles are data with an evaluated date and a version, and new models are excluded until evaluated. It still needs a human every time the catalog changes. |
| **Style switching mid-conversation.** It feels inconsistent. | The continuity bonus; switching only when the floor demands it or the saving is real. |
| **The Router becomes a dependency for every Auto message.** | The App fallback to the previous model; `/v1/route` is in-process and cheap. |

**Unresolved decisions (yours):**
1. Charge the classifier cost to the user as a ledger line, like memory, or absorb it? Recommendation: absorb it and record it internally. It is below €0.001 per message.
2. May Auto prompts be retained to train the CPU classifier (distillation)? Options: never; opt-in per workspace; only labels and hashed features.
3. Which processors may run the LLM classifier: the same processor as the likely answer, or a fixed cheap one (Haiku 5.5) when allowed?
4. Is the user's pool per workspace or global per user? Recommendation: per workspace, because policies differ.
5. Should workspace admins get an "Auto cost ceiling per message" (for example "never above €0.10 hold")? That is useful for teams but adds settings.
6. Keep five stored categories, or migrate to the finer task set?
7. Is "Retry with a stronger model" a manual action only (recommended for v1), or may Auto escalate on its own once quality signals exist?
8. Does Auto respect reasoning effort per request in v1, or keep the registry's fixed effort? Recommendation: fixed in v1, effort in a later phase.

**Why this fits Resolty now:** it uses only existing infrastructure, keeps the money pipeline untouched, and costs cents per month to run. It also replaces the old design's two failures — regular expressions as decisions and model names in code — with labelled data and versioned profiles. The more advanced options (learned preference routers, cascades, local embeddings) either need data or hardware we don't have yet, or conflict with streaming and single-hold billing. The classifier interface leaves room for the RTX 3060 later without changing ranking or billing.
