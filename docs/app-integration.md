# Resolty app integration

The Router owns the provider model, route, capabilities, USD pricing, authorized inference ceiling, and provider usage. The app owns workspace and user authorization, individual limits, the EUR wallet, FX, customer charges, attachment access, and receipts. Keep the Router URL and bearer token on the app server. Provider keys belong only to the Router, apart from credentials still required to reconcile historical app requests.

## Endpoints

| Request | Contract |
| --- | --- |
| `GET /health` | Public liveness response `{"status":"ok"}`. |
| `GET /v1/attachments/limits` | Authenticated Router chat JSON ceiling and the inline file allowance. |
| `GET /v1/contract` | Authenticated capability check. Returns `version: "resolty-router-v1"`, `manual_chat`, `processor_authorization_required`, `admission_seal` and `ledger_origin`: the canonical origin of `SUPABASE_URL`, or `null` without a ledger. The App refuses chat when `ledger_origin` is a different Supabase project. Verify these fields during cutover. |
| `GET /v1/models` | Authenticated `{object:"list",data:[...],unavailable:[...]}`. Use exact `data[].id`, `tier`, `architecture.input_modalities`, `capabilities`, `top_provider.max_completion_tokens`, `pricing`, and `availability`. `unavailable` names paid image routes pending a compatible direct integration. |
| `GET /internal/availability?refresh=true` | Backend-only operational diagnostics with bounded metadata probes, timestamps, and credential presence. `metadata_accessible` confirms a metadata request only. Free-route `free_price_status` is `unverified`, `verified_zero`, or `unavailable`. |
| `POST /v1/chat/quote` | Authenticated, no billable inference. Takes the final paid chat body, `Idempotency-Key` and `X-Resolty-Processor`. Returns the signed ceiling and optional diagnostics. |
| `POST /v1/chat/completions` | Authenticated JSON or event stream. Send the original body, request key, quoted budget, and `X-Resolty-Quote` for paid execution. |
| `GET /v1/generation?id=gen-…` | Authenticated `{data:{...}}` for recovery, reconciliation, and provider attribution. |
| `GET /v1/generation?request_key=…` | Same authenticated receipt, found by the exact original `Idempotency-Key` when the generation response header was lost. Supply one lookup parameter. |
| `POST /v1/admission/seal` | Authenticated, irreversible closure of one attempt before provider dispatch, when possible. Use during cancellation or reconciliation after the App has stopped retrying that attempt. Takes the original `Idempotency-Key` header and no body. |
| `GET /internal/providers` | Backend-only spend, pending authorization and available provider account metrics. |

Use `Authorization: Bearer <server-token>` for `/v1`. Internal endpoints use a dedicated `GATEWAY_OPS_TOKEN`. With strict processor authorization and no operations token, the internal endpoints return 401. The temporary legacy mode permits the original shared credential if no separate token is configured. The catalog's `pricing` fields are exact USD strings per token, with `pricing.request` in USD per request. Use the signed ceiling for a hold. For free models, require `tier: "free"`, check modalities, and exclude `free_price_status: "unavailable"`. The Router always verifies the zero-cost route at admission.

Receipt fields `execution_status`, `finish_reason`, `failure_code`, and `billing_status` represent distinct facts. An interrupted or failed completion may report `billing_status: "actual"` when authoritative provider usage was received. A missing receipt or pending billing status provides no justification for releasing a dispatched paid hold. See the [execution and reconciliation contract](chat-reliability.md#execution-and-billing-contract).

## Model selection and processor authorization

1. The user selects one model. The App checks workspace model permissions and processor policy for that model and sends it unchanged. There is no candidate ranking or fallback.
2. Before any content-bearing call, send the selected model's Router provider ID as `X-Resolty-Processor` on the final quote and on inference. Use one canonical lowercase App request UUID as `Idempotency-Key`. The Router binds the attempt to one provider in its durable ledger. A different provider on the same key returns `409 processor_conflict`. Strict authorization is the production default.
3. If the selected model cannot quote or exceeds the available allowance, the App reports the reason. Choosing another model starts a new attempt with a fresh UUID.

## Final body and paid quote

Build the final prompt once and reuse it for both requests. Include app system instructions, selected conversation history, attachments and one output limit. The supported roles are `system`, `developer`, `user`, and `assistant`, with leading instructions before the conversation. Send either `max_tokens` or `max_completion_tokens`. The default is 1,024. Choose streaming before quoting. For inline images and PDFs, use the [attachment schema](../README.md#documents-and-images) and filter by the catalog capabilities.

```json
{
  "model": "openai/gpt-6.2-astra",
  "messages": [{"role": "user", "content": "Hi"}],
  "max_tokens": 2048,
  "stream": true
}
```

Use the app request UUID as `Idempotency-Key`. Optionally send `X-Resolty-Budget-USD` with the smaller of the remaining workspace funds and individual allowance, converted at the app's locked FX rate. `X-Resolty-Expected-Output-Tokens` optionally provides an expected-output scenario within the output limit. A response for a mocked nine-token request includes the following fields. IDs, signature and expiry here are illustrative.

```json
{
  "model": "openai/gpt-6.2-astra",
  "currency": "USD",
  "input_tokens": 9,
  "input_token_basis": "provider_count",
  "estimated_output_tokens": 256,
  "estimated_cost_usd": "0.010312",
  "max_cost_usd": "0.0821",
  "max_output_tokens": 2048,
  "pricing_version": "<registry version>",
  "expires_at": 0,
  "payload_fingerprint": "<fingerprint>",
  "quote_id": "<quote id>",
  "quote": "<opaque signed quote>"
}
```

OpenAI Sol and Astra count the full native payload with the provider's non-inference input-token endpoint. The reservation includes the applicable conservative input and cache rate and full authorized output including reasoning. Routes without a verified input counter return `input_token_basis: "context_limit"` and use the registered upper bound. On these routes, a requested `estimated_cost_usd` is `null`. Gemini 3.8 Flash now sends the native request to Google’s `countTokens` before issuing a quote. If Google cannot count the request, the quote fails without a full-context fallback. Its signed ceiling still covers the registered worst-case reasoning output. Rates use USD per million tokens, with any per-request amount in USD. The estimate assumes the caller's expected output and uncached input. Reserve `max_cost_usd`.

OpenAI and Google counting can disclose the prepared instructions, history, prompt and media to that selected provider even if the quote later fails or the user never dispatches. Reflect this in workspace processor disclosures. The quote response adds `processor: {provider, content_forwarded}`. Operational logs record `provider_token_count` before the outbound attempt with the App UUID, provider and quote ID. The event proves an attempted transfer. The signed quote wire format and spending verification are preserved.

`budget_preflight` is returned when the budget header is included. Check `fits`, `consumes_most_of_budget`, `required_budget_percent` (string or `null` at zero funds), `maximum_affordable_output_tokens`, and `suggestions`. A non-null `estimated_input_tokens_to_remove` applies to the **entire counted input**, including history, instructions and attachments. Use conversation composition to explain where reduction is possible. Offer only metadata about compatible alternatives until another processor has been authorized. The App decides whether a failure is due to the workspace wallet, individual allowance or existing holds.

## Dispatch, recover and settle

1. Atomically reserve the quote ceiling in the EUR wallet with the existing FX, upward rounding and individual spending cap. Send the same body, `Idempotency-Key`, `X-Resolty-Processor`, `X-Resolty-Quote`, and `X-Resolty-Budget-USD` covering the quote. The quote normally expires after 90 seconds. Store the contract version and canonical request key with the reservation before any Router dispatch. Treat the App's `dispatched_at` as a transmission attempt, not Router admission.
2. Persist `X-Request-ID` as soon as available. `X-Resolty-Admission: admitted` acknowledges a durable Router receipt. If the HTTP headers are lost, poll the original request key. Receipts expose `admission_status: "admitted"`, `admitted_at` (Unix seconds), and the upstream dispatch marker. JSON replies have `choices` and `usage`. The SSE response sends `choices[].delta` and a final `choices: []` usage event, then `data: [DONE]`. An error can be an SSE frame after HTTP 200.
3. Use `usage.cost` or the generation's `data.total_cost` only when `billing_status: "actual"`. `cost_source` distinguishes provider-confirmed cost from a calculation at the recorded rates from provider usage. `calculated_cost`, `provider_reported_cost`, and `observed_cost` can be null or diverge. Keep the hold pending after an ambiguous failure or missing usage and reconcile the same generation. Release unused funds once on settlement. A definitive pre-dispatch failure can release the hold. Generation receipts also include the sanitized `failure_code`, `provider_http_status`, and whether upstream dispatch was attempted when recorded. `rejected` is the authoritative no-charge disposition for definitive rejections or requests that never reached upstream. A transport failure after a possible dispatch stays pending. On `409 duplicate_request`, read `X-Request-ID` and recover the original generation. A different payload or budget under the same admitted key returns `idempotency_conflict`. Do not dispatch elsewhere after an ambiguous result.
4. Free execution uses the same server authentication and idempotency key and a zero USD budget (or an omitted budget). It needs no paid quote or wallet hold, including for a workspace with zero credits. The Router selects only a verified zero-cost OpenRouter endpoint and disables provider fallback. `free_pricing_unverified`, free quota exhaustion, or a temporarily unavailable route can be surfaced as an availability result.


### Admission evidence and wallet reconciliation

| Router evidence | App action under the existing workspace lock |
| --- | --- |
| Lookup returns `404` or transport fails | Preserve the hold. A late request may still reach admission. |
| `accepted`, `upstream_dispatched: false` | Preserve while the attempt may proceed. If the attempt is being abandoned, request a seal. A read of `false` can race dispatch. |
| `POST /v1/admission/seal` returns `sealed_no_admission` or `sealed_before_dispatch` | The Router permanently prevented this request key from starting upstream. Release once using the existing wallet transaction. A sealed attempt requires a new key to retry. |
| Seal returns `receipt_exists` | Recover `data.id` using either lookup. The seal provides no no-charge evidence. |
| `billing_status: "rejected"` | Release once. Includes definitive no-charge provider rejection, confirmed connection failure before sending, or a pre-dispatch cancellation. |
| `billing_status: "actual"` | Settle the durable exact USD cost once with the stored FX, including partially failed or interrupted runs. Release the unused amount. Artifact metering may become durable while rendering is still running. |
| Running, interrupted, pending, or unknown usage with a dispatch marker | Keep the hold pending. Poll and escalate aging rows using the App reservation timestamp and Router `admitted_at`, provider IDs, and quote ID. |

Call the seal endpoint only after the App verifies workspace ownership and decides to abandon that exact attempt. It can safely be retried if the response is lost. For historical requests, use it only if the exact original key and the shared durable ledger are known. Do not reconstruct a differently formatted UUID or reuse a key on a different deployment/database. Older admitted records lack the guarded dispatch transition. A seal returns `receipt_exists` for them. The API does not expose workspace ownership because the trusted App owns that check and the ledger contains no workspace identifier. A hard platform kill after the dispatch marker may still need provider/operator evidence, even where no upstream call was ultimately recorded. No timeout alone authorizes release.

## Native web search

Models whose catalog entry has `capabilities.web_search: true` search with their provider's own tool when the reply needs it (below). Within the allowance the model decides whether to search. There is no other search provider:

| Provider | Tool | Searches billed |
| --- | --- | --- |
| OpenAI Responses | `web_search`, `max_tool_calls` = allowance | Each `web_search_call` that did not fail, $10 per 1,000 |
| Anthropic Messages | `web_search_20250305`, `max_uses` = allowance | `usage.server_tool_use.web_search_requests`, $10 per 1,000 |
| Gemini | `google_search` grounding | Each distinct non-empty `webSearchQueries` entry, $14 per 1,000 (charged at list price, without the free monthly allowance) |
| DeepSeek V4.1 Flash | `deepseek_web_search` | No search fee since 2026-11-18; results are billed as tokens |

Other models, including DeepSeek V4 Pro, have no internet access.

The reply's task sizes the allowance, never the wallet. `X-Resolty-Search` says what the reply needs: `none`, `detect` (the default: search only when the message asks for the web, live data, recent facts or research), `optional` or `required` (3 searches), or `deep` (6). A message asking for research with sources gets 6 in `detect` too. `X-Resolty-Max-Searches` can lower the allowance (0 turns search off) but never raises it. OpenAI and Anthropic cap searches natively. Gemini and the Model Studio models cannot, so when they search, their ceiling reserves the maximum of 10. When the allowance does not fit `X-Resolty-Budget-USD`, it is lowered to what fits, and the request is sent without search tools when even one search does not fit. Each search reserves its fee plus result input tokens that every later step of the provider's search loop re-reads (`search.input_bound`). Gemini grounds in one pass. The allowance is signed in the quote token, and `web_search` in the quote response reports `max_searches` and `input_token_bound`. An Anthropic turn paused for a long search resumes only with searches left from the allowance and only while its worst case still fits the ceiling.

Settlement uses actual usage plus the searches billed. A reply that costs more than its ceiling (for example usage outside the bound on a provider that cannot cap it) settles at once as `actual` with `total_cost` equal to the ceiling, `cost_source: "ceiling"`, `ceiling_exceeded: true` and the provider's real cost in `observed_cost`. The customer never pays more than the exposure they were admitted with; Resolty absorbs the difference, and provider spend caps count the real cost.

Streaming sends `{"research": {"status": "searching", "citations": []}}` when the first search starts. The final usage frame and the generation receipt carry `research` with `status` (`verified` or `unverified`) and `citations` (`id`, `url`, `title`, `published_date`, optional `location` in reply code points). The receipt also carries `search_requests`, `search_cost_usd` and `model_cost_usd`. Gemini replies also include `search_suggestions`: Google's Search Suggestions HTML. The App must show it unmodified with the grounded reply, and only to the user who asked.

## File creation

Models whose catalog entry has `capabilities.document_generation: true` (GPT and Claude) can create files in their provider's own sandbox when the reply asks for a file:

| Provider | Request | Created files | Sandbox fee |
| --- | --- | --- | --- |
| OpenAI Responses | `code_interpreter` with an auto 1 GB container; shares `max_tool_calls` with search | `container_file_citation` annotations, downloaded from `/v1/containers/{id}/files/{file}/content` | $0.03 per container session |
| Anthropic Messages | `code_execution_20250825` with the Anthropic `pptx`, `xlsx`, `docx` and `pdf` skills | `file_id` entries in `bash_code_execution_tool_result` (files saved in `$OUTPUT_DIR`), downloaded from the Files API | $0.0042 per reply that runs code (the 5-minute minimum at $0.05 per hour, charged at list price without the monthly free hours) |

`X-Resolty-Files` says whether the reply needs a file: `none`, `detect` (the default: only when the message asks for a document, deck, spreadsheet or file) or `required`. Attached documents alone never enable it. The quote enables the sandbox only when the budget covers one session plus six code steps, each re-reading 4,000 result tokens (`generated_files.CODE_STEPS`, `CODE_RESULT_TOKENS`). A file reply may raise its output to `X-Resolty-File-Output-Tokens` (capped by the model) when that fits the budget; the quote's `max_output_tokens` then reports the raised limit and the App must send it. The flag is signed in the quote token and reported as `file_creation`.

After the provider stream ends, the Router saves the usage and copies up to three files of at most 1 MiB. Files are also copied when the stream fails or reaches its deadline after a file was created: Claude's file ids and GPT's container are recorded as soon as they appear, collection gets its own 30-second window, and the `artifact` frames then follow the error frame. When GPT does not cite a file, the Router lists the container and takes the files the model wrote under `/mnt/data` (never the user's uploads), deliverable formats first. If the App disconnects first, the provider copies are still deleted. Files are taken newest first, and a later file with the same name replaces the earlier version (a model that fixes its code and saves again), so the final version is kept even past the three-file limit and earlier versions are not counted in `files_skipped`. Unsupported files such as a helper script count in `files_skipped` only when no file was delivered. It accepts PDF, DOCX, XLSX, PPTX, CSV, PNG and TXT, checked by file signature. It then deletes the provider copies: the OpenAI container, or the Anthropic file. The stream sends `artifact_progress: "rendering"` while copying, `artifact` records `{name, mime, size, base64}` after the usage frame, and `files_skipped` when a created file could not be kept. The receipt carries `artifact_count`, `files_skipped`, `sandbox_sessions`, `sandbox_cost_usd` and `model_cost_usd`.

Retention: Anthropic code execution and Files API data are not eligible for zero data retention. Container data is kept up to 30 days, and created files until the Router deletes them. OpenAI discards a container after 20 idle minutes, and the Router deletes it right away.

## Image creation

Models whose catalog entry has `capabilities.image_generation: true` create images with their provider's image tool. Today these are the 15 OpenAI models, through the Responses API `image_generation` tool with `gpt-image-2.6-flare`, and the 7 Gemini models, through Google's image model (see [Google](#google)). Claude and DeepSeek models have no image tool. xAI and Qwen create images only with separate image models, which are not connected yet. A model is marked only when it has `image_generation` in its capabilities and verified `image_text_input`, `image_input` and `image_output` rates ($5, $8 and $30 per million tokens for `gpt-image-2.6-flare`, the same as the deprecated `gpt-image-2`), plus `image_text_output` for Google. The catalog also reports `capabilities.image_editing` and `pricing.image_input` and `pricing.image_output` per token.

The App turns image creation on for a message that asks for an image, or to change an attached one, with `"image_generation": true` in the chat body, sent identically to the quote and the dispatch. The quote then reserves only the image tool. It allows as many images as the budget covers, from one to three (`generated_images.MAX_IMAGES`), reported as `image_generation: {"max_images": n}`, and the number is signed in the quote token. A body whose flag does not match its quote is refused with `quote_mismatch`, and a model without the capability returns 400. Searches and the file sandbox are off in image mode.

The request sends `{"type": "image_generation", "model": "gpt-image-2.6-flare", "quality": "medium", "size": "auto", "output_format": "webp", "output_compression": 90, "partial_images": 0}` with `tool_choice: "auto"` and `max_tool_calls` equal to the allowance. The model decides whether to create an image, so a message the App misjudged is answered normally and costs only its tokens. Each image reserves 4,000 text input tokens, 8,000 image output tokens, and 8,000 image input tokens for each image attached to the request (an edit reads them). Every image call also adds 2,000 result tokens to the mainline model's input bound. These bounds are above OpenAI's published per-image prices, because OpenAI does not publish token counts for its image models. A reply that still costs more than its hold is held for reconciliation, as for every model.

Billing reads `tool_usage.image_gen` from the final response: text input tokens and image input tokens (which must add up to `input_tokens`) and image output tokens. These are priced at the model's image rates and added to the mainline model's ordinary usage. If an image was created but this usage is missing or inconsistent, the cost is unknown and the reply is not priced by estimate. A recorded response for one low-quality 1024×1024 image reported 24 text input and 196 image output tokens, $0.00600 at these rates.

Each finished `image_generation_call` is turned into a file as soon as its `response.output_item.done` event arrives, so an image survives a reply that is cut short afterwards. The stream sends `{"activity": {"state": "creating_image"}}` when a call starts. Images are sent as `artifact` records named `generated-image.webp`, `generated-image-2.webp` and `generated-image-3.webp` (`image/webp`, at most 1 MiB, checked as RIFF/WEBP), after the usage frame like other files. An invalid image, an image in another format or one past the limit counts in `files_skipped`. The receipt carries `images`, `image_cost_usd`, `model_cost_usd`, `artifact_count` and `files_skipped`. Requests use `store: false`, and the Router keeps no copy.

### Google

Gemini chat models cannot output images, so in image mode the Router sends the conversation to Google's image model Nano Banana 2 Lite, `gemini-3.1-flash-lite-image` (`generated_images.GOOGLE_MODEL`) on the same `streamGenerateContent` endpoint and key. The request is the documented minimum: only the latest user message with its text and images, and `generationConfig.responseModalities: ["TEXT", "IMAGE"]`. Earlier turns, PDFs and system text are left out, and the image size is Google's default (1K). The first production request with a fuller request (system text, `imageConfig`, `maxOutputTokens`, the whole conversation) was rejected with HTTP 400. A provider rejection logs a `provider_rejected` trace with the provider's error status and the request field paths it names, never its message. The prompt is still counted on the chat model. The response must name the image model. The whole reply is billed at the image model's rates, not the chat model's: `promptTokenCount` at `image_text_input` ($0.25), image tokens from `candidatesTokensDetails` (modality `IMAGE`) at `image_output` ($30), and the remaining output plus `thoughtsTokenCount` at `image_text_output` ($1.50), per million tokens. A 1K image is 1,120 tokens, about $0.034. If the reply has an image but the details report no image tokens, or the details do not add up, the cost is unknown and settles through reconciliation. The hold covers the counted prompt, 4,096 text tokens (the model's output limit) and 2,000 image tokens per allowed image.

Google returns PNG or JPEG `inlineData`. The Router converts each image to WebP with Pillow (quality 90, then 80 and 65 if needed to stay within 1 MiB; transparency kept) before sending it as an artifact. Thought images (`thought: true`) are drafts and are not delivered. This path follows Google's documented `generateContent` format and has not yet been checked against a live response.

## Activity records

While the model works before or between text, the stream carries `{"activity": {"state": ...}}` records, sent only when the state changes:

| State | Source |
| --- | --- |
| `thinking` | Reasoning in the provider stream: Claude thinking blocks, OpenAI reasoning items, Gemini thoughts, DeepSeek reasoning text |
| `creating_image` | An OpenAI image generation call starts (only when the quote reserved images) |
| `creating_file` | The model starts running sandbox code (only when the quote reserved the sandbox). `format` (`pptx`, `xlsx`, `docx`, `pdf`, `csv`, `txt`, `png`) appears once the code names the file it writes; a deck or report wins over the chart images it embeds |

Web search keeps its own `research` records. Text deltas end the current activity.

## Long turns and limits

The Router imposes no output or context limit of its own. Each request's `max_tokens` is checked against the model's published maximum output, and the prompt against its context window. Reasoning, search and code execution all count toward the requested output, so the App sizes `max_tokens` with room for them.

Anthropic pauses a long server tool loop (`stop_reason: "pause_turn"`, mapped to `provider_incomplete`). The Router resumes the same turn up to three times. It sends the paused content back unchanged with the same sandbox container, authorizes only the output not yet used, and adds up the usage of the calls into one receipt. The App sees a single reply: the pause's finish reason is withheld. If the turn cannot resume (less than 512 output tokens left, less than 20 seconds before the deadline, or three resumes already used), the Router keeps the partial reply and reports `finish_reason: "length"` (`execution_status: "truncated"`) instead of failing it.

`GATEWAY_TIMEOUT_SECONDS` (default 240) bounds a whole reply, including resumes and copying created files. Keep it below the App's own deadline (285 seconds) and the hosting platform's function limit (Vercel: 300 seconds).

## Attachment limits

The Router does not read documents. The App sends images and PDFs inline, unchanged, in the chat body to the selected provider, and only when `architecture.input_modalities` lists that type for the model. `GET /v1/attachments/limits` returns `chat_body_bytes` and `inline_raw_bytes_upper_bound`.

The chat JSON limit is configured by `GATEWAY_MAX_BODY_BYTES`; the reported inline raw byte upper bound is arithmetic, before prompt, JSON, data prefixes, and base64 padding. The App should measure the final serialized quote and dispatch body in UTF-8 against `chat_body_bytes`. The default 2 MiB limit gives an absolute 1.5 MiB raw upper bound before other fields. This is separate from the App's storage quota and provider context limits. Remote URLs, signed storage URLs, and private storage references remain unavailable.

## Structured failures

The error object is `{"error":{"code":402,"type":"budget_insufficient","message":"…"}}`, with the HTTP status represented numerically in `code`.

| Type | Handling |
| --- | --- |
| `budget_insufficient` | The USD authorization cannot cover the permitted payload. Fetch a new quote if the user changes the input or output. The app still handles its own workspace balance and individual spending errors. |
| `provider_billing_unavailable`, `provider_spending_limit` | Provider account funds/quota or Router provider cap. Preserve that distinction in the app. |
| `model_context_limit`, `capability_unsupported`, `model_not_found`, `model_deprecated`, `direct_integration_unavailable` | Resolve a compatible active model or adjust the payload before reserving. |
| `provider_credential_missing`, `provider_configuration_incomplete`, `provider_authentication_failed`, `provider_model_access_denied` | Escalate the specific credential, configuration, or entitlement issue to the operator. Backend `unauthorized` concerns the app-to-Router bearer token. |
| `provider_rate_limited`, `gateway_rate_limited`, `provider_temporarily_unavailable`, `free_pricing_unverified`, `quote_unavailable` | Surface the temporary issue and respect `Retry-After` when supplied. |
| `quote_required`, `quote_expired`, `quote_mismatch`, `quote_stale` | Re-quote before a new admission using the final body and request key. |
| `provider_timeout`, `provider_error` | Use the generation record to determine settlement. Preserve pending holds when the outcome is ambiguous. |
| `processor_not_authorized`, `processor_conflict` | Surface the selection/authorization failure. Keep the attempt bound to the existing provider. |
| `request_sealed`, `ledger_unavailable` | Recover the seal or receipt for the original key. A temporary ledger failure provides no financial disposition. |

## Accounting and cutover checklist

Use `public.usage_events.id` as the request correlation key and read the matching Router receipt by generation ID or `resolty_gateway.requests.request_key`. The App record holds workspace, user, customer charge, currency conversion and status. The Router receipt holds selected provider, provider request and generation IDs, quote ID, price revision, timestamps, normalized usage, cost and status. Keep existing wallet, recharge fees and FX. Phase 1 requires reapplying [`sql/supabase_ledger.sql`](../sql/supabase_ledger.sql) before deploying the Router. It adds server-only request controls and updates the existing RPC without removing older operations. No Router wallet or App-side SQL is shipped here. Reuse an existing App metadata field to mark adopted contract attempts if suitable.

Keep `GATEWAY_API_TOKEN`, `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` on the Router, and `RESOLTY_GATEWAY_URL` and `RESOLTY_GATEWAY_TOKEN` on the App server. Set `GATEWAY_OPS_TOKEN` for a separate operations client. `GATEWAY_SIGNING_KEY` separates quote/idempotency HMACs from the API bearer token. Read the [release and rotation runbook](phase-1-security.md) before introducing or changing it.

1. In a linked Preview, verify Router metadata and the paid and free catalog with the intended environment variables. Check a tiny Astra quote against the exact app request and locked FX.
2. Update the app route so paid explicit and Auto candidates come only from the Router. Keep the existing wallet and file handling. Route approved public research through the native contract above. The two paid image models still require compatible direct integrations before they can be enabled on this path.
3. Route free choices through the Router with zero authorization. Update catalog filtering, errors, admin receipts and the app's migration or operational allowlists. Preserve historical reconciliation for requests already dispatched through OpenRouter.
4. With authorized staging credentials and budget, check one completed request and one interrupted stream per enabled integration. Confirm the provider model, usage, actual wallet release, duplicate handling, and charges on the correct provider account. Keep unsupported routes unavailable during the cutover.
