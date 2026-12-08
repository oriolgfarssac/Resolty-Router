# Resolty app integration

The Router owns the provider model, route, capabilities, USD pricing, authorized inference ceiling, and provider usage. The app owns workspace and user authorization, individual limits, the EUR wallet, FX, customer charges, attachment access, and receipts. Keep the Router URL and bearer token on the app server. Provider keys belong only to the Router, apart from credentials still required to reconcile historical app requests.

## Endpoints

| Request | Contract |
| --- | --- |
| `GET /health` | Public liveness response `{"status":"ok"}`. |
| `GET /v1/models` | Authenticated `{object:"list",data:[...],unavailable:[...]}`. Use exact `data[].id`, `tier`, `architecture.input_modalities`, `capabilities`, `top_provider.max_completion_tokens`, `pricing`, and `availability`. `unavailable` names paid image routes pending a compatible direct integration. |
| `GET /internal/availability?refresh=true` | Backend-only operational diagnostics with bounded metadata probes, timestamps, and credential presence. `metadata_accessible` confirms a metadata request only. Free-route `free_price_status` is `unverified`, `verified_zero`, or `unavailable`. |
| `POST /v1/chat/quote` | Authenticated, no billable inference. Takes the final paid chat body and `Idempotency-Key`. Returns the signed ceiling and optional diagnostics. |
| `POST /v1/chat/completions` | Authenticated JSON or event stream. Send the original body, request key, quoted budget, and `X-Resolty-Quote` for paid execution. |
| `GET /v1/generation?id=gen-…` | Authenticated `{data:{...}}` for recovery, reconciliation, and provider attribution. |
| `GET /v1/generation?request_key=…` | Same authenticated receipt, found by the exact original `Idempotency-Key` when the generation response header was lost. Supply one lookup parameter. |
| `GET /internal/providers` | Backend-only spend, pending authorization and available provider account metrics. |

Use `Authorization: Bearer <server-token>` for authenticated endpoints. The catalog's `pricing` fields are exact USD strings per token, with `pricing.request` in USD per request. Use the signed ceiling for a hold. For free models, require `tier: "free"`, check modalities, and exclude `free_price_status: "unavailable"`. An `unverified` entry can be checked using the internal endpoint. The Router always verifies the zero-cost route at admission.

Receipt fields `execution_status`, `finish_reason`, `failure_code`, and `billing_status` represent distinct facts. An interrupted or failed completion may report `billing_status: "actual"` when authoritative provider usage was received. A missing receipt or pending billing status provides no justification for releasing a dispatched paid hold. See the [execution and reconciliation contract](chat-reliability.md#execution-and-billing-contract).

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

`budget_preflight` is returned when the budget header is included. Check `fits`, `consumes_most_of_budget`, `required_budget_percent` (string or `null` at zero funds), `maximum_affordable_output_tokens`, and `suggestions`. A non-null `estimated_input_tokens_to_remove` applies to the **entire counted input**, including history, instructions and attachments. Use conversation composition to explain where reduction is possible. Choose cheaper alternatives only from the app's already-compatible Router candidates and request a new quote for each. The app decides whether a failure is due to the workspace wallet, individual allowance or existing holds.

## Dispatch, recover and settle

1. Atomically reserve the quote ceiling in the EUR wallet with the existing FX, upward rounding and individual spending cap. Send the same body, `Idempotency-Key`, `X-Resolty-Quote`, and `X-Resolty-Budget-USD` covering the quote. The quote normally expires after 90 seconds. Explicitly selected models remain fixed. Automatic selection can compare quotes before dispatch.
2. Read `X-Request-ID` as soon as possible. JSON replies have `choices` and `usage`. The SSE response sends `choices[].delta` and a final `choices: []` usage event, then `data: [DONE]`. An error can be an SSE frame after HTTP 200. Persist the generation ID even on errors when it is available.
3. Use `usage.cost` or the generation's `data.total_cost` only when `billing_status: "actual"`. `cost_source` distinguishes provider-confirmed cost from a calculation at the recorded rates from provider usage. `calculated_cost`, `provider_reported_cost`, and `observed_cost` can be null or diverge. Keep the hold pending after an ambiguous failure or missing usage and reconcile the same generation. Release unused funds once on settlement. A definitive pre-dispatch failure can release the hold. Generation receipts also include the sanitized `failure_code`, `provider_http_status`, and whether upstream dispatch was attempted when recorded. `rejected` is the authoritative no-charge disposition for definitive rejections or requests that never reached upstream. A transport failure after a possible dispatch stays pending. On `409 duplicate_request`, read `X-Request-ID` and recover the original generation. A different payload or budget under the same admitted key returns `idempotency_conflict`. Do not dispatch elsewhere after an ambiguous result.
4. Free execution uses the same server authentication and idempotency key and a zero USD budget (or an omitted budget). It needs no paid quote or wallet hold, including for a workspace with zero credits. The Router selects only a verified zero-cost OpenRouter endpoint and disables provider fallback. `free_pricing_unverified`, free quota exhaustion, or a temporarily unavailable route can be surfaced as an availability result.

For file tools, send the same `artifact_tool` on the quote and streaming completion. `artifact_progress` reports `generating` then `rendering`. After usage, the Router sends `{name,mime,size,base64,source,embedded_visuals,missing_visuals}`. The app validates the file, stores it in the private attachment bucket and keeps `source` server-side for scoped revisions. Failed rendering can still incur the actual model cost. The Router uses the same inference result to render the file. See [the artifact workflow and release checks](artifact-and-routing-audit.md#api-contract-and-release-checks).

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

## Accounting and cutover checklist

Use `public.usage_events.id` as the request correlation key and read the matching Router receipt by generation ID or `resolty_gateway.requests.request_key`. The app record holds workspace, user, customer charge, currency conversion and status. The Router record holds selected model, actual `provider_model`, `model_creator`, `provider_name`, `inference_route`, optional `provider_route`, normalized usage, provider cost, cost source and status. Keep the existing recharge fee/markup in the app recharge ledger and the provider cost in USD. The Router adds no markup. Phase 1 requires no new Router SQL migration. Existing installs still need the private Router ledger RPC and any app migrations already required for current wallet or file handling.

1. In a linked Preview, verify Router metadata and the paid and free catalog with the intended environment variables. Check a tiny Astra quote against the exact app request and locked FX.
2. Update the app route so paid explicit and Auto candidates come only from the Router. Keep the existing wallet and file handling. Replace the app's paid OpenRouter chat fallback, web/plugin path and image path before directing the relevant requests to this architecture. Paid web search and the two paid image models require compatible direct integrations before they can be enabled on this path.
3. Route free choices through the Router with zero authorization. Update catalog filtering, errors, admin receipts and the app's migration or operational allowlists. Preserve historical reconciliation for requests already dispatched through OpenRouter.
4. With authorized staging credentials and budget, check one completed request and one interrupted stream per enabled integration. Confirm the provider model, usage, actual wallet release, duplicate handling, and charges on the correct provider account. Keep unsupported routes unavailable during the cutover.
