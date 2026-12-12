# Resolty app integration

The Router owns the provider model, route, capabilities, USD pricing, authorized inference ceiling, and provider usage. The app owns workspace and user authorization, individual limits, the EUR wallet, FX, customer charges, attachment access, and receipts. Keep the Router URL and bearer token on the app server. Provider keys belong only to the Router, apart from credentials still required to reconcile historical app requests.

## Endpoints

| Request | Contract |
| --- | --- |
| `GET /health` | Public liveness response `{"status":"ok"}`. |
| `GET /v1/attachments/limits` | Authenticated Router chat JSON ceiling, Office inspection limits, and spreadsheet analysis capabilities. |
| `POST /v1/attachments/inspect` | Authenticated, local extraction from one `.docx`, `.xlsx`, `.pptx`, or UTF-8 `.csv`. No model call or wallet charge. |
| `POST /v1/attachments/transform` | Authenticated local edits to a PDF, DOCX, PPTX, or XLSX copy, returned as a validated artifact. |
| `POST /v1/attachments/spreadsheet` | Load an authorized workbook or run declarative queries against a workset. No model call or wallet charge. |
| `DELETE /v1/attachments/spreadsheet` | Evict a workset matching an authorized workspace and attachment. |
| `GET /v1/contract` | Authenticated capability check. Returns `version: "resolty-router-v1"`, `candidate_estimates`, `processor_authorization_required`, and `admission_seal`. Verify these fields during cutover. |
| `GET /v1/models` | Authenticated `{object:"list",data:[...],unavailable:[...]}`. Use exact `data[].id`, `tier`, `architecture.input_modalities`, `capabilities`, `top_provider.max_completion_tokens`, `pricing`, and `availability`. `unavailable` names paid image routes pending a compatible direct integration. |
| `GET /internal/availability?refresh=true` | Backend-only operational diagnostics with bounded metadata probes, timestamps, and credential presence. `metadata_accessible` confirms a metadata request only. Free-route `free_price_status` is `unverified`, `verified_zero`, or `unavailable`. |
| `POST /v1/chat/estimate` | Authenticated, metadata-only candidate ranking. Makes zero outbound calls and cannot authorize spending. |
| `POST /v1/chat/quote` | Authenticated, no billable inference. Takes the final paid chat body, `Idempotency-Key` and `X-Resolty-Processor`. Returns the signed ceiling and optional diagnostics. |
| `POST /v1/chat/completions` | Authenticated JSON or event stream. Send the original body, request key, quoted budget, and `X-Resolty-Quote` for paid execution. |
| `GET /v1/generation?id=gen-…` | Authenticated `{data:{...}}` for recovery, reconciliation, and provider attribution. |
| `GET /v1/generation?request_key=…` | Same authenticated receipt, found by the exact original `Idempotency-Key` when the generation response header was lost. Supply one lookup parameter. |
| `POST /v1/admission/seal` | Authenticated, irreversible closure of one attempt before provider dispatch, when possible. Use during cancellation or reconciliation after the App has stopped retrying that attempt. Takes the original `Idempotency-Key` header and no body. |
| `GET /internal/providers` | Backend-only spend, pending authorization and available provider account metrics. |

Use `Authorization: Bearer <server-token>` for `/v1`. Internal endpoints use a dedicated `GATEWAY_OPS_TOKEN`. With strict processor authorization and no operations token, the internal endpoints return 401. The temporary legacy mode permits the original shared credential if no separate token is configured. The catalog's `pricing` fields are exact USD strings per token, with `pricing.request` in USD per request. Use the signed ceiling for a hold. For free models, require `tier: "free"`, check modalities, and exclude `free_price_status: "unavailable"`. The Router always verifies the zero-cost route at admission.

Receipt fields `execution_status`, `finish_reason`, `failure_code`, and `billing_status` represent distinct facts. An interrupted or failed completion may report `billing_status: "actual"` when authoritative provider usage was received. A missing receipt or pending billing status provides no justification for releasing a dispatched paid hold. See the [execution and reconciliation contract](chat-reliability.md#execution-and-billing-contract).

## Candidate ranking and processor authorization

1. Filter the catalog by workspace processor policy, capabilities, required tools and manual selection on the App server. For OpenRouter free traffic, check the additive `provider_route` field in the catalog or estimate. Authorize OpenRouter and its pinned upstream venue under the workspace policy. Send the exact venue in `X-Resolty-Provider-Route` as well as `X-Resolty-Processor: openrouter` on inference. Strict mode blocks routes that have no pinned venue. Include only candidates allowed for this request. A manual selection stays fixed.
2. Send numeric scenarios to `/v1/chat/estimate`. The accepted keys are `models` (1–32 exact catalog IDs), `input_tokens` and `max_output_tokens` (positive integers), and `modalities` (any of `text`, `image`, `pdf`). The response has `basis: "caller_token_scenario"`, `authorization: false`, `currency: "USD"`, and `data` entries with `model`, `provider`, `tier`, `availability`, `compatible`, and nullable `estimated_cost_usd`. Unknown or blocked model IDs are omitted. Cost uses the registered upper unit rates for the supplied numeric scenario. Token counts are caller estimates, so neither the cost nor the context check proves affordability. Free pricing is revalidated at inference. Restrict ranking to this metadata or equivalent catalog-based local calculations.
3. Before any content-bearing call, obtain authorization for the selected processor under the workspace and user policy. Send its Router provider ID as `X-Resolty-Processor` on final quoting and inference, including free inference. This server assertion relies on the App enforcing workspace authorization. Use one canonical lowercase App request UUID as `Idempotency-Key`. The Router binds an explicitly authorized attempt to one provider in its durable ledger. A different provider on the same key returns `409 processor_conflict`. Omit the fallback header. Strict authorization is the production default. Turning it off temporarily admits legacy callers without a processor assertion and their old content-flow behavior.
4. If the selected model cannot quote or fits outside the available allowance, offer metadata-only choices. A different processor needs a new, authorized attempt with a fresh UUID. Never send a final quote to multiple candidates or automatically move a disputed dispatch to a new attempt.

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

For file tools, send the same `artifact_tool` on the quote and streaming completion. `artifact_progress` reports `generating` then `rendering`. After usage, the Router sends `{name,mime,size,base64,source,embedded_visuals,missing_visuals}`. The app validates the file, stores it in the private attachment bucket and keeps `source` server-side for scoped revisions. Failed rendering can still incur the actual model cost. The Router uses the same inference result to render the file. See [the artifact workflow and release checks](artifact-and-routing-audit.md#api-contract-and-release-checks).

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

## Local Office inspection and attachment limits

After the App verifies workspace and attachment access, send `{ "format": "docx", "base64": "…" }` with standard base64 and no data URL prefix. Supported format values are `docx`, `xlsx`, `pptx`, and `csv`. The response is `{data:{format,items,truncated,trust:"untrusted_document_content"}}`. Items include paragraphs and table rows, spreadsheet coordinates and formula text, slide text and table rows, or CSV rows. The App must treat extracted data as untrusted document evidence and include only relevant excerpts in the normal selected-processor quote. Inspection does not contact a model or evaluate formulas. It does not modify the original or return a revised file.

Excel inspection also returns structural `workbook_summary` counts and a compact compatibility extract detached from the preview. It reports `workbook_status: "complete"` with `workbook_data` up to 160,000 bytes, or `"too_large"` with null data. Each nonempty row is `[row_number, cells_from_column_A]`. Each formula is `[expression, saved_value]`. Saved formula values are unverified and can be null. Use the [spreadsheet workset API](spreadsheet-analysis.md) for all spreadsheet chat and calculations. The `items` preview can be truncated independently.

The inspection endpoint accepts one file up to 1 MiB raw and returns up to 200 items and approximately 24,000 serialized characters. Word and PowerPoint keep their 256 ZIP member and 8 MiB declared expanded content limits. Excel inspection uses the spreadsheet archive safety checks and the inspection deadline. Return `413 body_too_large` for an oversized envelope, `422 invalid_office_file` for an invalid or unsupported file, and `503 inspection_timeout` when the bounded inspection wait is interrupted. PDF and image analysis still use existing compatible model paths.

The chat JSON limit is configured by `GATEWAY_MAX_BODY_BYTES`; the reported inline raw byte upper bound is arithmetic, before prompt, JSON, data prefixes, and base64 padding. The App should measure the final serialized quote and dispatch body in UTF-8 against `chat_body_bytes`. The default 2 MiB limit gives an absolute 1.5 MiB raw upper bound before other fields. This is separate from the App's storage quota and provider context limits. The Router accepts bytes only on inspection. Remote URLs, signed storage URLs, and private storage references remain unavailable.

The current App uses structured `view` evidence for PDF, Word, and PowerPoint, with provenance and explicit coverage. See the [document and App rollout contract](document-processing.md) for inspection, edits, and deployment.

## Native web research

The catalog exposes `research.mode` (`native` or `unavailable`), `research.shared` (currently `false`), and the native operation limits. `capabilities.web_search` is true only for an available catalog entry enabled in `GATEWAY_NATIVE_SEARCH_MODELS`. Supported IDs are `openai/gpt-6.2-sol`, `openai/gpt-6.2-astra`, `anthropic/claude-haiku-5.5`, and `anthropic/claude-sonnet-5.5`. For Auto, add `web_search: true` to `POST /v1/chat/estimate` with text modalities. Optionally add an integer `max_search_calls` within the advertised provider limit to estimates and the quoted research request. Calls default to one. Multi-search applies to text replies. Existing research artifacts keep the single-call limit. It still makes zero provider calls. Its search estimate includes the full conservatively bounded research ceiling. An optional `ranking_cost_usd` prices a common prompt, retrieval and output scenario including the tool fee. Use it only to rank compatible search routes. A usable budget and the signed quote still control admission. Older Routers may omit the ranking field. For manual mode, preserve the selected model and surface unavailable research if it has no enabled route. For shared research, send `shared_search: true` in candidate estimates and `research_mode: "shared"` alongside `web_search: true` in the quote and exact dispatch payload. Use `X-Resolty-Research-Processor: deepseek_search` with the separately authorized answer processor. The modes and maximum search costs are bound by the quote. The catalog advertises shared mode only with the configured provider and shared allowlist. On an adaptive native catalog, send `research_budget_usd` to estimate with no explicit call count, then ask for the quote using the chosen `planned_search_calls`. The user-facing approval is the monetary hold. Old clients retain their original one-call request behavior.

1. The App authorizes the answering processor and its native research feature under the workspace's data policy. Verify that only public, user-approved content is included. Set both `X-Resolty-Processor` and `X-Resolty-Research-Processor` to the same selected provider ID. Reuse the canonical App UUID as `Idempotency-Key`. Build a single user text message of at most 4,096 UTF-8 bytes with the public question and optional requested file format. For research this is the entire model-visible customer payload. Do not copy previous turns, workspace instructions, private file text or images into that message.
2. Send `web_search: true`, `stream: true`, and an output limit between 16 and 8,192. An optional `artifact_tool` may be `generate_pdf`, `generate_docx`, `generate_xlsx`, or `generate_pptx`. Quote this exact request and use `max_cost_usd` for one ordinary wallet hold with locked FX. The quote returns `input_token_basis: "search_context_bound"` and `research.max_search_calls` with `max_search_fee_usd` equal to $0.01 per authorized call. The search quote does not contact the provider. Send the original body, both authorization headers, signed quote and sufficient USD budget to `/v1/chat/completions`. There is no implicit provider fallback or continuation.
3. Streamed `research` objects report `searching` when the provider exposes a real search operation and `preparing_answer` when its search result arrives. Treat text deltas as provisional. The final `research` object has `status: "verified"` or `"unverified"`, `source_count`, `provider`, and `citations`. Each citation has a stable `id`, original `url`, nullable `title` and `published_date`, and `provider`. OpenAI may return a `location: {start,end}` range, indexed in Unicode code points in the answer text. A range can be absent, including on an artifact-only stream. Match saved metadata to the final assistant message and show clickable links from the citation array. Do not treat arbitrary URLs in model text as citations. Verification means the provider's citation matched its retrieved source, independent of whether the answer completed or whether each factual claim was checked.
4. On required research without verified sources, expect `search_unverified` in the SSE stream. Display an honest limitation. No research file is rendered in that case. When research succeeds, the existing artifact event carries a genuine file with a source list. PDF/Word use a Router-supplied source section, PowerPoint adds a references slide with linked names, and Excel adds a linked sources worksheet. Store the file through the existing private artifact path. Citation URLs and titles are untrusted metadata. The Router never follows them.
5. Usage and receipts add `search_requests`, `search_cost_usd`, `model_cost_usd`, and a separate research summary. The existing `cost`/`total_cost` is the combined amount and is authoritative only with `billing_status: "actual"`. Charge only the total, once. A missing component remains null, and an ambiguous outcome keeps the hold. Recover by generation ID or the original UUID. Receipt recovery preserves status, source count and metering. The Router does not persist raw queries, source excerpts, or citation URLs. Persist normalized citations in the existing App message record only when provider terms and workspace policy allow.

`research_processor_not_authorized` means the processor assertion is missing or different. `search_unavailable` means the selected model has no enabled native route. `search_artifact_unsupported` means the requested file does not yet support native research references. Ordinary provider rejection, timeout, ledger, seal and idempotency behavior still applies. Use the existing provider credentials and production ledger. The allowlist defaults off. No database migration or new secret is required. [Provider capability matrix and release checks](native-web-research.md)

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
