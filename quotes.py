import hashlib
import hmac
import json
import re
from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING, localcontext
from uuid import uuid4

from pricing import MILLION, bound_rates, input_rate_bound, rates_for
from protocol import GatewayError
from research import SEARCH_MAX_OUTPUT, SEARCH_RATE, input_bound, search_limit
from validation import invalid
import shared_research

QUOTE_HEADER = "X-Resolty-Quote"
QUOTE_TTL = 90
TOKEN = re.compile(r"([0-9]{1,12})\.([0-9]{1,10})\.([a-f0-9]{64})\.([a-f0-9]{64})")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def pricing_revision(model, rates):
    # Keep the wire format compatible with callers that validate the opaque token's shape.
    return hashlib.sha256(canonical([asdict(model), rates])).hexdigest()[:32]


def output_limit(model, body, requested, counted):
    if not (16 if counted else 1) <= requested <= model.max_output:
        raise invalid("The requested output limit is outside the quoted model's supported range.")
    if not model.accepts_sampling and ("temperature" in body or "top_p" in body):
        raise invalid("The quoted model requires default sampling.")
    return requested


def quoted_price(model, tokens, output, now, settings, counted, search_calls=0):
    if counted and (tokens > (model.max_input or model.context) or tokens + output > model.context):
        raise GatewayError(400, "model_context_limit", "The input and output exceed this model's context limit.")
    rates = rates_for(model, now, tokens, settings) if counted else bound_rates(model, tokens if search_calls else None)
    if rates is None:
        raise GatewayError(503, "quote_unavailable", "Model pricing is temporarily unavailable.")
    # The exact input count selects the price tier. Reserve at the highest
    # applicable cached, uncached, or write rate for every input token.
    input_rate = input_rate_bound(rates)
    with localcontext() as context:
        context.prec = 60
        ceiling = (tokens * input_rate + (output + model.thinking_bound) * rates["output"]) / MILLION + rates["request"]
        if search_calls:
            ceiling += search_calls * SEARCH_RATE
            return ceiling, pricing_revision(model, [rates, "native-search-v1", search_calls, SEARCH_RATE])
    return ceiling, pricing_revision(model, rates)


def payload_fingerprint(settings, model, body, requested, url, payload):
    return hmac.digest(settings.signing_key.encode(), canonical(
        ["quote-payload-v2", model.id, body, requested, url, payload]
    ), "sha256").hex()


def signature(settings, key, claims, fingerprint, ceiling):
    return hmac.digest(settings.signing_key.encode(), canonical(
        ["authorization-quote-v2", key, claims, fingerprint, format(ceiling, "f")]
    ), "sha256").hex()


async def issue_quote(client, settings, key, model, body, requested, clock, adapter, available=None,
                      expected_output=None, on_provider_count=None):
    shared = body.get("research_mode") == "shared"
    search_calls = 0 if shared else search_limit(body)
    counter = None if search_calls or shared else getattr(adapter, "count_input", None)
    output = output_limit(model, body, requested, counter is not None)
    if expected_output is not None and not 1 <= expected_output <= output:
        raise invalid("Expected output tokens must be within the requested output limit.")
    url, headers, payload = adapter.request_for(model, {"messages": body["messages"], "stream": True} if shared else body, output, settings)
    quote_id = uuid4().hex
    if counter and on_provider_count:
        on_provider_count(quote_id)
    tokens = (await counter(client, url, headers, payload) if counter
              else shared_research.input_limit(model) if shared
              else input_bound(model, search_calls) if search_calls else model.max_input or model.context)
    now = clock()
    ceiling, revision = quoted_price(model, tokens, output, now, settings, counter is not None, search_calls)
    if shared:
        ceiling += settings.shared_search_budget
    expires = int(now.timestamp()) + QUOTE_TTL
    fingerprint = payload_fingerprint(settings, model, body, requested, url, payload)
    claims = f"{expires}.{tokens}.{revision}{quote_id}"
    response = {
        "quote_id": quote_id, "payload_fingerprint": fingerprint,
        "model": model.id, "currency": "USD", "max_cost_usd": format(ceiling, "f"),
        "pricing_version": model.version, "max_output_tokens": output, "input_tokens": tokens,
        "input_token_basis": "provider_count" if counter else "search_context_bound" if search_calls or shared else "context_limit",
        "expires_at": expires, "quote": claims + "." + signature(settings, key, claims, fingerprint, ceiling),
    }
    if search_calls:
        response["research"] = {"mode": "native", "provider": model.provider, "max_search_calls": search_calls,
                                "max_search_fee_usd": format(search_calls * SEARCH_RATE, "f")}
    if shared:
        response["research"] = shared_research.capabilities(settings, model)
    if expected_output is not None:
        response["estimated_cost_usd"] = None
        if counter:
            rates = rates_for(model, now, tokens, settings)
            with localcontext() as context:
                context.prec = 60
                estimate = (tokens * rates["input"] + (expected_output + model.thinking_bound) * rates["output"]) / MILLION + rates["request"]
            response["estimated_cost_usd"] = format(estimate, "f")
            response["estimated_output_tokens"] = expected_output
    if available is not None and not shared:
        response["budget_preflight"] = budget_preflight(model, tokens, now, settings, ceiling, available, counter is not None, search_calls)
    return response


def budget_preflight(model, tokens, now, settings, ceiling, available, counted, search_calls=0):
    rates = rates_for(model, now, tokens, settings) if counted else bound_rates(model, tokens if search_calls else None)
    rate = input_rate_bound(rates)
    with localcontext() as context:
        context.prec = 60
        fixed = tokens * rate / MILLION + rates["request"]
        affordable = min(model.max_output, model.context - tokens) if counted else model.max_output
        if search_calls:
            fixed += search_calls * SEARCH_RATE
            affordable = min(affordable, SEARCH_MAX_OUTPUT)
        if available < fixed:
            affordable = 0
        elif rates["output"]:
            affordable = min(affordable, int((available - fixed) * MILLION / rates["output"]) - model.thinking_bound)
        affordable = affordable if affordable >= (16 if counted else 1) else 0
        required_percentage = format((100 * ceiling / available).quantize(Decimal("0.01")), "f") if available else None
        uses_most = ceiling >= available * Decimal("0.8")
    fits = available >= ceiling
    advice = []
    reduction = None
    if not fits:
        advice = ["choose_a_lower_cost_compatible_model"]
        if affordable > 0:
            advice.insert(0, "reduce_output_limit")
        if counted and rate:
            with localcontext() as context:
                context.prec = 60
                needed = int(((ceiling - available) * MILLION / rate).to_integral_value(rounding=ROUND_CEILING))
            if 0 < needed < tokens:
                reduction = needed
                advice.insert(0, "reduce_input")
    return {"fits": fits, "consumes_most_of_budget": fits and uses_most,
            "required_budget_percent": required_percentage, "maximum_affordable_output_tokens": affordable,
            "estimated_input_tokens_to_remove": reduction, "input_reduction_scope": "entire_counted_input" if reduction else None,
            "suggestions": advice}


def verify_quote(token, settings, key, model, body, requested, budget, now, adapter):
    if not token:
        raise GatewayError(400, "quote_required", "Request a quote before dispatching this model.")
    match = TOKEN.fullmatch(token)
    if not match:
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    expires, tokens = int(match[1]), int(match[2])
    if expires <= now.timestamp():
        raise GatewayError(409, "quote_expired", "The authorization quote has expired.")
    shared = body.get("research_mode") == "shared"
    search_calls = 0 if shared else search_limit(body)
    counted = not search_calls and not shared and hasattr(adapter, "count_input")
    if not counted and tokens != (shared_research.input_limit(model) if shared else input_bound(model, search_calls) if search_calls else (model.max_input or model.context)):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    output = output_limit(model, body, requested, counted)
    ceiling, revision = quoted_price(model, tokens, output, now, settings, counted, search_calls)
    if shared:
        ceiling += settings.shared_search_budget
    if match[3][:32] != revision:
        raise GatewayError(409, "quote_stale", "Model pricing or limits changed. Request a new quote.")
    url, _, payload = adapter.request_for(model, {"messages": body["messages"], "stream": True} if shared else body, output, settings)
    fingerprint = payload_fingerprint(settings, model, body, requested, url, payload)
    expected = signature(settings, key, token.rsplit(".", 1)[0], fingerprint, ceiling)
    if not hmac.compare_digest(match[4], expected):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    if budget < ceiling:
        raise GatewayError(402, "budget_insufficient", "The authorized budget cannot cover this quote.")
    return output, ceiling, tokens, expires, match[3][32:]
