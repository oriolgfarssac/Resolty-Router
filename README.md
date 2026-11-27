# Resolty Gateway

Resolty's backend sends an authenticated chat request to the gateway. FastAPI validates the request, selects an allowlisted model, reserves space under the provider spending limit, and dispatches through a shared HTTPX client. The shared chat adapter covers eight providers. Anthropic Messages and Gemini GenerateContent have separate translations. Providers are configured server-side. The application retains its existing user, workspace, conversation, wallet, and model-selection flows.

The gateway records usage in the existing Resolty Supabase project. The ledger stores request and provider IDs, an HMAC for duplicate detection, the applicable pricing snapshot, token counts, and cost metadata. It stores no prompts or output text. The wallet stays in the application and settles the raw USD inference cost. Its existing recharge markup stays in the recharge flow.

## Run locally

Use Python 3.11 or later. Python 3.13 was used for the automated checks. In PowerShell, from the gateway directory, run these commands.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:GATEWAY_API_TOKEN = "local-test-gateway-token"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Install `requirements.txt` in the runtime environment. Set variables through the shell or deployment secret manager. [`.env.example`](.env.example) lists the variables. The application reads the process environment. Without Supabase configuration, development uses a single-process memory ledger that disappears on restart. Tests use HTTPX's mock transport and need no provider credentials.

## API

| Route | Purpose |
| --- | --- |
| `GET /health` | Minimal liveness response for the deployment platform |
| `GET /v1/models` | Available allowlisted models with OpenRouter-style model, capability, limit, and pricing fields |
| `POST /v1/chat/completions` | JSON completion or Server-Sent Events |
| `POST /v1/chat/quote` | Count and authorize the exact input for a plain-text GPT-6.2 Sol request |
| `GET /v1/generation?id=gen-...` | Durable usage and reconciliation status by gateway generation ID |
| `GET /internal/providers` | Provider account and gateway spending data |

Every route except liveness requires `Authorization: Bearer <GATEWAY_API_TOKEN>`. Send a stable `Idempotency-Key` for every inference. Paid calls also require `X-Resolty-Budget-USD` as a decimal string. The optional `X-Resolty-Fallback-Models` header lists explicitly authorized same-tier model IDs in priority order, separated by commas. The gateway considers alternatives when it can tell before dispatch that a candidate is unavailable. A provider rejection, timeout, or midstream error ends the attempt. The application decides whether to create and reserve a new request after reconciliation.

```bash
curl -N http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: local-example-001' \
  -H 'X-Resolty-Budget-USD: 0.025' \
  -d '{"model":"openai/gpt-4o-mini","messages":[{"role":"user","content":"Explain server-sent events."}],"max_tokens":512,"stream":true}'
```

The example dispatches a billable OpenAI request when an OpenAI key is set. Set `stream:false` for JSON mode. The response header `X-Request-ID` matches the generated `id` in the response. Streaming sends text and provider-exposed reasoning as deltas, followed by a finish reason, a final usage event with `choices: []`, and `data: [DONE]`. A failure after HTTP headers sends an SSE error and, when the ledger is reachable, the available usage status before `[DONE]`. Clients should consume the stream through its terminal event and look up generation status after an interruption.

```bash
curl "http://127.0.0.1:8000/v1/generation?id=$GENERATION_ID" \
  -H "Authorization: Bearer $GATEWAY_API_TOKEN"
```

Chat usage contains `prompt_tokens`, `completion_tokens`, `total_tokens`, cached and reasoning details, `cost`, `calculated_cost`, `provider_reported_cost`, `cost_source`, `currency`, `pricing_version`, and `billing_status`. Generation uses OpenRouter-style names including `total_cost` and `native_tokens_prompt`. Cost fields are decimal strings or null, and can be below one microdollar. Optional token counts are null when the provider did not expose them.

## Wallet integration

### Request-specific Sol quote

For plain-text `openai/gpt-6.2-sol`, send the same chat JSON and `Idempotency-Key` to `POST /v1/chat/quote` before reserving funds. The Gateway uses OpenAI's Responses input-token endpoint with the same model and message list it will send for generation. The count includes message formatting and all history in that list. The quote endpoint counts tokens without starting a generation or creating a ledger hold. If counting is unavailable, the request stops before inference. [OpenAI token counting](https://developers.openai.com/api/docs/guides/token-counting)

The OpenAI project key used for staging needs access to both Responses and its input-token count endpoint.

**Old vs. new hold.** For 2,048 output tokens, the old path reserved `(922000 × $10 + 2048 × $15) / 1000000 = $9.25072`. It applied the highest cache-write and output rates across the entire input capacity. The request-specific path uses the actual counted input to select the rate tier. At nine mocked input tokens, it reserves `(9 × $5 + 2048 × $10) / 1000000 = $0.020525`. Each input token is priced at the highest applicable ordinary, cached, or cache-write rate. The output cap includes billable reasoning. [OpenAI Sol pricing](https://developers.openai.com/api/docs/models/gpt-6.2-sol) · [Responses output limit](https://developers.openai.com/api/reference/resources/responses/methods/create)

#### Quote and dispatch example

Send this JSON to `POST /v1/chat/quote` and reuse it for `POST /v1/chat/completions`.

```json
{
  "model": "openai/gpt-6.2-sol",
  "messages": [{"role": "user", "content": "Hi"}],
  "stream": true,
  "max_tokens": 2048
}
```

| Header | Quote request | Completion request |
| --- | --- | --- |
| `Authorization` | `Bearer <GATEWAY_API_TOKEN>` | Same |
| `Content-Type` | `application/json` | Same |
| `Idempotency-Key` | The app's stable request UUID | Same UUID |
| `X-Resolty-Quote` | Omit | The opaque `quote` string from the response |
| `X-Resolty-Budget-USD` | Omit | Exact decimal USD authorization at least as large as `max_cost_usd` |

Example `200` quote for nine mocked input tokens. The signature and timestamp shown here are illustrative.

```json
{
  "quote_id": "abcdef0123456789abcdef0123456789",
  "model": "openai/gpt-6.2-sol",
  "input_tokens": 9,
  "max_output_tokens": 2048,
  "max_cost_usd": "0.020525",
  "currency": "USD",
  "pricing_version": "2026-11-27",
  "expires_at": 1795780890,
  "payload_fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "quote": "1795780890.9.00000000000000000000000000000000abcdef0123456789abcdef0123456789.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

- Treat `input_tokens` as the input cap for this quote. Omitted `stream` defaults to `false`. Omit both output fields for the 1,024-token default, or supply either `max_tokens` or `max_completion_tokens` in the supported range of 16 to 128,000. The gateway forwards the quoted cap as-is and checks the combined input and output against the model’s limits.
- Reserve `max_cost_usd` through the existing wallet. Use decimal arithmetic and round up at the wallet's currency conversion boundary. Amounts are JSON strings in USD. The budget header accepts finite nonnegative decimals with up to 24 fractional places, including exponent notation. Sol inference requires a positive budget.
- The quote expires when the gateway clock reaches `expires_at` (Unix seconds), issued with a 90-second lifetime. The signature binds the request key, unique quote ID, expiry, counted input, effective pricing revision and ceiling, and the complete normalized inference and provider payloads. Canonical JSON uses sorted object keys with array order and text preserved. Defaults and equivalent output-field aliases are normalized. Formatting differences in JSON source have no effect. The keyed payload fingerprint is for correlation; send back the signed `quote` itself. Production instances share the gateway secret. A quote issued before a quote format update must be refreshed for new inference.
- On `409 duplicate_request`, read `X-Request-ID` and call `GET /v1/generation?id=<id>`. A replay of the same normalized inference, budget, and request key recovers the original ID even after expiry. A payload or budget change under the same accepted key returns `idempotency_conflict`. Admission is atomic in the production ledger. The quote endpoint itself creates no generation.
- For streaming, read SSE choice deltas and the final usage chunk with `choices: []`, then `[DONE]`. For JSON responses read `usage`. Settle from exact `usage.cost` or generation `data.total_cost` only with `billing_status: "actual"`. Generation lookup includes the `quote_id` for correlation. The final cost comes from the provider-reported input, cache, and output counts at the recorded prices. Missing usage, incomplete billing dimensions, or a provider report outside the quoted limits keeps the hold pending. The gateway adds no markup.

Errors use `{"error":{"code":409,"type":"quote_expired","message":"The authorization quote has expired."}}`. The numeric `code` is the HTTP status.

| HTTP | Error type | Meaning |
| --- | --- | --- |
| 400 | `invalid_request`, `quote_required` | Unsupported payload or missing quote on completion |
| 401 | `unauthorized` | Gateway authentication failed |
| 402 | `budget_required`, `budget_insufficient` | Missing budget or budget below the quoted ceiling |
| 404 | `model_not_found`, `generation_not_found` | Unknown model or generation |
| 409 | `quote_mismatch`, `quote_expired`, `quote_stale` | Quote is invalid for new inference. Obtain a fresh quote |
| 409 | `duplicate_request`, `idempotency_conflict` | Accepted request replay or conflicting request-key reuse |
| 413 | `body_too_large` | Request body exceeds the gateway limit |
| 429 | `gateway_rate_limited`, `provider_rate_limited` | Request or provider limit reached |
| 503 | `quote_unavailable`, `model_unavailable`, `ledger_unavailable`, `provider_spending_limit` | Quote, model, or ledger unavailable, or spending cap reached |

The enforceable ceiling covers standard-tier Sol text inference at the verified registry prices. The gateway pins the service tier and disables truncation. Quoted requests support plain string messages and default sampling. Tools, images, alternate service tiers, and fallback providers cannot be included in a Sol quote. Account-specific charges and external billing changes are outside this contract. Input counting failures stop the request before inference.

The current Resolty rollout keeps the Sol quote route behind the app's staging-only text-model allowlist. Use the existing full-context admission path for the Gateway's other models and its legacy vision requests. Coordinate the Gateway and app updates with the staging allowlist empty, then re-enable Sol after both updates and the app's request-quote migration are ready.

### Wallet flow

1. Select an allowlisted model using the application's existing logic. In a transaction, reserve workspace funds for an upper-bound USD authorization and record the exchange rate, the reserved amount, and the existing request UUID. Use the UUID as the gateway's idempotency key. For an authorized fallback list, reserve enough for whichever permitted route may be selected.
2. Send that UUID and the exact USD authorization from the server. Use the request-specific quote for plain-text Sol. For the full-context path, the Gateway budgets against the documented maximum input, highest applicable rate, and output cap. It can lower the requested output limit and sends 402 when the budget cannot cover a response. The Gateway checks provider-level monthly caps atomically.
3. Persist the gateway request ID from the header as soon as it arrives. Read final usage from the JSON response, the terminal usage event, or the generation endpoint. With `billing_status: actual`, use the existing settlement transaction to charge the exact cost at the stored exchange rate and release the unused hold. With `rejected`, release the hold. With `running` or `pending_reconciliation`, keep the hold until the application has enough evidence to settle or release it. Use the same wallet request UUID for concurrent or retried settlement.
4. On a lost response, resend the same payload and headers with the same idempotency key. A 409 `duplicate_request` returns the original generation ID. The response content is ephemeral, so recovery uses generation metadata. A 409 `idempotency_conflict` indicates the same key was reused for different inference inputs or authorization. A stale running record becomes visible as pending after the request deadline and a short grace period.

A disconnect closes the upstream connection. A provider can still bill work that ran before cancellation. For OpenRouter, generation lookup queries the documented upstream generation API when a provider generation ID is known. Investigate unresolved direct-provider records with the provider request or generation ID and official reports, then settle through the existing Resolty wallet process. A cost higher than the authorization ceiling is held for review, with the observed amount available for reconciliation. Requests with missing or incomplete token accounting remain pending, including free model requests.

For a server-side integration, build the headers after the wallet reservation succeeds.

```ts
const response = await fetch(process.env.RESOLTY_GATEWAY_URL + "/v1/chat/completions", {
  method: "POST",
  cache: "no-store",
  headers: {
    Authorization: "Bearer " + process.env.RESOLTY_GATEWAY_TOKEN,
    "Content-Type": "application/json",
    "Idempotency-Key": requestId,
    "X-Resolty-Budget-USD": walletAuthorizationUsd,
    ...(solQuote ? { "X-Resolty-Quote": solQuote.quote } : {}),
  },
  body: JSON.stringify({ model, messages, stream: true, max_tokens: outputTokens }),
  signal,
});
const gatewayGenerationId = response.headers.get("X-Request-ID");
```

## Pricing and provider setup

The source and verification date for each model are in [`models.json`](models.json). Rates are USD per million tokens, with `request` expressed in USD per request when applicable. Update the JSON, bump the relevant pricing version, and restart the service to load a new registry. Money is calculated with Python `Decimal`. Pricing uses reported billable token buckets, including included image tokens, separate cache writes, and reasoning tokens where the provider bills them as output. xAI cost ticks and OpenRouter reported USD have their own fields and take precedence when complete. The gateway uses its configured standard service tier and excludes requests with extra unpriced dimensions.

| Provider | Setup and official reference |
| --- | --- |
| OpenAI | Set `OPENAI_API_KEY`. GPT-4o mini is retained for the requested compatibility example and retires on January 14, 2027. Use the existing Sol registry entry for a current option. [Chat API](https://developers.openai.com/api/reference/resources/chat), [model retirement](https://developers.openai.com/api/docs/deprecations) |
| Anthropic | Set `ANTHROPIC_API_KEY`. The Messages adapter merges system prompts and accounts for reported cache reads and writes. Haiku 5.5 has long-context pricing. [Messages streaming](https://platform.claude.com/docs/en/build-with-claude/streaming), [pricing](https://platform.claude.com/docs/en/models/haiku-5-5/overview) |
| Gemini | Set `GEMINI_API_KEY` for a paid standard project. The native API exposes candidate and reasoning token counts separately. The registry includes the scheduled January 2027 price change and holds settlement during the cutover window because the published date has no time zone. [GenerateContent](https://aistudio.google.com/api-reference/generate-content), [pricing](https://aistudio.google.com/docs/pricing#gemini-3.8-flash) |
| Mistral | Set `MISTRAL_API_KEY`. The gateway uses standard capacity and caps Mistral Small 4 output at 32,768 tokens. [Chat API](https://docs.mistral.ai/api/endpoint/chat), [pricing](https://docs.mistral.ai/inference/pricing) |
| DeepSeek | Set `DEEPSEEK_API_KEY`. For China public holidays supply the verified UTC dates and calendar coverage. Unconfirmed weekday peak windows and requests crossing rate boundaries remain pending. [Chat API](https://api-docs.deepseek.com/api/create-chat-completion/), [pricing](https://api-docs.deepseek.com/quick_start/pricing/) |
| xAI | Set `XAI_API_KEY`. The shared adapter uses the legacy Chat Completions API and reads exact provider cost ticks. [Chat API](https://docs.x.ai/developers/rest-api-reference/inference/chat-completions), [pricing](https://docs.x.ai/developers/pricing), [cost tracking](https://docs.x.ai/developers/cost-tracking) |
| Groq | Set `GROQ_API_KEY`. Choose the registry entry matching the account plan. [Chat API](https://console.groq.com/docs/api-reference), [model pricing](https://console.groq.com/docs/models), [free quotas](https://console.groq.com/docs/rate-limits) |
| Cloudflare Workers AI | Set `CLOUDFLARE_API_TOKEN` with Workers AI permission and `CLOUDFLARE_ACCOUNT_ID` for a Free-plan account before enabling the free route. Cloudflare enforces its shared daily neuron quota. [Chat API](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/), [quota and pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/) |
| NVIDIA NIM | Set `NVIDIA_API_KEY` and explicitly enable the trial entry for development. The hosted trial route is blocked in production. [Hosted API](https://docs.api.nvidia.com/nim/reference/llm-apis), [trial terms](https://assets.ngc.nvidia.com/products/api-catalog/legal/NVIDIA%20API%20Trial%20Terms%20of%20Service.pdf) |
| OpenRouter | Set `OPENROUTER_API_KEY`. Free entries must use explicit `:free` variants. For a paid route, add a registry entry with verified pricing and one approved endpoint. Configure the exact prices, confirm the endpoint's pricing dimensions, and set the provider max-price filter and privacy constraints through the server-owned configuration. [API](https://openrouter.ai/docs/api/reference/overview), [provider selection](https://learn.openrouter.ai/courses/control-routing/provider-selection), [free limits](https://openrouter.ai/docs/api-reference/limits) |

Free entries ship disabled. Use `GATEWAY_ENABLE_MODELS` to enable a reviewed entry, then list its exact ID in `GATEWAY_APPROVED_FREE_MODELS` for production. Before enabling, verify that Resolty's provider agreement, plan, model license, and data handling permit processing customer traffic. OpenRouter requires ZDR and disallows data collection. For Groq or Cloudflare free traffic, declare the verified free-plan account via `GATEWAY_FREE_PLAN_PROVIDERS`, for example `["groq","cloudflare"]`. This flag disables paid routes for those credentials. Keep the account on its Free plan and remove approval before a plan upgrade. OpenRouter request caps and Groq request caps are enforced locally and the upstream services continue to enforce organization-level token and quota limits. [Groq agreement](https://console.groq.com/docs/legal/services-agreement), [Groq data handling](https://console.groq.com/docs/your-data), [Workers AI data handling](https://developers.cloudflare.com/workers-ai/platform/data-usage/), [OpenRouter DPA](https://openrouter.ai/assets/data-processing-agreement.pdf)

## Monitoring and deployment

`GET /internal/providers` returns ledger spend and unresolved holds for the current UTC month. The monthly limits in `GATEWAY_MONTHLY_LIMITS_USD` apply to this gateway's admitted traffic only. Provider account metrics use official DeepSeek, OpenRouter, and xAI balance APIs, and OpenAI and Anthropic organization usage APIs when keys are configured. Rate-limit values come from the most recently observed response on the serving process. Providers without readable account data return null for unavailable fields. Set `GATEWAY_LOW_BALANCES_USD` and poll the internal endpoint from existing monitoring. It reports the low-balance state and logs the transition. Configure auto-recharges directly with the provider.

For a Railway staging service, apply [`sql/supabase_ledger.sql`](sql/supabase_ledger.sql) to the existing **staging** Supabase project using Resolty's migration workflow and configure its URL and service-role secret. The ledger uses a private schema and exposes its RPC to the Supabase service role only. Configure `GATEWAY_ENV=production`, a high-entropy token of at least 32 characters, and the approved provider keys. Set the start command to the following. [Railway FastAPI startup guidance](https://docs.railway.com/deployments/troubleshooting/no-start-command-could-be-found)

```bash
uvicorn main:app --host 0.0.0.0 --port $PORT --no-access-log
```

Set the healthcheck path to `/health` and verify authenticated generation and ledger access separately. Use Railway private networking for co-located services. For the intended `https://api.resolty.com` domain, configure TLS and restrict access to the Resolty backend at the network or authenticated proxy layer where supported. Preserve streaming through the proxy with buffering disabled and suitable timeout limits. Run the staging checklist before directing production traffic.

## Resolty compatibility checklist

The sibling Resolty repository was inspected. Its OpenRouter adapter in `lib/ai/openrouter.ts` currently streams from `/chat/completions`, discovers models with `/models`, obtains venue quotes from `/models/{model}/endpoints`, and reconciles via `/generation`. It reads `gen-...` IDs, model slugs, `choices[0].delta.content`, finish reasons, usage cache and reasoning details, and `usage.cost` or `data.total_cost`. The wallet converts provider USD to EUR using the request's stored exchange rate. The chat route already distinguishes auto from manual routing and holds funds before inference.

- [x] Mocked tests cover the gateway's four requested routes, JSON and SSE shapes, usage, errors, cancellation, idempotency, and the free-to-paid boundary.
- [x] Resolty's staging-only Sol path requests a Gateway quote for its final text context and retains OpenRouter pricing for the remaining app routes.
- [ ] In the gateway branch of `completionPayload`, send the wallet budget and stable ID as headers and omit the OpenRouter-specific `provider` object. The gateway accepts the existing usage option, empty transforms, and disabled web and compression plugins.
- [ ] Route plain text and verified inline image inputs through the gateway first. Keep OpenRouter handling for PDF parser plugins, web search and citations, image generation, and unregistered model IDs. Hosted tools and additional usage charges require a verified pricing and request translation path before gateway admission.
- [ ] Validate app parsing and native model IDs, compare upstream invoice data for each enabled paid model, and confirm free plans and privacy settings, including plan and quota exhaustion.
- [ ] On staging, exercise reserve/settle with concurrent requests, duplicate UUIDs across workers, a lost response, client disconnect, a provider rejection, slow or missing usage, and a gateway restart. Verify the existing Supabase and wallet transaction behavior before cutover.

The gateway is implemented as a runnable migration candidate. Live provider behavior, the hosted Supabase/PostgREST deployment, and the Resolty wallet cutover require staging validation. The gateway's request subset currently covers a single text completion, selected inline images, standard-tier pricing, and provider-reported reasoning where available.
