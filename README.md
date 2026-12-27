# Resolty Gateway

Resolty's backend sends an authenticated chat request to the gateway. FastAPI validates the request, selects an allowlisted model, reserves space under the provider spending limit, and dispatches through a shared HTTPX client. The gateway uses OpenAI Responses for every GPT model, Anthropic Messages for Claude, Gemini GenerateContent for Gemini, and a shared Chat Completions adapter for compatible providers. Providers are configured server-side. The application retains its existing user, workspace, conversation, wallet, and model-selection flows.

The gateway records usage in the existing Resolty Supabase project. The ledger stores request and provider IDs, an HMAC for duplicate detection, the applicable pricing snapshot, token counts, and cost metadata. It stores no prompts or output text. The wallet stays in the application and settles the raw USD inference cost. Its existing recharge markup stays in the recharge flow.

The Router serves direct paid inference through official provider APIs only. The App chat is manual-only: the user picks one model and the Router runs exactly that model. Auto selection and free OpenRouter routes were removed on 2026-12-12. Web search uses only each provider's native tool (see [native web search](docs/app-integration.md#native-web-search)). See the [app integration contract](docs/app-integration.md) and [provider audit](docs/provider-audit.md).

See the [chat reliability release notes](docs/chat-reliability.md) for request stages, receipt recovery, output limits, and artifact recovery.

## Run locally

Use Python 3.11 or later. Python 3.13 was used for the automated checks. In PowerShell, from the gateway directory, run these commands.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8001 --no-access-log
```

Port 8001 keeps 8000 free for a self-hosted Supabase gateway.

In development (`GATEWAY_ENV` unset or `development`), the Router reads `.env.development.local` and then `.env` from its own directory. The process environment wins over both, and `.env.development.local` wins over `.env`; an empty value there blanks one from `.env`. The files are never read in production, on Vercel, or with `GATEWAY_ENV_FILES=false`, and a file can't set `GATEWAY_ENV=production`. Both files are git-ignored. [`.env.example`](.env.example) lists the variables. Deployments set them in the secret manager.

Endpoints that can reach a paid provider or open a wallet hold (`/v1/chat/quote`, `/v1/chat/completions`, `/v1/memory/extract`, `/v1/context/summarize`, `/v1/route`) answer `403 paid_inference_disabled` in development unless `GATEWAY_ALLOW_PAID_INFERENCE=true`. Production requires it to be `true`. The catalog, contract and attachment limits never call inference; with `GATEWAY_CATALOG_PROBE_SECONDS=0` the catalog doesn't contact providers at all. `/v1/contract` reports `paid_inference` and `ledger_origin`.

Without Supabase configuration, development uses a single-process memory ledger that disappears on restart. Tests use HTTPX's mock transport and need no provider credentials; `tests/conftest.py` stops them reading local env files.

The [Phase 1 release runbook](docs/phase-1-security.md) covers the migration, processor authorization, operations credentials, and staging checks. The [App integration contract](docs/app-integration.md) describes model authorization and the wallet reconciliation evidence.

## API

| Route | Purpose |
| --- | --- |
| `GET /health` | Minimal liveness response for the deployment platform |
| `GET /v1/models` | Available allowlisted models with OpenRouter-style model, capability, limit, and pricing fields |
| `POST /v1/chat/completions` | JSON completion or Server-Sent Events |
| `POST /v1/chat/quote` | Authorize a paid chat request, with provider-counted input on GPT-6.2 Sol and Astra |
| `POST /v1/memory/extract` | Chat memory: the changes one exchange makes to the member's saved memories, with the exact cost |
| `GET /v1/generation?id=gen-...` | Durable usage and reconciliation status by gateway generation ID |
| `GET /internal/providers` | Provider account and gateway spending data |
| `GET /internal/availability?refresh=true` | Cached provider/model diagnostics with optional non-inference refresh |

Every route except liveness requires `Authorization: Bearer <GATEWAY_API_TOKEN>`. A quote may send `X-Resolty-Max-Searches` (0 to 10) to lower the web search allowance the budget would allow, or 0 to send no search tool; the quote seals the result. Anthropic (`max_uses`) and OpenAI (`max_tool_calls`, shared with file tools) enforce it exactly; Google Search grounding and DeepSeek search take no per-reply limit, so there it only turns search on or off. Send a stable `Idempotency-Key` for every inference. Paid calls also require `X-Resolty-Budget-USD` as a decimal string. The optional `X-Resolty-Fallback-Models` header lists explicitly authorized same-tier model IDs in priority order, separated by commas. The gateway considers alternatives when it can tell before dispatch that a candidate is unavailable. A provider rejection, timeout, or midstream error ends the attempt. The application decides whether to create and reserve a new request after reconciliation.

```bash
curl -N http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: local-example-001' \
  -H 'X-Resolty-Budget-USD: 0.025' \
  -d '{"model":"openai/gpt-6.2-sol","messages":[{"role":"user","content":"Explain server-sent events."}],"max_tokens":512,"stream":true}'
```

The example dispatches a billable OpenAI request when an OpenAI key is set. Set `stream:false` for JSON mode. The response header `X-Request-ID` matches the generated `id` in the response. Streaming sends text and provider-exposed reasoning as deltas, followed by a finish reason, a final usage event with `choices: []`, and `data: [DONE]`. A failure after HTTP headers sends an SSE error and, when the ledger is reachable, the available usage status before `[DONE]`. Clients should consume the stream through its terminal event and look up generation status after an interruption.

```bash
curl "http://127.0.0.1:8000/v1/generation?id=$GENERATION_ID" \
  -H "Authorization: Bearer $GATEWAY_API_TOKEN"
```

`POST /v1/context/summarize` takes `{"summary": "<previous summary>", "turns": [{"role": "user" | "assistant", "text", "model"?}]}` (a summary of up to 24,000 characters; 1 to 400 turns, 600,000 characters in all). It makes one non-streaming call to Claude Haiku 5.5 (`summary.MODEL`) with thinking off and `low` effort, up to 4,096 output tokens, and returns `{"model", "summary", "usage": {"input_tokens", "output_tokens", "cost_usd"}}`. The summary keeps instructions, decisions, corrections and exact details in the conversation's language; a refused or cut-off summary returns `summary: null` but still reports its cost. It requires the backend token and, when processor authorization is enforced, `X-Resolty-Processor: anthropic`. The App charges the cost to the workspace and keeps every original message.

A chat body may send `"prompt_cache": true` when the App expects the conversation to continue within five minutes. The flag is part of the quoted, signed payload. On Anthropic it marks the system prompt and the history before the newest message with `cache_control: {"type": "ephemeral"}` (5-minute TTL; prompts below the model's minimum are not cached and nothing fails); token counting is sent without the markers. Cache reads and 5-minute writes are billed at their own rates, and the quote already reserves every input token at the dearest write rate. Other providers never receive the flag: OpenAI's Responses caching is already explicit, and DeepSeek and Gemini cache prefixes automatically.

`POST /v1/memory/extract` takes `{"scopes": ["personal", "project"], "memories": [{"id", "scope", "text"}], "user", "reply"}` (at most 150 memories of up to 200 characters; the message is cut to 6,000 characters and the reply to 2,000). It makes one non-streaming call to Claude Haiku 5.5 (`memory.MODEL`, the cheapest capable model in the registry, $0.10 / $0.50 per million tokens) with thinking off, `low` effort and a JSON schema in `output_config.format`, and returns `{"model", "changes": [{"action": "add", "scope", "text"} | {"action": "update", "id", "text"} | {"action": "delete", "id"}], "usage": {"input_tokens", "output_tokens", "cost_usd"}}`. Only changes to memories that were sent, in the sent scopes, survive; a refused or cut-off reply returns no changes but still reports its cost. It requires the backend token and, when processor authorization is enforced, `X-Resolty-Processor: anthropic`. The App charges the cost to the workspace.

Chat usage contains `prompt_tokens`, `completion_tokens`, `total_tokens`, cached and reasoning details, `cost`, `calculated_cost`, `provider_reported_cost`, `cost_source`, `currency`, `pricing_version`, and `billing_status`. Generation uses OpenRouter-style names including `total_cost` and `native_tokens_prompt`. Cost fields are decimal strings or null, and can be below one microdollar. Optional token counts are null when the provider did not expose them.

## Wallet integration

### Signed paid chat quotes

For paid chat, send the same chat JSON and `Idempotency-Key` to `POST /v1/chat/quote` before reserving funds. For Sol and Astra, the Gateway sends the same native model, messages, file bytes, image bytes, and truncation policy to OpenAI’s Responses input-token endpoint and to generation. The count includes formatting and prior turns in that payload. If OpenAI cannot count the request, quoting fails before inference. DeepSeek has no counting endpoint, so a text-only DeepSeek request is bounded by its serialized messages' UTF-8 bytes plus template tokens (`input_token_basis: byte_bound`): its byte-level BPE tokenizer never makes more tokens than bytes, and the dispatch re-derives the same bound from the payload. A DeepSeek request with images or files, and other uncounted models, use a conservative full-context ceiling (`context_limit`) at the highest applicable rates, with any separate reasoning allowance included. Quoting starts no generation and creates no ledger hold. [OpenAI token counting](https://developers.openai.com/api/docs/guides/token-counting)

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

See each model's `architecture.input_modalities` in `/v1/models`. GPT, Claude and Gemini models read PDF and images. GPT models also read Word, Excel and PowerPoint (`office`), and GPT, Claude, Gemini and every Alibaba Cloud model read TXT, CSV and TSV (`text_file`, sent as the file's full text). Alibaba's DeepSeek V4.1 Flash, Qwen, Kimi and GLM models read images; DeepSeek V4 Pro reads text only. No Alibaba model reads PDF or Office files: Model Studio parses documents only for Qwen-Long, which runs in Beijing, and its Responses `input_file` needs a public URL and stops at 10 or 50 pages. Chat requests allow one model per signed quote.

Attachments arrive in one of two forms. The Resolty App sends a signed link to the file in its private `chat-attachments` Storage bucket: `{"type":"file","file":{"filename":"q3.xlsx","file_url":"<signed URL>","mime_type":"<type>"}}`. The Router (`attachments.py`) follows only signed links into that bucket of the project in `SUPABASE_URL`, downloads at most 5 files of 5 MB each, checks each file's bytes against its type, and replaces the reference with the inline part below before quoting and admission, so the quote, the fingerprint and the provider see the same inline data. `/v1/attachments/limits` reports `transport: "storage_url"`, `file_bytes` and `files`. Inline data parts remain accepted up to the body limit.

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

After the Sol smoke test, add the other provider keys on the Router, verify each model in `/v1/models`, and add its ID to the app’s comma-separated allowlist. Built-in paid models with a configured key are enabled unless disabled explicitly. Follow the [Phase 1 cutover checklist](docs/app-integration.md#accounting-and-cutover-checklist) to remove the app’s legacy OpenRouter routes and switch free inference to the Router.

### Downloadable files

GPT and Claude models create files in their provider's own sandbox: OpenAI Code Interpreter and Anthropic code execution with the built-in `pptx`, `xlsx`, `docx` and `pdf` skills. The model decides when a file helps; the App sends no flag. Gemini and DeepSeek models create no files. Gemini code execution returns only images, and DeepSeek has no sandbox. The catalog reports `capabilities.document_generation`. See [file creation](docs/app-integration.md#file-creation) for reservation, the stream records and retention.

### Images

The 15 GPT models create images with OpenAI's `image_generation` tool (`gpt-image-2.6-flare`) when the App sends `"image_generation": true` for a message that asks for an image. The model decides whether to use the tool. The quote reserves one to three images and offers no other tools. Each image is billed from the response's `tool_usage.image_gen` tokens at the image model's rates and delivered as a WebP file. The 7 Gemini models answer image requests with Google's image model (Nano Banana 2 Lite, `gemini-3.1-flash-lite-image`, 1K images), billed from its `usageMetadata` and converted from PNG or JPEG to WebP with Pillow. See [image creation](docs/app-integration.md#image-creation). Google lists no system instructions for that model, so it receives only the latest user message; when the App's system message carries project instructions (`<project_instructions>…</project_instructions>`), those alone go first in that message as text.

The Router does not read uploaded documents itself; each provider reads them natively. OpenAI's Responses API receives PDF, Office and text files as `input_file` with a matching extension. Gemini receives PDF and text as `inlineData` (TSV as `text/plain`); its `generateContent` reference does not list Office types, so Gemini models do not offer them. Claude receives PDF as a `document` block and text files as their text in the message, as Anthropic documents for CSV and text outside its Files API; Word and Excel would need its Files API and are not offered. DeepSeek V4.1 Flash receives images as inline `image_url` data and text files as their text in the message. PDF, Word, PowerPoint and Excel go through DeepSeek's Files API (`providers/deepseek_files.py`): when the reply is dispatched (never for a quote), the Router uploads them in parallel with a one-hour expiry, references their file IDs, and deletes them when the reply ends; a failed upload releases the hold and removes the other uploads. DeepSeek parses during the upload (at most 120 seconds). The customer pays the input tokens DeepSeek reports. DeepSeek's parsing fee for PDF, Word and PowerPoint ($0.225 per 1,000 pages) is billed at upload and reported on no request or file, so Resolty absorbs it; Excel uploads are not billed by DeepSeek.

## Provider routing and configuration audit

The App never calls a provider directly. All inference goes through this Router to the provider's official API. The App keeps an OpenRouter key only to look up historical receipts.

The local Router configuration was checked for credential presence only. Vercel’s dashboard required sign-in, so Production and Preview credential presence, authentication, and model access remain unverified. Put provider variables in **Router Vercel → Production** for production requests, and set them separately in **Router Vercel → Preview** when testing there. Never copy them into the frontend build. The app’s own OpenRouter key stays in the corresponding **app** environment. The currently allowlisted native identifiers and pricing links are in the registry.

| Inference and billing service | Router variable | Local presence | Billing and model-access requirements | Official credential source |
| --- | --- | --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | Yes | API project with billing and access to Responses, token counting, and Sol/Astra. ChatGPT subscriptions are separate. | [OpenAI project keys](https://platform.openai.com/api-keys) |
| Anthropic | `ANTHROPIC_API_KEY` | Yes | Claude API organization with funded usage and Haiku/Sonnet model access. | [Claude API keys](https://platform.claude.com/settings/keys) |
| Google Gemini | `GEMINI_API_KEY` | Yes | Gemini API project with billing and Gemini Flash access. | [Google AI Studio API keys](https://aistudio.google.com/apikey) |
| DeepSeek (direct) | `DEEPSEEK_API_KEY` | No | Not used: DeepSeek models are served by Alibaba Cloud Model Studio. The direct adapter remains for a return. | [DeepSeek API platform](https://platform.deepseek.com/api_keys) |
| Alibaba Model Studio for Qwen | `DASHSCOPE_API_KEY`, `DASHSCOPE_WORKSPACE_ID` | Key absent | Both values belong to one Germany (Frankfurt) workspace with the **Global** deployment scope (`ws-…` from the console). Keys and models are per region and cannot be used across regions. | [Model Studio key setup](https://www.alibabacloud.com/help/en/model-studio/get-api-key) |
| OpenRouter | `OPENROUTER_API_KEY` | Yes | Historical receipt lookup only. No inference uses it. | [OpenRouter API keys](https://openrouter.ai/keys) |
| Mistral AI | `MISTRAL_API_KEY` | Yes | A La Plateforme key from an organization with billing enabled and access to Mistral Large 4, Small 4 and Ministral 3 14B. Requests use standard capacity only. | [Mistral key setup](https://docs.mistral.ai/getting-started/quickstarts/studio/activate-and-generate-api-key) |
| xAI for Grok | `XAI_API_KEY` | No | xAI billing and Grok model access. Separate from GroqCloud. | [xAI API console](https://console.x.ai/) |

Local presence does not establish authentication or access for any row. A listed model can still fail because of credentials, entitlements, provider limits or billing.

Call `GET /internal/availability?refresh=true` with the server-side Router token. It performs concurrent, bounded, authenticated model-metadata reads for OpenAI, Claude and Gemini, and a model-list check for DeepSeek. Other upstreams stay `unverified` until observed inference or rejection. Metadata success means `metadata_accessible`. Only a completed inference with usable usage evidence marks a model `operational`. Missing credentials, disabled policy, retirement, auth rejection, model access, billing, rate limits and temporary outages have separate statuses. Results stay cached for two minutes per running instance. `GET /v1/models` runs the same cached checks, bounded by `GATEWAY_CATALOG_PROBE_SECONDS` (1.5 by default), so the App can hide models the key cannot reach. A check that does not finish in time leaves the model `unverified`. Only models this instance has never checked are waited for: once a check has expired, the catalog returns its last result at once and refreshes it in the background, so the App never waits on a refresh. The response also includes `names`, display names for retired models that old conversations still reference. It exposes safe availability and capability metadata. The internal endpoint adds the evidence, timestamp, and credential-presence flag. Neither exposes key values.

For an actual Qwen or other receipt, look up its app request UUID in production `public.usage_events`. A `model_price_quote->>'service'` of `gateway` leads to `GET /v1/generation?id=…`. Read `requested_model`, `model_creator`, `provider_name`, `provider_model`, `fallback_used`, token counts, `artifact_tool`, `artifact_count`, `billing_status` and `total_cost` there. An OpenRouter app receipt uses its pinned `model_price_quote->>'endpoint'` and its own generation metadata. Use the app usage row for `customer_charge_microueur` and its stored FX. Recharge markup remains in the app’s recharge ledger. Router costs remain unmarked-up USD. An artifact count in the Router indicates rendered bytes. A linked app attachment is evidence of a stored download.

### Wallet flow

1. Select an allowlisted model using the application's existing logic. In a transaction, reserve workspace funds for an upper-bound USD authorization and record the exchange rate, the reserved amount, and the existing request UUID. Use the UUID as the gateway's idempotency key. For an authorized fallback list, reserve enough for whichever permitted route may be selected.
2. Send that UUID and the exact USD authorization from the server. For a signed quote, send the original serialized payload and quote with the reserved USD budget. Clients using legacy unquoted paid admission on other models can receive a lower output cap or a 402. The Gateway checks provider-level monthly caps atomically.
3. Persist the gateway request ID from the header as soon as it arrives. Read final usage from the JSON response, the terminal usage event, or the generation endpoint. With `billing_status: actual`, use the existing settlement transaction to charge the exact cost at the stored exchange rate and release the unused hold. With `rejected`, release the hold. With `running` or `pending_reconciliation`, keep the hold until the application has enough evidence to settle or release it. Use the same wallet request UUID for concurrent or retried settlement.
   A reply settles as `actual` whenever its usage is complete and its exact cost fits the hold, even if it used more input, output or searches than quoted (logged as `usage_beyond_quote`); above the hold it stays pending. A reply that crosses a price window (an off-peak start or end) is billed at the cheaper end's rates. Only incomplete usage, an unverified price (such as an unconfirmed DeepSeek calendar or an unspecified cutover time) or a cost above the hold remains `pending_reconciliation`.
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
| OpenAI | Set `OPENAI_API_KEY`. Every GPT model uses the Responses API with input token counting. Explicit 30-minute cache breakpoints are sent only to models with published cache-write prices. Pro, deprecated and specialized models are not listed. [Responses API](https://developers.openai.com/api/reference/resources/responses), [pricing](https://developers.openai.com/api/docs/pricing), [deprecations](https://developers.openai.com/api/docs/deprecations) |
| Anthropic | Set `ANTHROPIC_API_KEY`. The Messages adapter merges system prompts and accounts for reported cache reads and writes. Quotes use the free token-counting endpoint plus a 2% margin (at least 64 tokens), because Anthropic documents the count as an estimate. Haiku 5.5 has long-context pricing. [Messages streaming](https://platform.claude.com/docs/en/build-with-claude/streaming), [pricing](https://platform.claude.com/docs/en/models/haiku-5-5/overview) |
| Gemini | Set `GEMINI_API_KEY` for a paid standard project. The native API exposes candidate and reasoning token counts separately. The registry includes the scheduled January 2027 price change and holds settlement during the cutover window because the published date has no time zone. Gemini 4 models stop being served on 2027-01-12, when Google starts billing implicit cache writes that the adapter does not meter yet. [GenerateContent](https://aistudio.google.com/api-reference/generate-content), [pricing](https://aistudio.google.com/docs/pricing#gemini-3.8-flash) |
| DeepSeek (direct, unused) | DeepSeek models route through Alibaba Cloud. The direct adapter, its Files API upload and the `DEEPSEEK_UTC_HOLIDAYS` / `DEEPSEEK_CALENDAR_THROUGH` calendar apply only if a model returns to `provider: "deepseek"`. [Chat API](https://api-docs.deepseek.com/api/create-chat-completion/), [pricing](https://api-docs.deepseek.com/quick_start/pricing/) |
| Mistral | Set `MISTRAL_API_KEY`. Mistral Large 4 (reasoning at `low`, its shortest depth), Mistral Small 4 (reasoning `none`) and Ministral 3 14B. Replies are not capped below the context window: each request's `max_tokens` is cut to the room its prompt leaves (byte bound for text, half the window with images). Thinking counts in the completion, inside `max_tokens`. Standard capacity only (`service_tier: standard_only`). No native web search. Not yet in Auto: the benchmark snapshot has no Mistral scores. [Chat API](https://docs.mistral.ai/api/endpoint/chat), [reasoning](https://docs.mistral.ai/inference/conversations/reasoning), [pricing](https://docs.mistral.ai/inference/pricing) |
| xAI | Disabled in the registry until a working key is available. Set `XAI_API_KEY` and add the model to `GATEWAY_ENABLE_MODELS`. The shared adapter uses the legacy Chat Completions API and reads exact provider cost ticks. [Chat API](https://docs.x.ai/developers/rest-api-reference/inference/chat-completions), [pricing](https://docs.x.ai/developers/pricing), [cost tracking](https://docs.x.ai/developers/cost-tracking) |
| Alibaba Cloud Model Studio | Frankfurt `https://{workspace}.eu-central-1.maas.aliyuncs.com/compatible-mode/v1`. The workspace uses the Global scope, so inference may run outside the EU (an EU-scope workspace would restrict it, but then only Qwen 3.8 Flash is available). Only models with verified EU-scope prices are enabled: Qwen 3.8 Flash ($0.15 input, $0.016 implicit cache hit, $0.47 output per 1M tokens, single tier to 1M; reasoning on with `thinking_budget` 32,768, which the quote reserves as output; images). Reasoning is not capped by `max_tokens`. No token counter exists, so text prompts reserve their UTF-8 byte bound. Web search is off: EU-scope search pricing and data residency are unpublished, and Qwen 3.8 searches only through the Responses API. Default retention is up to 30 days; zero data retention needs an application to Alibaba. The App also requires the workspace owner's explicit consent for this processor. Also served: Qwen 3.8 Max ($1.65 / $0.206 cache / $4.951), Qwen 3.7 Plus ($0.276 / $0.056 / $1.101; input capped at 256,000 tokens so only its first price tier applies), Kimi K3.1 Pro ($1.837 / $0.184 / $9.611), Kimi K3 ($2.827 / $0.283 / $14.133) and GLM-5.4 ($1.131 / $0.283 / $3.957), all with images and reasoning. Reasoning is capped with `max_completion_tokens` (reasoning plus answer) at the answer budget plus a 32,768-token thinking bound; Qwen also gets `thinking_budget`, Kimi `reasoning_effort: "high"`. GLM-5.4 documents no reasoning cap, so its whole 131,072-token output limit is reserved. Not offered: Qwen4 Max (cache price unpublished), DeepSeek V4.1 Flash (Beijing-time peak pricing, snapshot changes on 22 Dec 2026), DeepSeek V4 Pro (served directly; contradictory Alibaba snapshot prices), Qwen 3.5 Flash (no EU implicit-cache price), Qwen3-VL Plus (three price tiers), and older Kimi and GLM versions. DeepSeek V4.1 Flash (pinned to the `deepseek-v4.1-flash-1214` snapshot, which serves the Responses API in Frankfurt) is $0.283 / $0.006 / $1.131 at peak and $0.141 / $0.003 / $0.565 off-peak (22:00-08:00 Beijing time, 14:00-24:00 UTC, every day); a reply crossing 14:00 or 24:00 UTC is reconciled. DeepSeek V4 Pro is $1.65 / $0.138 / $3.301. Qwen 3.8 Flash at Global scope is $0.113 / $0.014 / $0.382.

Web search: for a quote with searches, DeepSeek V4.1 Flash, Qwen 3.8 Flash, Qwen 3.8 Max, Qwen 3.7 Plus, Kimi K3.1 Pro and Kimi K3 go to the workspace's Responses endpoint (`/compatible-mode/v1/responses`, `store: false`) with Model Studio's native `web_search` and `web_extractor` tools (`providers/alibaba.py`); without searches they keep Chat Completions. The model decides when to search. Thinking is on (the extractor needs it), `max_output_tokens` is the answer budget plus the thinking bound, and Qwen 3.8 thinks at `medium` effort, Kimi and DeepSeek at `high`. Searches cost $0.573411 per 1,000 at Global scope, billed from `tool_usage.web_search.num_requests` (searches Alibaba completed); the extractor and the pages it reads are billed only as input tokens (the tool itself is free for a limited time). Citations come from `web_search_call.action.sources`, which carry URLs only, no titles or text positions. Model Studio has no per-reply search limit, so a reply with more searches than its quote, or more input, is reconciled, not charged. DeepSeek V4 Pro (Responses only in Singapore and Beijing) and GLM-5.4 (not on the Responses list) have no search. `code_interpreter` (1214 snapshot, Kimi K3.1 Pro) is not offered: it returns logs only, no files. [Qwen 3.8 Flash](https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash) · [Regions](https://www.alibabacloud.com/help/en/model-studio/germany-frankfurt-global) · [Data retention](https://www.alibabacloud.com/help/en/model-studio/data-retention-policy) |

`GATEWAY_ENABLE_MODELS` and `GATEWAY_DISABLE_MODELS` override the registry's `enabled` flags. Free registry entries are blocked. `GATEWAY_FREE_PLAN_PROVIDERS` protects against running paid routes with keys configured for a free provider plan.

## Monitoring and deployment

`vercel.json` pins the functions to `dub1` (Dublin), next to the Supabase ledger in AWS `eu-west-1`, so each ledger RPC stays in-region. It overrides the region chosen in the Vercel project settings. [Vercel regions](https://vercel.com/docs/functions/configuring-functions/region)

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
