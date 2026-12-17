# Auto Mode v1: Phase 3A report (deployment readiness and founder testing)

Date: 2026-12-17. Status: **ready for founder deployment to an isolated Preview. Nothing is pushed or deployed. No remote migrations were applied and no paid provider calls were made.** Customer access stays off.

| Repository | Branch | Phase 3A commits |
|---|---|---|
| Router | `codex/gemini-wallet-holds` | `cbdc654` (classifier privacy, timing breakdown), plus this report and screenshots |
| App | `codex/phase-1-processor-security` | `fa13bd0` (limit enforcement, grant, privacy, timings), `31d5a15` and `c06d057` (founder timing panels) |

Both branches fast-forward onto `origin/dev`.

Checks:
- Router: 262 tests pass.
- App: 87 unit and 91 integration tests pass. `tsc` and lint are clean, and the production build passes.
- Schema: on PGlite, all 51 App migrations apply, then both Router SQL files, and every SQL suite passes except one that already failed before this work (§2.4).
- Browser end to end: 43 of 45 checks pass. The 2 failures are colour-contrast findings in shared components that predate Auto (§3.3).

## 1. Issues found and resolved

| # | Issue | Severity | Fix |
|---|---|---|---|
| 1 | **The Auto limit didn't bound the maximum charge.** It was compared with the *expected* cost, so a reply expected at €0.01 could still hold and bill up to its worst case. | High (billing) | The limit is now the quote budget. The Router sizes output, searches, files and images to fit it, and the App refuses any quote whose hold (the maximum possible charge) is above it (422 `auto_cost_ceiling`). A database trigger refuses any Auto hold above the limit as a backstop. |
| 2 | **Settings → Auto would fail to load for every user.** `workspaces` is readable only through column grants, and the new `auto_cost_ceiling_microueur` column had none. | High (broken page) | `grant select (auto_cost_ceiling_microueur) on public.workspaces to authenticated`. Found by running the SQL suite on the real schema. |
| 3 | **A provider turned off for Auto could still classify the message.** The LLM classifier was chosen from workspace processors only. | High (privacy) | The classifier must be in the member's Auto pool: eligible, and neither the model nor its maker excluded. The App also removes excluded makers from `classifier_processors`. When nothing qualifies, Auto uses CPU labels only. |
| 4 | Routing waited for the whole project read (memory and search settings), not just the project row. | Medium (latency) | Routing now waits only for the project entry. The rest loads in parallel. |
| 5 | The previous Auto labels were read in a second sequential query. | Low (latency) | Both reads run in parallel, and labels are used only when they belong to that same usage event and it was an Auto reply. |
| 6 | "Routing time" mixed App reads and the Router round trip, and showed no breakdown. | Medium (observability) | Each decision stores App reads, the round trip, Router processing, CPU and LLM time. The founder page shows p50 and p95 of each, plus Auto vs manual preflight. |
| 7 | Decisions for new chats had no conversation. | Low (observability) | Decisions are recorded after `begin`, with the conversation id. |
| 8 | Unclassified decisions showed as "—" in the founder distributions. | Low (UX) | Labelled "Not classified". |

Kept as before (not issues): wallet behaviour, and the budget meter. Holds don't lower the percentage shown, because `workspace_chat_budget` uses settled spend only. Verified in SQL and in the browser: the 82% meter didn't move during held replies.

## 2. Billing verification

### 2.1 How the limit is enforced
1. **Budget.** For Auto, the quote budget is `min(available funds, workspace Auto limit)`, with workspace and member limits already included in available funds.
2. **Quote.** The Router's `max_cost_usd` covers:
   - input at the highest input rate;
   - output plus the thinking bound, at the output rate;
   - the request fee;
   - every search the budget allows;
   - the sandbox container (files);
   - images.
   When the full output doesn't fit, `budget_preflight` returns the largest affordable output and the App re-quotes with it.
3. **Admission (App).** `reserve = reserveUsdMicroueur(max_cost_usd, fx)`. If `reserve > limit`, the request is refused before any hold. A preflight that wrongly reports `fits: true` is still refused (tested).
4. **Admission (Router).** The stream is admitted with `X-Resolty-Budget-USD` equal to the quoted `max_cost_usd`. The Router never authorizes more than the quote.
5. **Database backstop.** The trigger `usage_events_auto_cost_ceiling` raises `auto_cost_ceiling` for any Auto row whose `reserved_microueur` exceeds the workspace limit, on insert or update. The App maps that to the same 422.
6. **Manual mode** ignores the Auto limit. Workspace and member limits still apply.

### 2.2 Regression tests (expected cost below the limit, maximum charge above it)
- **App integration**, "the Auto limit bounds the maximum possible charge…":
  - with a €0.05 limit, the budget header is `0.06` USD at the test exchange rate;
  - the first quote asks for 16,384 tokens, then the App re-quotes at 5,000;
  - the hold is ≤ 50,000 µ€;
  - a tighter limit returns 422 with no hold;
  - a lying `fits: true` preflight is refused;
  - manual mode is unaffected.
- **App integration:** when the database refuses an Auto hold above the limit, the App maps it to 422 `auto_cost_ceiling`.
- **SQL** (`supabase/tests/auto_mode.sql`):
  - an Auto hold of 60,000 over a 50,000 limit raises;
  - 40,000 passes;
  - a manual hold of 60,000 passes;
  - raising an existing Auto hold above the limit raises.
- **Browser** (§3), with a €0.002 limit and a thank-you note:
  - the quote of 32,768 output tokens had a maximum of $0.0164, so the App re-quoted at 4,236 tokens, with a maximum of $0.002142 against a budget of $0.0021422, and the reply ran;
  - with a €0.0003 limit, the Router returned `cost_ceiling` and no completion was sent.

### 2.3 Wallet and meter
- Wallet code is unchanged.
- The meter uses settled balance and spend (migration `20261213120000`). Holds are excluded, so a running reply doesn't lower the percentage until it settles.

### 2.4 Schema review
- **App migration** `20261220090000_auto_mode.sql`:
  - It is the latest migration and applies on top of every earlier one.
  - It is additive: a new column with its grant, two tables (RLS on, no client table grants), two security-definer RPCs, a trigger function and a trigger.
  - The trigger only acts on `selection_mode = 'auto'`, so the deployed App's manual writes are unaffected.
- **Router SQL** `sql/auto_routing.sql`:
  - It applies after `supabase_ledger.sql` on the full App schema.
  - Smoke test: `begin` → owner, `reserve` → allowed, `finish` → stored, `get` → the decision; a second `begin` with another fingerprint → conflict.
  - Only `service_role` can execute it.
- **Already failing:** `supabase/tests/workspace_stripe_credits.sql` fails on PGlite with or without the Auto migration. It's unrelated to Auto and still needs checking on real Postgres.

## 3. Privacy verification

### 3.1 What may reach an external classifier, and when
External classification happens only when **all** of these hold:
1. **The CPU classifier is unsure.** Its confidence is below threshold, or it predicts an error; this was 2.5% of validation requests.
2. **The ledger is durable.** The Router SQL has been applied. Without it, routing is CPU-only.
3. **A classifier model is allowed for this member.** Its processor is in the workspace's allowed processors with consent where needed; the App sends `classifier_processors` minus excluded makers. It is in the member's eligible pool, and neither it nor its maker is excluded.
4. **The daily cap and rate limit leave room.** `AUTO_CLASSIFIER_DAILY_USD` (1.00) and `AUTO_CLASSIFIER_RPM` (120), reserved in the ledger before the call.

What is sent (`auto/classifier.py`, `llm_content`):
- the current message: in full up to 4,000 characters, otherwise its first 3,000 and last 1,000;
- the kinds of attached files (for example "pdf, image"), **never their content or names**;
- the previous turn's labels (task, difficulty, search, output);
- the previous user message, up to 600 characters;
- fixed labelling instructions.

How it is sent:
- **Haiku 5.5** is the first choice, through the official Anthropic API, with thinking off and effort low.
- **GPT-6 Luna** is used when Anthropic isn't allowed, through the official OpenAI Responses API, with `store: false`.
- Both return JSON labels only. The deadline is the model's `timeout_ms` (Haiku 1.5 s, Luna 2.5 s), capped at 2.5 s. On failure, timeout or cap, Auto uses the CPU labels.

### 3.2 What is stored
- **Router:** `route_decisions.decision` holds labels, candidate ids, costs and reason codes. Logs (`auto_routed`) hold UUIDs and labels.
- **App:** `auto_routing_decisions` holds labels, ids, costs, timings and `reason_text`, which is generated from labels. **No message text, attachment content or excerpts** are stored.
- Browser check: the founder pages contained none of the test prompts.

### 3.3 Verified restrictions

| Restriction | Evidence |
|---|---|
| Workspace-disabled models are excluded from Auto | Settings shows them as "Turned off for you by the workspace". The Router receives only `eligible` |
| Processor consent | Makers without consent (DeepSeek, Qwen, Kimi, GLM) are shown disabled and can't be ticked (browser). The classifier is limited to consented processors (Router test) |
| Excluded models and makers | With Anthropic turned off in Settings, the next Auto reply used GPT-6 Luna (browser). The saved row matched what was unticked |
| Classifier respects exclusions | `test_a_provider_turned_off_for_auto_never_classifies_the_message`: excluding Anthropic or Haiku moves classification to Luna; excluding both makers gives `no_classifier` |
| Non-founders | No Auto in the picker. Settings → Auto shows the not-found page with no content (streamed as 200, like Billing and Members for non-owners). `/internal/auto` returns 404. `/api/chat` with `model: auto` returns 403 |
| Signed out | `/internal/auto` returns 404 and `/api/chat` returns 401 |

## 4. Browser end-to-end results

**Environment.** Everything runs locally and in isolation, with nothing outside the machine contacted:
- the **real Router** (fake keys, an outbound transport that refuses every call, an in-memory ledger), with routing done by the real Router;
- a proxy that mocks only quote and completion, with realistic SSE;
- a mock Supabase (Auth with ES256 JWKS, a PostgREST subset, RPCs);
- the production build of the App, from a separate worktree with test-only environment variables;
- headless Chrome driven by playwright-core, plus axe-core for WCAG A/AA checks.

| Area | Result |
|---|---|
| Auto selection and persistence | Auto is the first picker row. A reopened Auto chat stays in Auto. After a manual reply, the chat reopens on that model |
| Switching | Auto → manual (by search) → Auto works. Manual replies carry no `AUTO` tag |
| Reply identity and usage details | The model name, an `AUTO` tag and the maker are shown. Usage details say "Chosen by Auto · Coding · standard: the lowest-cost model that meets this level." |
| Follow-ups | "gràcies!! ara funciona" was routed as conversation, level 1 |
| Preferences | Turning off a maker and a model saves as expected. Restore defaults clears both. Unticking everything shows the empty state |
| Unavailable states | A Router outage shows "Auto is unavailable" with model alternatives, and nothing falls back silently |
| Classifier failure | The CPU classifier was unsure about one prompt and the LLM call was refused locally, so it fell back and the reply ran (the classifier shows as `fallback`) |
| Slow routing | The ASCII "Choosing a model…" status appears at 1.6 s and doesn't flicker on fast routes |
| Auto limit | The output is shortened to fit, or the request is refused with an explanation and model alternatives (§2.2) |
| Low balance | Explained, with no request sent |
| Duplicates | The same request id gives 200, then 409 |
| Cancellation | Stop returns the composer. The reply is recorded as cancelled and the hold released |
| Founder diagnostics | Totals, routing time, classifier cost, savings, distributions, timing breakdown, Auto vs manual first word, and per-decision inspection |
| Mobile (390 px) | The picker fits the viewport. Settings has no horizontal overflow |
| Keyboard | ArrowDown from search reaches Auto first, and Enter selects it |
| Accessibility | The chat with Auto selected has no axe violations |
| Console | Only the expected statuses from the injected failures (503, 422, 402, 409) |

**Not passing (already there before Auto).** axe reports colour contrast on the decorative `label-mono text-muted-foreground/70` labels: the Settings nav group labels, the `~/you/auto` path line and the founder nav "Founder" label. These are shared components from before Phase 2, used site-wide. They're left unchanged to avoid an unrelated redesign. Fixing them means raising that token's opacity everywhere.

**Covered by integration tests rather than the browser.** Attachments, generated files, images and native web search run the same code after routing as manual replies. They are covered by the App integration suite:
- files reach the model natively only when it can read them;
- oversized and Office files are refused before any hold;
- native web search streams progress and sources;
- generated images and files are saved and billed once.

On the Router side, attachments route to capable models and live-search requests require research evidence. A local `/v1/route` spot check gave:
- "What did the ECB decide…today?" → research, search required;
- the same with search off → no search;
- a PDF plus image → document analysis on a model that reads both;
- a Catalan image request → image output.

A real search or file run needs Preview, because those paths call providers.

### 4.1 Screenshots
All are in `docs/auto-mode-v1-phase3a-screenshots/`, with dark theme and mock data:
- `01-picker-auto-desktop.png`: Auto picker. `13-picker-mobile.png`: mobile picker.
- `02-auto-reply-identity.png`: reply identity. `15-reply-light.png`: light theme.
- `03-usage-details-auto.png`: usage details.
- `09-settings-auto.png`, `10-settings-empty-state.png` and `14-settings-mobile.png`: Settings → Auto.
- `11-founder-diagnostics.png`, `11b-founder-timing.png` and `12-founder-decision.png`: founder diagnostics.
- States:
  - `04-routing-status-slow.png`: slow routing;
  - `05-router-unavailable.png`: Router outage;
  - `06a-auto-limit-shortened.png` and `06b-auto-limit-refused.png`: Auto limit;
  - `07-low-balance.png`: low balance;
  - `08-cancelled.png`: cancellation.

### 4.2 UX findings (no change made)
- The limit refusal offers manual models "to send it anyway". Those aren't bounded by the Auto limit, which is by design (manual ignores it) and worth stating to founders.
- On mobile, the Auto description in the picker is truncated to one line.
- Settings → Auto lists up to 43 models, which is long but readable. Collapsing makers could come later.

## 5. Performance

| Measure | Result | Where |
|---|---|---|
| CPU classification (in process) | p50 0.63 ms, p95 1.59 ms, max 3.35 ms, over 500 validation, evaluation and holdout examples | Local, Python 3.13 |
| `/v1/route` over localhost HTTP | wall p50 4.0 ms, p95 5.3 ms. Router processing p50 2.9 ms, p95 4.2 ms, of which CPU p50 0.8 ms, p95 1.9 ms (300 requests) | Local Router |
| External classifier (Haiku 5.5) | p50 911 ms, p95 1,147 ms; it runs on about 2.5% of requests | Phase 1.5, real calls |
| App-side routing (browser runs) | App reads p50 2 ms, round trip p50 6 ms, total p50 8 ms. The p95 of 1.6 s is the injected delay | Local; mock DB |
| Added time to first word | Auto preflight p50 20 ms vs manual 14 ms: **+6 ms at p50** | Local; mock DB |

Removed sequential work: the project wait (§1 #4) and the previous-label read (§1 #5). Catalog reads were already shared per request, and no duplicate catalog request was found.

**Needs Preview.** Real network and database latency, measured from App to Router, App to Supabase, and Router to Supabase for the ledger. The founder page now shows these directly:
- the Routing time panel: App reads, round trip, Router processing, network, CPU and LLM;
- the Time to first word panel: Auto vs manual preflight and first word.

Target: Auto adds under 150 ms at p50 when the classifier isn't used. A request that uses the classifier adds about 1 s, bounded by its 1.5 s deadline.

## 6. Gemini output bound
**Kept: the Gemini reservation stays as it is.**

Findings from official Google documentation (no paid experiments):
- The AI Studio thinking guide (Interactions API) and the Vertex AI thinking guide say `max_output_tokens` "acts as a hard cutoff enforced by the infrastructure" and includes thinking tokens.
- The Gemini API and Vertex `GenerationConfig` reference for `maxOutputTokens`, which the Router's `generateContent` adapter uses, does not state this.
- `thinkingBudget` is a "soft limit". It is deprecated on Gemini 3+ and returns 400 on Gemini 4.
- `thinkingLevel` has no numeric cap.
- Thinking is billed as output.

Options:
- **(a)** Move the adapter to the Interactions API or Vertex, where the hard cap is documented.
- **(b)** Approve a small paid verification: a few dollars, comparing billed output with `maxOutputTokens` on Gemini 4 at a high thinking level.

Until one of those is done, the conservative reservation stays.

## 7. Founder deployment instructions
Deploy to an **isolated Preview first**. Production stays as it is until the Preview passes.

### 7.1 Order
1. **Supabase SQL**, run by you in the SQL editor in this order. Both are additive and safe for the currently deployed production App and Router.
   1. `resolty-router/sql/auto_routing.sql` (Router ledger: `resolty_gateway.route_decisions`, `public.resolty_gateway_route`). It requires `sql/supabase_ledger.sql`, which is already applied in production.
   2. `resolty/supabase/migrations/20261220090000_auto_mode.sql`.
   3. Verify:
      ```sql
      select to_regclass('public.auto_routing_decisions'), to_regclass('public.auto_model_preferences'), to_regclass('resolty_gateway.route_decisions');
      select has_column_privilege('authenticated', 'public.workspaces', 'auto_cost_ceiling_microueur', 'select');
      select tgname from pg_trigger where tgname = 'usage_events_auto_cost_ceiling';
      ```
      Expect three non-null names, `true`, and one row.
2. **Router Preview.** Push the Router branch to a non-production branch, for example `auto-preview`. Vercel builds a Preview deployment and production (`dev`) is untouched.
3. **App Preview.** Push the App branch to the same Preview branch name and point it at the Router Preview URL.
4. **Founder tests** on the App Preview URL (§7.4).
5. **Production**, after approval: push the Router to `dev`, then the App. Keep the App's `RESOLTY_AUTO_MODE=founders`.

### 7.2 Environment variables (Vercel, scoped to **Preview** only)

**Router (Preview).** Keep the existing provider keys, `GATEWAY_API_TOKEN`, `GATEWAY_OPS_TOKEN`, `GATEWAY_SIGNING_KEY`, `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`. Also set:

| Variable | Value | Why |
|---|---|---|
| `GATEWAY_ENV` | `production` | Same safety checks as production |
| `AUTO_ALLOW_PROVISIONAL_PROFILES` | `true` | Provisional profiles are off when `GATEWAY_ENV=production` unless set. Without it, Auto returns 403 ("Auto is unavailable") |
| `AUTO_CLASSIFIER_DAILY_USD` | `1.00` (default) | Daily cap on what Resolty pays for classification |
| `AUTO_CLASSIFIER_RPM` | `120` (default) | Classifier rate limit |
| `AUTO_CLASSIFIER_TIMEOUT_SECONDS` | `2.5` (default) | Cap on classifier deadlines |

**App (Preview).**

| Variable | Value | Why |
|---|---|---|
| `RESOLTY_GATEWAY_URL` | the Router Preview URL | Isolated Router |
| `RESOLTY_GATEWAY_TOKEN` / `RESOLTY_GATEWAY_OPS_TOKEN` | the Router Preview's tokens | Auth to the Router |
| `RESOLTY_AUTO_MODE` | `founders` | Auto only for verified founders. Leave it **unset in production** until you decide |
| `FOUNDER_ADMIN_EMAILS` | already set | Founder allowlist |
| `AUTO_SAVINGS_BASELINE_MODEL` | optional, default `anthropic/claude-sonnet-5.5` | Savings baseline |

Never use `internal` in a shared Preview: it gives Auto to every member of that deployment.

If Vercel Deployment Protection is on for the Router Preview, add a protection bypass for automation and send it from the App, or keep protection off for that project's previews. The App calls the Router server to server.

Preview and production share the same Supabase project. That's acceptable here because the migrations are additive and Auto rows are flagged `selection_mode = 'auto'`. Preview replies spend real credits from the founders' own workspace.

### 7.3 Founder authentication
- Sign in on the Preview URL with a founder email from `FOUNDER_ADMIN_EMAILS`. The email must be confirmed.
- Complete MFA when `/internal` asks for it.
- Auto then appears in the picker. A second, non-founder account must not see it.

### 7.4 Post-deploy verification on Preview
1. `GET <router>/v1/contract` returns 200 with the auth token.
2. Founder: Auto appears in the picker. A short message gets an `AUTO` reply, and usage details explain why.
3. `/internal/auto`:
   - the decision appears, with classifier `cpu` or `llm`;
   - in the Routing time panel, round trip p50 is under 150 ms;
   - the expected and actual costs are both shown.
4. Set an Auto limit of €0.01 in Settings → Auto. A long research prompt is then shortened or refused, and is never charged above €0.01. Then clear the limit.
5. Turn Anthropic off for Auto, send an ambiguous prompt, and check that the decision's classifier is not Haiku.
6. Non-founder: no Auto in the picker, `/internal/auto` returns 404, and `/api/chat` with `model: "auto"` returns 403.
7. One web-search prompt and one file request in Auto: sources are shown, and the file is saved and billed once.
8. Check `AUTO_CLASSIFIER_DAILY_USD` spend in the founder Classifier cost figure. It should be a few cents.

### 7.5 Rollback
- **Fastest:** unset `RESOLTY_AUTO_MODE` (App) and redeploy. Auto disappears, and manual chat is unaffected.
- **Router:** set `AUTO_ALLOW_PROVISIONAL_PROFILES=false`, or redeploy the previous Router build. Manual endpoints are unchanged.
- **Code:** redeploy the previous Vercel deployment for each project, or push the previous `dev` commit: App `fe53f74`, Router `a6b2656`.
- **SQL** (only if needed; nothing else depends on these objects):
  - App: the rollback lines at the top of `20261220090000_auto_mode.sql`, which drop the trigger, the functions, both tables and the column.
  - Router:
    ```sql
    drop function if exists public.resolty_gateway_route(text, jsonb);
    drop table if exists resolty_gateway.route_decisions;
    ```

## 8. Remaining risks
1. **Provisional profiles.** Model quality profiles come from public benchmarks, not Resolty's own evaluation. Phase 3B addresses this.
2. **Network and database latency are unmeasured.** Only local measurements exist. The Preview panels will show the real numbers.
3. **Gemini output bound.** It is enforced by reservation, not a documented provider cap (§6).
4. **Classifier on about 2.5% of requests** adds about 1 s and sends up to 4,000 + 600 characters to Anthropic or OpenAI (§3.1). Members can avoid that by turning a maker off.
5. **Shared Supabase** between Preview and production (§7.2).
6. **Contrast** in shared decorative labels (§4).
7. **Stripe SQL suite** fails on PGlite and needs checking on real Postgres (§2.4).
8. **The holdout accuracy of 0.985 isn't an unbiased estimate**, because it informed Phase 2 thresholds. Phase 3B needs a fresh set.

## 9. Phase 3B: evaluation methodology and budget

### 9.1 Methodology
- **Fresh set, written before any tuning.** It is never used to tune and is sealed until the run.
  - 300 requests from realistic workflows: Spanish and Catalan SMEs (invoices, client emails, opening hours, grants), marketing agencies (campaign copy, briefs, social calendars), accounting firms (VAT and IRPF questions, reconciliations, Excel), and software teams (debugging, reviews, SQL, migrations).
  - Spread across task, difficulty 1–4, live search, attachments (PDF, image, Excel) and file outputs, in Spanish, Catalan and English.
- **Arms per request:**
  1. Auto;
  2. the manual baseline a careful user would pick for that task (Sonnet 5.5 by default, Opus 5.5 for difficulty 4);
  3. a cheap manual baseline (Haiku 5.5 or GPT-6 Luna), to show what Auto saves and protects against.
- **Human review**, blind to the arm, on a 1–5 rubric with written criteria:
  - correctness and completeness;
  - research accuracy, source quality and recency;
  - for code: it runs and is right;
  - for data: the figures are correct;
  - generated documents: they open, the content is right, and the format is followed;
  - tone and language (Catalan and Spanish register).
  Pass threshold: Auto within 0.3 points of the careful baseline and never "unacceptable" where the baseline is acceptable.
- **Also recorded:**
  - routing suitability (the reviewer's minimum acceptable level vs Auto's level);
  - latency (time to first word, total);
  - real billed cost per arm;
  - savings against both baselines, classifier cost included.
- **Pilot first:** 40 requests (10 per segment) to validate the rubric, the reviewer agreement (two reviewers on 20 shared items) and the cost model before scaling to 300.

### 9.2 Cost estimate
Real calls at catalog prices. Assumptions per reply: about 3,000 input tokens, 1,500 output and up to 2,000 thinking; a quarter of requests are research with 3 searches at $0.01; 5% are images.

| Arm (per reply) | Estimate |
|---|---|
| Auto (mostly Haiku, Luna or Flash; some Sonnet or Opus tier) | about $0.015 |
| Careful manual baseline (Sonnet 5.5; Opus 5.5 for difficulty 4) | about $0.041 to $0.082 |
| Cheap baseline (Haiku 5.5 or GPT-6 Luna) | about $0.002 |
| Classifier (when used) | about $0.0003 |

| Run | Model calls | Searches and images | Estimate | Requested cap |
|---|---|---|---|---|
| **Pilot, 40 requests × 3 arms** | about $2.7 | about $1.2 | **about $4** | **$10** |
| Full, 300 requests × 3 arms | about $20 | about $9 | about $30 | $60 |

The caps leave room for long outputs and reruns. There is no LLM judge in the main scoring, because review is human. An optional LLM pre-screen would add about $5 to $10 for 300 requests.

Human time: the pilot is about 6 hours (40 × 3 outputs at about 3 minutes each, plus 20 double-reviewed); the full run is about 45 hours across reviewers.

---

**Stopping here for review.** Pushing, deploying, applying migrations, paid calls and enabling Auto for customers all wait for your approval.
