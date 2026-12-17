# Auto Mode v1 — Phase 2: App Integration and Founder Testing

Status: implemented and committed locally in both repositories. Nothing is pushed or deployed, no migration has been applied, and no paid provider calls were made in Phase 2. Auto is off for every customer.

## 1. What was built

**Router (policy `auto-policy-3`)**
- When the external classifier is unavailable (outage, budget, rate limit, processor not allowed), Auto routes on the plain CPU labels (`degraded_labels: "cpu"`). Capability, permission, consent and budget checks are unchanged.
- Minimum affordable output of 1,024 tokens for difficulty 1–2 text requests with no required search (`hold.light_minimum_output_tokens`). Other requests keep 4,096. Every candidate reports its floor as `minimum_output_tokens`, so the App applies the same rule.
- Short acknowledgements ("gràcies, ara funciona", "ok perfect") are routed as simple conversation and never inherit the previous turn.
- Implicit file requests (decks, spreadsheets, Word documents, PDF export) are routed as file output. Questions about those tools are not.
- Requests that need live search also need research evidence in the chosen model: research level ≥ difficulty − 1.
- The evaluator now gives each scenario the measured labels of the classifier that scenario allows. This fixes the Phase 1.5 discrepancy, where the Anthropic-disabled scenario was scored with Haiku labels.
- A new randomized test (300 cases) checks that candidates and alternatives never leave eligible − excluded models − excluded creators. It covers every status, explicit requests and continuity.

**App**
- `POST /v1/route` client (`gateway.route`) and the Auto path in `app/api/chat/route.ts`:
  - The route profile is built from metadata only: the message (the Router reads its opening), attachment kinds, image intent, the project's search mode, history counts, the previous model and its labels, and the conversation's idle time.
  - It runs in parallel with the project, memory, recall, history and exchange-rate reads.
  - Eligible models are workspace-permitted ∩ processor-allowed/consented ∩ Router-available − the member's Auto exclusions.
  - Budget is the smallest of credit, the workspace limit and the member limit. The workspace Auto ceiling is sent as `cost_ceiling_usd`.
  - `profile_mode` is `provisional` only when access allows it (founders or an internal deployment).
- Every returned candidate is checked again against the current pool, so a replayed or stale decision can't reach an excluded model. Confirmation-only alternatives are never sent silently.
- Candidates are tried in order, only before any hold exists. Each one gets its own files, image mode, output default, context and a fresh quote. The first that authorizes proceeds through the unchanged hold, stream and settle flow, with `p_mode 'auto'`, `p_category` and `p_reason`.
- A non-routed decision, a Router outage, or candidates that all fail return a clear reason and permitted alternatives. The App never silently falls back to another model and never bypasses a limit.
- Each request writes one row to `auto_routing_decisions`: labels, ids, costs, timings and the attempt. No prompt text is stored.
- **Model picker:** Auto sits at the top with an ASCII mark (`<>`) and one line of description. Favorites, provider groups and search are unchanged.
  - A conversation whose last reply was Auto reopens in Auto, not on the model Auto picked.
  - When Auto is selected, the attach button accepts what any eligible model reads.
- **Settings → You → Auto** (visible only when Auto is enabled):
  - Turn individual models or whole provider groups on or off, using the live catalog, logos, pricing and capabilities.
  - Unavailable models are shown with the reason, such as workspace-disabled or availability status.
  - Restore defaults, and an empty state when nothing is eligible.
  - Owners and admins also get a per-reply Auto limit. Preferences are per user per workspace, and workspace policy always applies first.
- **Chat:**
  - The routing status ("Choosing a model…") appears only after 900 ms, so fast routes don't flicker. It respects reduced motion.
  - Replies show the actual model's name and logo plus a quiet `auto` tag.
  - Usage details gains a "Chosen by" line, built from the structured decision (no LLM call). Cost and usage information is unchanged.
- **Founder diagnostics** at `/internal/auto` (founders only, MFA as elsewhere), built with the existing founder components:
  - Totals, routing time p50/p95, classifier cost, and estimated savings against a stated baseline.
  - Model, task, difficulty, classifier and outcome distributions, plus the fallback count.
  - A recent-decisions table with per-decision inspection: labels, confidence, classifier, timing, candidates, alternatives, reason, and expected vs actual cost.
  - The baseline is the same replies' tokens at `AUTO_SAVINGS_BASELINE_MODEL` list price (default `anthropic/claude-sonnet-5.5`), with classifier cost subtracted.

## 2. Architecture notes

- The decision contract is validated field by field in `lib/ai/auto.ts`. Anything malformed makes the decision unusable, which leads to "Auto is unavailable" and no model is used.
- Access: `RESOLTY_AUTO_MODE`. Unset means off.
  - `founders`: only verified founders (allowlisted email, plus MFA when required).
  - `internal`: every member of a non-production deployment. It is refused when `VERCEL_ENV=production`.
  - The check runs server-side in the chat route, the layout and the settings page.
- Auto settings fail closed: if the preferences or ceiling can't be read, Auto is refused rather than risking an excluded model.
- Manual mode is unchanged: same code path, same 4,096 affordable floor, same tests.

## 3. Database (apply in this order; not applied)

1. `resolty-router/sql/auto_routing.sql`: the Router's durable route ledger (`resolty_gateway.route_decisions`, `public.resolty_gateway_route`). Without it the Router routes CPU-only and decisions aren't durable.
   - Rollback: `drop function public.resolty_gateway_route(text, jsonb); drop table resolty_gateway.route_decisions;`
2. `resolty/supabase/migrations/20261220090000_auto_mode.sql`:
   - `auto_model_preferences`: own-row select RLS, writes only through `set_auto_preferences`.
   - `workspaces.auto_cost_ceiling_microueur`, set through `set_workspace_auto_ceiling` by the owner or an admin.
   - `auto_routing_decisions`: RLS on, no client grants. Written and read by the server only; the founder page reads it with the service role after `requireFounder()`.
   - Rollback statements are at the top of the file.
   - Routing mode persistence uses the existing `usage_events.selection_mode`, `routing_reason` and `task_category` columns.

## 4. Configuration for founder testing

- Router: `AUTO_ALLOW_PROVISIONAL_PROFILES=true` in the environment founders use. Otherwise provisional requests get 403, which the App reports as "Auto is unavailable".
- App: `RESOLTY_AUTO_MODE=founders`. `FOUNDER_ADMIN_EMAILS` is already set. Optionally set `AUTO_SAVINGS_BASELINE_MODEL`.
- Apply the two migrations above, then deploy the Router first and the App second.
- The classifier (Haiku first, Luna when Anthropic isn't allowed) is paid by Resolty and capped by `AUTO_CLASSIFIER_DAILY_USD` (1.00) and `AUTO_CLASSIFIER_RPM` (120).

## 5. Test results

| Check | Result |
|---|---|
| Router `pytest` | 260 passed |
| App unit tests | 84 passed (7 new Auto tests) |
| App chat integration (real route, mocked boundaries) | 88 passed (8 new Auto tests) |
| `tsc --noEmit`, `eslint`, `next build` | clean |

The new App tests cover:
- access gating: off by default, non-founders, `internal` refused in production;
- the route profile and exclusions, and that no prompt text is stored;
- replayed and stale decisions with excluded or unpermitted candidates;
- candidate fallback before a hold, with fresh quotes and a single hold;
- the 1,024-token floor for Auto, while manual keeps 4,096;
- the cost ceiling and insufficient budget, with permitted alternatives and no hold;
- a Router outage and a missing migration (no silent fallback);
- duplicates;
- explanations, the diagnostics aggregation and the request format.

Router regression (offline; no paid calls). Each cell is acceptable / under-provisioned / over-provisioned.

| Split | Hybrid (measured labels) | CPU-only (= degraded) | Anthropic disabled (Luna labels) |
|---|---|---|---|
| Validation (Phase 1.5) | 0.965 / 0.025 / 0.010 | 0.945 (degraded 0.935) | mis-scored with Haiku labels |
| Validation (policy 3) | 0.965 / 0.025 / 0.010 | 0.950 / 0.040 / 0.010 | 0.955 / 0.035 / 0.010 |
| Evaluation (policy 3) | 0.940 / 0.050 / 0.010 | 0.940 | 0.930 |
| Holdout (policy 3) | 0.985 / 0.005 / 0.010 | 0.975 | 0.980 |

- Holdout research is at 0.958 acceptable.
- The holdout was seen in Phase 1.5, so it is no longer an unbiased estimate. Phase 3 needs fresh data (§7).
- On the evaluation split, research remains the weakest category (0.80): it has few examples and its remaining misses are under-provisioning.

Performance: on the App side, routing runs in parallel with existing reads. The status line appears only after 900 ms. Real p50/p95 latency will come from founder traffic on `/internal/auto`; there are no production measurements yet.

## 6. Gemini 65,536-token thinking reservation

According to Google's official documentation, `max_output_tokens` is a hard cutoff that includes thinking tokens in the Interactions API. The `generateContent` reference the Router uses doesn't say whether `maxOutputTokens` covers thinking. `thinkingLevel` has no documented token maximum, and `thinkingBudget` is described as a target, not a cap. Thinking is billed as output. Because coverage of the maximum cost can't be proven from the docs, **the reservation is unchanged**. A short controlled paid test would settle it, if you approve one.

## 7. Limitations and risks

- Profiles are still provisional. Founder traffic is not an evaluation set, and quality judgments need a labelled sample.
- The Anthropic-disabled scenario is about 1 point below hybrid. Research under-provisioning remains the main error.
- Implicit-file and acknowledgement rules are lexical (en/es/ca). Other languages fall back to the classifier.
- The savings baseline is a list-price counterfactual on the same tokens. It ignores that a different model would write a different number of tokens.
- The Auto ceiling compares against the expected cost. The hold still uses the maximum cost, and member and workspace limits always apply.
- Message ratings tied to Auto replies don't exist yet, so quality per decision isn't measured in-app.

## 8. Phase 3 evaluation plan

1. Run founder testing for two weeks and review `/internal/auto` weekly: distributions, fallbacks, rejections, latency, and expected vs actual cost.
2. Collect a fresh, consented, labelled sample of real requests, at least 300 across en/es/ca and all five categories, and freeze it before any tuning. Report acceptable / under / over per category and per language.
3. Promote profiles from provisional to evaluated only where the sample supports it. Customer Auto stays off until that's done.
4. With approval, run a small paid test of the Gemini thinking cap (§6) and, if needed, a Haiku/Luna label refresh on the new sample.
5. Gate customer launch on: under-provisioning ≤ 2%, no candidate-pool violations, p95 routing under 1.5 s, and positive measured savings.
