# Resolty Gateway

Resolty's backend sends an authenticated chat request to the gateway. FastAPI validates the request, selects an allowlisted model, reserves space under the provider spending limit, and dispatches through a shared HTTPX client. The gateway uses OpenAI Responses for GPT-6.2 Sol and Astra, Anthropic Messages for Claude, Gemini GenerateContent for Gemini, and a shared Chat Completions adapter for compatible providers. Providers are configured server-side. The application retains its existing user, workspace, conversation, wallet, and model-selection flows.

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
| `POST /v1/chat/quote` | Authorize a paid chat request, with provider-counted input on GPT-6.2 Sol and Astra |
| `GET /v1/generation?id=gen-...` | Durable usage and reconciliation status by gateway generation ID |
| `GET /internal/providers` | Provider account and gateway spending data |
| `GET /internal/availability?refresh=true` | Cached provider/model diagnostics with optional non-inference refresh |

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

### Signed paid chat quotes

For paid chat, send the same chat JSON and `Idempotency-Key` to `POST /v1/chat/quote` before reserving funds. For Sol and Astra, the Gateway sends the same native model, messages, file bytes, image bytes, and truncation policy to OpenAI’s Responses input-token endpoint and to generation. The count includes formatting and prior turns in that payload. If OpenAI cannot count the request, quoting fails before inference. Other paid models use a conservative full-context ceiling at the highest applicable rates, with any separate reasoning allowance included. Quoting starts no generation and creates no ledger hold. [OpenAI token counting](https://developers.openai.com/api/docs/guides/token-counting)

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
| `X-Resolty-Budget-USD` | Optional available USD for preflight guidance | Exact decimal USD authorization at least as large as `max_cost_usd` |

Example `200` quote for nine mocked input tokens. The signature and timestamp shown here are illustrative.

```json
{
  "quote_id": "abcdef0123456789abcdef0123456789",
  "model": "openai/gpt-6.2-sol",
  "input_tokens": 9,
  "input_token_basis": "provider_count",
  "max_output_tokens": 2048,
  "max_cost_usd": "0.020525",
  "currency": "USD",
  "pricing_version": "2026-11-27",
  "expires_at": 1795780890,
  "payload_fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "quote": "1795780890.9.00000000000000000000000000000000abcdef0123456789abcdef0123456789.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

- Treat `input_tokens` as the input cap for this quote. Omitted `stream` defaults to `false`. Omit both output fields for the 1,024-token default, or supply either `max_tokens` or `max_completion_tokens` within the model's limit. Sol and Astra support 16 to 128,000, subject to their combined context limit. Other paid models report `input_token_basis: context_limit` and use their registry output caps. The Gateway forwards the quoted output limit as-is.
- Reserve `max_cost_usd` through the existing wallet. Use decimal arithmetic and round up at the wallet's currency conversion boundary. Amounts are JSON strings in USD. The budget header accepts finite nonnegative decimals with up to 24 fractional places, including exponent notation. Paid inference requires a positive budget.
- When a quote request includes available USD, `budget_preflight` says whether it fits, flags an estimate that would use at least 80% of that budget, and provides a conservative shortening estimate when the provider counted the input and shortening can cover the gap. It also suggests reducing output or selecting a lower-cost compatible model. The response is informational. Wallet reservation and dispatch authorization remain required.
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

### Documents and images

See each model's `architecture.input_modalities` in `/v1/models`. Sol, Astra, Claude Haiku, Claude Sonnet, and Gemini Flash support inline PDF and images. Mistral Small, Grok, Qwen Flash, Llama Scout, and GPT-4o mini also support image input. Sol and Astra require a quote for either attachment type. Chat requests allow one model per signed quote. Use native PDFs for documents and inline JPEG, PNG, GIF or WebP for images subject to the selected provider's format limits. The Resolty attachment picker sends PDF, PNG, JPEG, and WebP.

A user message can contain these `content` parts. Replace the illustrative base64 with the actual file bytes.

```json
[
  {"type":"text","text":"Compare the PDF with the screenshot."},
  {"type":"file","file":{"filename":"report.pdf","file_data":"data:application/pdf;base64,JVBERi0xLjc="}},
  {"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo=","detail":"auto"}}
]
```

`GATEWAY_MAX_BODY_BYTES` applies to the whole serialized JSON body and defaults to 2 MiB. Base64 adds roughly one third to the upload size. The host can impose a smaller cap. Vercel's default function payload limit is 4.5 MB. Set the Gateway limit within the host's configured ceiling and use smaller files if either limit is reached. [Vercel function limits](https://vercel.com/docs/functions/limitations)

The Gateway pins standard-tier OpenAI Responses with truncation disabled. For Sol and Astra, explicit 30-minute cache breakpoints mark substantial earlier text at user-message boundaries. It estimates eligibility from 4 KiB of text per segment and lets OpenAI enforce its token minimum. It marks up to four boundaries, keeps the current turn outside cache writes, and stops placing markers after earlier binary input. Quoting and dispatch use the same rendered input. Cache reads and writes settle through the existing usage buckets. [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) Provider model IDs are exposed as `provider_model` in completion responses and generation lookup. For Sol and Astra, an unexpected OpenAI model identity stops the stream or completion and leaves its usage pending. External file URLs, hosted tools and image generation are outside this chat endpoint.

### Resolty rollout

Release the database and Router before the app. The complete production checklist, including PowerShell and SQL verification, is under **Resolty Gateway → Production rollout** in the Resolty app repo’s `documentation.md`.

| Where | What to set or apply |
| --- | --- |
| Production Supabase | Keep the existing Router ledger. Use [`sql/supabase_ledger.sql`](sql/supabase_ledger.sql) for a fresh ledger. Apply `20261204120000_gateway_quoted_chat_attachments.sql` from the app repo after its earlier Gateway migrations. |
| Router Vercel Production | Set `GATEWAY_ENV=production`, `GATEWAY_API_TOKEN`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and `OPENAI_API_KEY`. Deploy the attachment-capable Router, then check authenticated `/v1/models` for `openai/gpt-6.2-sol` with `text`, `image`, and `pdf` inputs. |
| App Vercel Production | Set `APP_URL=https://app.resolty.com`, `RESOLTY_GATEWAY_URL=https://resoltyrouter.vercel.app`, `RESOLTY_GATEWAY_TOKEN` to the exact Router token, `RESOLTY_GATEWAY_MODEL_ALLOWLIST=openai/gpt-6.2-sol`, and `RESOLTY_GATEWAY_PRODUCTION_ENABLED=true`. Deploy the updated app. |

After the Sol smoke test, add the other provider keys on the Router, verify each model in `/v1/models`, and add its ID to the app’s comma-separated allowlist. Built-in paid models with a configured key are already enabled through the Router unless disabled explicitly. `GATEWAY_ENABLE_MODELS` is needed for registry entries that ship disabled. Free chat, web search, and image generation use the app's OpenRouter paths.

### Downloadable files

The app can request one file by setting `artifact_tool` on both the streaming quote and completion payload. The names are `generate_pdf`, `generate_docx`, `generate_xlsx`, `generate_pptx`, `generate_csv`, `generate_chart` (PNG bar chart), and `generate_text_file`. Discover the supported routes via `capabilities.document_generation` in the authenticated model catalog. Keep the requested model and set `stream: true`. The Router requires a signed paid quote and blocks fallback for this request. The app builds its final context and reserves against a 4,096-token output cap. Clients may use a different cap within the published model limit.

OpenAI Responses, Claude Messages, Gemini GenerateContent, Mistral, GroqCloud GPT-OSS, direct DeepSeek V4.1 Flash, and Alibaba Qwen translate the same tool schema to their native request and streaming formats. Claude Sonnet 5.5 needs automatic tool choice with strict arguments. The DeepSeek and Qwen document routes use non-thinking mode so the Router can choose the specific tool. Sol and Astra count the tool schema, choice, attachments and context in preflight. The other routes keep their full-context ceiling. The Router accepts at most one complete matching call and renders locally. It uses a single authorized inference call and assembles the file response itself. A future model continuation requires a separate quoted budget for the additional prompt and completion. [OpenAI token count API](https://developers.openai.com/api/reference/python/resources/responses/subresources/input_tokens/methods/count) · [Claude tool choice limits](https://platform.claude.com/docs/en/build-with-claude/thinking) · [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)

The existing SSE stream adds these server-only records. Each record includes the ordinary Gateway request ID.

| Record | Meaning |
| --- | --- |
| `artifact_progress` | `generating` while the model prepares arguments, then `rendering` while the Router builds the file |
| `artifact` | `{name, mime, size, base64}` for the validated file, emitted after provider usage |
| Error `artifact_generation_failed` | Rendering failed or the model produced invalid or incomplete arguments. Provider usage is still emitted when available. |

The authenticated app checks the bytes and MIME against the requested format. It uploads the file to the existing private `chat-attachments` bucket and atomically binds it to the assistant message when it settles the wallet. Apply app migration `20261207120000_chat_generated_artifacts.sql` before deploying the app. Storage, user, workspace, conversation, attachment visibility, and deletion remain app-owned. The browser receives attachment metadata and uses its authenticated download route, which issues a 60-second signed URL. Unbound drafts use the existing cleanup path. Router ledgers retain tool metadata and provider costs. File bytes and model arguments travel inside the authenticated Router-to-app stream and are kept out of the ledger and browser stream.

The renderer uses ReportLab (PDF), python-docx, openpyxl, python-pptx, Pillow (charts), and Python's standard CSV and text I/O. Formats have structured content limits and accept no code, macros, HTML templates, local paths, or remote assets. Office files are checked as Office archives, PNG is reopened and verified, and PDF output is checked for its starting and ending markers. Test fixtures also parse the PDFs. XLSX permits only simple numeric formulas on bounded local ranges. CSV and XLSX treat model-supplied expressions as text. Latin-script Unicode, headings, lists, tables, page breaks, PDF page numbers, styled spreadsheets and slides are supported. Embedded images and advanced layouts are outside this renderer. Renderers use memory buffers with a 64 KiB argument limit, a 1 MiB file limit, and an 8-second rendering deadline. Vercel lists a 500 MB uncompressed Python function bundle limit. The actual deployment bundle and provider smoke tests still need verification on a deployed build. [Vercel Python runtime](https://vercel.com/docs/functions/runtimes/python)

Use explicit file intent such as “Create a PDF of this outline” or “Export this as XLSX”. Auto considers funded, allowed Gateway models that advertise document generation. Manual selection stays fixed. The app refuses the request before inference when that model lacks support or its wallet quote exceeds the usable allowance. Existing web search, image routes, and attachment reading keep their own routing. Image editing and provider-specific image tools stay outside the document workflow.

## Provider routing and configuration audit

The app can call OpenRouter directly using its own `OPENROUTER_API_KEY` for routes outside the Gateway allowlist or unavailable through the app’s compatible Gateway catalog. Paid OpenRouter requests pin their approved endpoint in the existing quote before inference. In particular, the app catalog can route `qwen/qwen3.8-flash` to OpenRouter’s Alibaba US venue using this key. OpenRouter bills the app account on that path. The direct Qwen route instead requires Alibaba Model Studio’s Virginia workspace and key and is billed there. The repositories do not contain a Vercel AI Gateway client, endpoint, or OIDC credential lookup. Vercel exposes OIDC authentication to applications that call its AI Gateway, but deployment on Vercel alone does not send requests through that service. The actual live Qwen request still requires its usage record to determine which route ran. [Vercel AI Gateway authentication and BYOK](https://vercel.com/docs/ai-gateway/authentication-and-byok)

The local Router configuration was checked for credential presence only. Vercel’s dashboard required sign-in, so Production and Preview credential presence, authentication, and model access remain unverified. Put provider variables in **Router Vercel → Production** for production requests, and set them separately in **Router Vercel → Preview** when testing there. Never copy them into the frontend build. The app’s own OpenRouter key stays in the corresponding **app** environment. The currently allowlisted native identifiers and pricing links are in the registry.

| Inference and billing service | Router variable | Local presence | Billing and model-access requirements | Official credential source |
| --- | --- | --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | Yes | API project with billing and access to Responses, token counting, and Sol/Astra. ChatGPT subscriptions are separate. | [OpenAI project keys](https://platform.openai.com/api-keys) |
| Anthropic | `ANTHROPIC_API_KEY` | Yes | Claude API organization with funded usage and Haiku/Sonnet model access. | [Claude API keys](https://platform.claude.com/settings/keys) |
| Google Gemini | `GEMINI_API_KEY` | Yes | Gemini API project with billing and Gemini Flash access. | [Google AI Studio API keys](https://aistudio.google.com/apikey) |
| GroqCloud for GPT-OSS | `GROQ_API_KEY` | Yes | Paid plan for `openai/gpt-oss-20b`. Explicit approval and a compatible free plan for the free variant. Enable the paid model in the app allowlist. | [GroqCloud keys](https://console.groq.com/keys) |
| DeepSeek for V4.1 Flash | `DEEPSEEK_API_KEY` | Yes | Available balance and the `deepseek-flash` alias. Verify the UTC holiday calendar for off-peak cost reconciliation. | [DeepSeek API platform](https://platform.deepseek.com/api_keys) |
| DeepInfra for Meta Llama 4 Scout and DeepSeek V4 Flash | `DEEPINFRA_API_KEY` | No | Standard inference billing and access to the exact DeepInfra registry IDs. Model creator and billing provider are separate. | [DeepInfra API tokens](https://deepinfra.com/dash/api_keys) |
| Together AI for DeepSeek V4 Pro 0813 | `TOGETHER_API_KEY` | No | Available serverless credits and access to the pinned 0813 model. | [Together AI API keys](https://api.together.ai/settings/api-keys) |
| Mistral AI | `MISTRAL_API_KEY` | Yes | Active organization limits and access to `mistral-small-2603`. The current model card lists Small 4 and its Chat Completions endpoint. | [Mistral key setup](https://docs.mistral.ai/getting-started/quickstarts/studio/activate-and-generate-api-key) |
| Alibaba Model Studio for Qwen | `DASHSCOPE_API_KEY`, `DASHSCOPE_WORKSPACE_ID` | Key absent | Both values belong to the same US (Virginia) workspace. Check region-specific model access and billing. | [Model Studio key setup](https://www.alibabacloud.com/help/en/model-studio/get-api-key) |
| OpenRouter | `OPENROUTER_API_KEY` | Yes | App and Router paths have separate settings. Paid routes require sufficient credits and an approved endpoint. Router free routes require explicit approval. | [OpenRouter API keys](https://openrouter.ai/keys) |
| xAI for Grok | `XAI_API_KEY` | No | xAI billing and Grok model access. Separate from GroqCloud. | [xAI API console](https://console.x.ai/) |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` | Token absent | Workers AI permission and an approved free route within its quota. | [Cloudflare token setup](https://developers.cloudflare.com/fundamentals/api/get-started/create-token/) |
| NVIDIA hosted trial | `NVIDIA_API_KEY` | Yes | Registry trial route is restricted to development. | [NVIDIA hosted API](https://docs.api.nvidia.com/nim/reference/llm-apis) |

Local presence does not establish authentication or access for any row. Meta’s model weights are served by inference vendors. This Router uses DeepInfra for Llama Scout and retains the app’s OpenRouter venue. GroqCloud also documents Llama Scout, but the Router keeps the existing DeepInfra mapping and its verified prices. A GroqCloud key does not enable Grok. Current evidence does not establish why a specific production Groq, DeepSeek or Mistral request failed. Check the app allowlist and recorded route before interpreting a provider rejection. An unlisted model usually needs an app catalog or allowlist change. A listed model can still fail because of credentials, entitlements, provider limits or billing. [DeepInfra’s Meta model catalog](https://deepinfra.com/llama) · [GroqCloud models](https://console.groq.com/docs/models) · [Mistral Small 4](https://docs.mistral.ai/models/mistral-small-4-0-26-03)

Call `GET /internal/availability?refresh=true` with the server-side Router token. It performs concurrent, bounded, authenticated model-metadata reads for OpenAI, Claude, Gemini, Groq and Mistral, and a balance check for DeepSeek. Other upstreams stay `unverified` until observed inference or rejection. Metadata success means `metadata_accessible`. Only a completed inference with usable usage evidence marks a model `operational`. Missing credentials, disabled policy, retirement, auth rejection, model access, billing, rate limits and temporary outages have separate statuses. Results stay cached for two minutes per running instance. `GET /v1/models` reads that cache and does not probe providers. It exposes safe availability and capability metadata. The internal endpoint adds the evidence, timestamp, and credential-presence flag. Neither exposes key values.

For an actual Qwen or other receipt, look up its app request UUID in production `public.usage_events`. A `model_price_quote->>'service'` of `gateway` leads to `GET /v1/generation?id=…`. Read `requested_model`, `model_creator`, `provider_name`, `provider_model`, `fallback_used`, token counts, `artifact_tool`, `artifact_count`, `billing_status` and `total_cost` there. An OpenRouter app receipt uses its pinned `model_price_quote->>'endpoint'` and its own generation metadata. Use the app usage row for `customer_charge_microueur` and its stored FX. Recharge markup remains in the app’s recharge ledger. Router costs remain unmarked-up USD. An artifact count in the Router indicates rendered bytes. A linked app attachment is evidence of a stored download.

### Wallet flow

1. Select an allowlisted model using the application's existing logic. In a transaction, reserve workspace funds for an upper-bound USD authorization and record the exchange rate, the reserved amount, and the existing request UUID. Use the UUID as the gateway's idempotency key. For an authorized fallback list, reserve enough for whichever permitted route may be selected.
2. Send that UUID and the exact USD authorization from the server. For a signed quote, send the original serialized payload and quote with the reserved USD budget. Clients using legacy unquoted paid admission on other models can receive a lower output cap or a 402. The Gateway checks provider-level monthly caps atomically.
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
    "X-Resolty-Quote": quote.quote,
  },
  body: quotedRequestBody,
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
| DeepInfra | Set `DEEPINFRA_API_KEY` for DeepSeek V4 Flash and Llama 4 Scout. Uses standard processing without explicit cache retention. [DeepSeek V4 Flash](https://deepinfra.com/deepseek-ai/DeepSeek-V4-Flash) · [Llama 4 Scout](https://deepinfra.com/llama) |
| Together AI | Set `TOGETHER_API_KEY` for DeepSeek V4 Pro 0813. [Model and pricing](https://www.together.ai/models/deepseek-v4-pro-0813) |
| Alibaba Cloud Model Studio | Set `DASHSCOPE_API_KEY` and `DASHSCOPE_WORKSPACE_ID` for a US (Virginia) workspace. Qwen 3.8 Flash uses non-thinking chat and implicit caching. [Model and pricing](https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash) · [Endpoint regions](https://www.alibabacloud.com/help/en/model-studio/base-url) |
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

- [x] Mocked tests cover exact Sol and Astra attachment quotes, direct provider model IDs, signed paid budgets, streaming, missing usage, and duplicate recovery.
- [x] The app quotes final messages and attachments before it reserves funds. It sends the same serialized payload on dispatch and reconciles against the recorded service.
- [ ] Verify configured keys and model availability in the deployed Router catalog. In staging, send Sol text, a PDF and an image, then compare the reported provider model and actual cost with provider usage.
- [ ] Repeat staging checks for each paid chat model you enable. Confirm final token counts, budget settlement, and no retry after an ambiguous dispatch. This step requires real provider credentials and an approved billable smoke test.
