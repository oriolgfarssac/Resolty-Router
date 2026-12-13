import hashlib
import hmac
import json
import re
from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING, localcontext
from uuid import uuid4

import generated_files
import search
from pricing import MILLION, bound_rates, input_rate_bound, rates_for
from protocol import GatewayError
from validation import invalid

QUOTE_HEADER = "X-Resolty-Quote"
QUOTE_TTL = 90
TOKEN = re.compile(r"([0-9]{1,12})\.([0-9]{1,10})\.([0-9]{1,2})\.([01])\.([a-f0-9]{64})\.([a-f0-9]{64})")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def pricing_revision(model, rates, searches=0, files=False):
    return hashlib.sha256(canonical([asdict(model), rates, searches, files])).hexdigest()[:32]


def output_limit(model, body, requested, counted):
    if not (16 if counted else 1) <= requested <= model.max_output:
        raise invalid("The requested output limit is outside the quoted model's supported range.")
    if not model.accepts_sampling and ("temperature" in body or "top_p" in body):
        raise invalid("The quoted model requires default sampling.")
    return requested


def quoted_price(model, tokens, output, now, settings, counted, searches=0, files=False):
    """Return the reservation ceiling, its pricing revision, and the most input the provider may bill."""
    if counted and (tokens > (model.max_input or model.context) or tokens + output > model.context):
        raise GatewayError(400, "model_context_limit", "The input and output exceed this model's context limit.")
    # Native search and the file sandbox add result tokens and fees. The bound covers every allowed step.
    billed = search.input_bound(model, tokens, output, searches, generated_files.CODE_STEPS if files else 0,
                                generated_files.CODE_RESULT_TOKENS)
    rates = rates_for(model, now, billed, settings) if counted else bound_rates(model)
    if rates is None:
        raise GatewayError(503, "quote_unavailable", "Model pricing is temporarily unavailable.")
    # The exact input count selects the price tier. Reserve at the highest
    # applicable cached, uncached, or write rate for every input token.
    input_rate = input_rate_bound(rates)
    with localcontext() as context:
        context.prec = 60
        ceiling = ((billed * input_rate + (output + model.thinking_bound) * rates["output"]) / MILLION
                   + rates["request"] + searches * rates["search"] + (rates["container"] if files else 0))
    return ceiling, pricing_revision(model, rates, searches, files), billed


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
    counter = getattr(adapter, "count_input", None)
    output = output_limit(model, body, requested, counter is not None)
    if expected_output is not None and not 1 <= expected_output <= output:
        raise invalid("Expected output tokens must be within the requested output limit.")
    url, headers, payload = adapter.request_for(model, body, output, settings)
    quote_id = uuid4().hex
    if counter and on_provider_count:
        on_provider_count(quote_id)
    # Count the prompt without search tools; their overhead is part of the search input bound.
    tokens = await counter(client, url, headers, payload) if counter else model.max_input or model.context
    now = clock()
    counted = counter is not None
    # The model decides whether to create files or search. The caller's budget alone limits both:
    # one sandbox session when it fits, then as many searches as the rest of the budget covers.
    files = (generated_files.supported(model) and available is not None
             and quoted_price(model, tokens, output, now, settings, counted, 0, True)[0] <= available)
    price = lambda searches: quoted_price(model, tokens, output, now, settings, counted, searches, files)
    searches = search.allowance(price, available) if search.supported(model) else 0
    ceiling, revision, billed = price(searches)
    if searches or files:
        url, headers, payload = adapter.request_for(model, body, output, settings, searches, files)
    expires = int(now.timestamp()) + QUOTE_TTL
    fingerprint = payload_fingerprint(settings, model, body, requested, url, payload)
    claims = f"{expires}.{tokens}.{searches}.{int(files)}.{revision}{quote_id}"
    response = {
        "quote_id": quote_id, "payload_fingerprint": fingerprint,
        "model": model.id, "currency": "USD", "max_cost_usd": format(ceiling, "f"),
        "pricing_version": model.version, "max_output_tokens": output, "input_tokens": tokens,
        "input_token_basis": "provider_count" if counter else "context_limit",
        "web_search": {"max_searches": searches, "input_token_bound": billed} if searches else None,
        "file_creation": files,
        "expires_at": expires, "quote": claims + "." + signature(settings, key, claims, fingerprint, ceiling),
    }
    if expected_output is not None:
        response["estimated_cost_usd"] = None
        if counter:
            rates = rates_for(model, now, tokens, settings)
            with localcontext() as context:
                context.prec = 60
                estimate = (tokens * rates["input"] + (expected_output + model.thinking_bound) * rates["output"]) / MILLION + rates["request"]
            response["estimated_cost_usd"] = format(estimate, "f")
            response["estimated_output_tokens"] = expected_output
    if available is not None:
        response["budget_preflight"] = budget_preflight(model, tokens, now, settings, ceiling, available, counter is not None)
    return response


def budget_preflight(model, tokens, now, settings, ceiling, available, counted):
    rates = rates_for(model, now, tokens, settings) if counted else bound_rates(model)
    rate = input_rate_bound(rates)
    with localcontext() as context:
        context.prec = 60
        fixed = tokens * rate / MILLION + rates["request"]
        affordable = min(model.max_output, model.context - tokens) if counted else model.max_output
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
    expires, tokens, searches, files = int(match[1]), int(match[2]), int(match[3]), match[4] == "1"
    if expires <= now.timestamp():
        raise GatewayError(409, "quote_expired", "The authorization quote has expired.")
    counted = hasattr(adapter, "count_input")
    if not counted and tokens != (model.max_input or model.context):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    if (searches > search.MAX_SEARCHES or (searches and not search.supported(model))
            or (files and not generated_files.supported(model))):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    output = output_limit(model, body, requested, counted)
    ceiling, revision, billed = quoted_price(model, tokens, output, now, settings, counted, searches, files)
    if match[5][:32] != revision:
        raise GatewayError(409, "quote_stale", "Model pricing or limits changed. Request a new quote.")
    url, _, payload = adapter.request_for(model, body, output, settings, searches, files)
    fingerprint = payload_fingerprint(settings, model, body, requested, url, payload)
    expected = signature(settings, key, token.rsplit(".", 1)[0], fingerprint, ceiling)
    if not hmac.compare_digest(match[6], expected):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    if budget < ceiling:
        raise GatewayError(402, "budget_insufficient", "The authorized budget cannot cover this quote.")
    return output, ceiling, billed, expires, match[5][32:], searches, files
