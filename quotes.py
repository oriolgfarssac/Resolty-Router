import hashlib
import hmac
import json
import re
from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING, localcontext
from uuid import uuid4

import generated_files
import generated_images
import search
from providers import deepseek_files
from pricing import MILLION, ZERO, bound_rates, input_rate_bound, rates_for
from protocol import GatewayError
from validation import invalid

QUOTE_HEADER = "X-Resolty-Quote"
QUOTE_TTL = 90
TOKEN = re.compile(r"([0-9]{1,12})\.([0-9]{1,10})\.([0-9]{1,2})\.([01])\.([0-9])\.([a-f0-9]{64})\.([a-f0-9]{64})")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def pricing_revision(model, rates, searches=0, files=False, images=0):
    return hashlib.sha256(canonical([asdict(model), rates, searches, files, images])).hexdigest()[:32]


def tool_options(searches=0, files=False, images=0):
    """Adapter arguments for the reply's tools. Only image mode passes `images` (OpenAI and Google adapters)."""
    return (searches, files), ({"images": images} if images else {})


def output_limit(model, body, requested, counted):
    if not (16 if counted else 1) <= requested <= model.max_output:
        raise invalid("The requested output limit is outside the quoted model's supported range.")
    if not model.accepts_sampling and ("temperature" in body or "top_p" in body):
        raise invalid("The quoted model requires default sampling.")
    return requested


def uncounted_tokens(adapter, model, payload):
    """Without a provider count: the adapter's strict upper bound for this payload, or the whole context."""
    bound = getattr(adapter, "bound_input", None)
    estimate = bound(model, payload) if bound else None
    return estimate if estimate is not None else model.max_input or model.context


def quoted_price(model, tokens, output, now, settings, counted, searches=0, files=False, images=0, input_images=0,
                 fees=ZERO):
    """Return the exposure ceiling, its pricing revision, and the most input the provider may bill.

    The ceiling bounds every billable operation of the reply: input at the highest rate any token can be billed
    (uncached, cached or cache write), every search step re-reading earlier results and output, output plus
    reasoning, per-search, sandbox and image fees, and `fees` the provider bills outside the reply (document parsing).
    """
    if counted and (tokens > (model.max_input or model.context) or tokens + output > model.context):
        raise GatewayError(400, "model_context_limit", "The input and output exceed this model's context limit.")
    # Native search, the file sandbox and image calls add result tokens and fees. The bound covers every allowed step.
    google_images = bool(images) and model.provider == "google"
    if google_images:
        billed = tokens
    elif images:
        billed = search.input_bound(model, tokens, output, 0, images, generated_images.RESULT_TOKENS)
    else:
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
        if google_images:
            # Google's image model writes the whole reply, billed only at its own rates.
            ceiling = rates["request"] + generated_images.google_bound(rates, billed, images) / MILLION
        else:
            ceiling = ((billed * input_rate + (output + model.thinking_bound) * rates["output"]) / MILLION
                       + rates["request"] + searches * rates["search"] + (rates["container"] if files else 0)
                       + generated_images.cost_bound(rates, images, input_images) / MILLION + fees)
    return ceiling, pricing_revision(model, rates, searches, files, images), billed


def payload_fingerprint(settings, model, body, requested, url, payload):
    return hmac.digest(settings.signing_key.encode(), canonical(
        ["quote-payload-v2", model.id, body, requested, url, payload]
    ), "sha256").hex()


def signature(settings, key, claims, fingerprint, ceiling):
    return hmac.digest(settings.signing_key.encode(), canonical(
        ["authorization-quote-v2", key, claims, fingerprint, format(ceiling, "f")]
    ), "sha256").hex()


async def issue_quote(client, settings, key, model, body, requested, clock, adapter, available=None,
                      expected_output=None, on_provider_count=None, max_searches=None, search_mode="detect",
                      file_mode="detect", file_output=None):
    counter = getattr(adapter, "count_input", None)
    output = output_limit(model, body, requested, counter is not None)
    if expected_output is not None and not 1 <= expected_output <= output:
        raise invalid("Expected output tokens must be within the requested output limit.")
    wants_images = body.get("image_generation") is True
    if wants_images and not generated_images.supported(model):
        raise invalid("The selected model cannot create images.")
    url, headers, payload = adapter.request_for(model, body, output, settings)
    quote_id = uuid4().hex
    if counter and on_provider_count:
        on_provider_count(quote_id)
    # Count the prompt without search tools; their overhead is part of the search input bound.
    tokens = await counter(client, url, headers, payload) if counter else uncounted_tokens(adapter, model, payload)
    now = clock()
    counted = counter is not None
    fees = deepseek_files.fee_bound(model, body)
    text = search.prompt_text(body)
    searches = images = 0
    files = False
    if wants_images:
        # Image mode has only the image tool: as many images as the budget covers, at least one.
        inputs = generated_images.input_images(body)
        image_price = lambda count: quoted_price(model, tokens, output, now, settings, counted, images=count,
                                                 input_images=inputs, fees=fees)
        images = next((count for count in range(generated_images.MAX_IMAGES, 1, -1)
                       if available is not None and image_price(count)[0] <= available), 1)
        ceiling, revision, billed = image_price(images)
    else:
        # Files and searches are offered only when the reply needs them, and only as far as the budget covers
        # their whole exposure. A file reply may use the larger output the caller allows for files.
        from auto import features  # Deterministic regular expressions only.

        wants_files = file_mode == "required" or (file_mode == "detect" and features.file_request(text))
        if wants_files and generated_files.supported(model) and available is not None:
            larger = output
            if file_output is not None and file_output > output:
                larger = min(file_output, model.max_output, model.context - tokens if counted else file_output)
            for candidate in dict.fromkeys((larger, output)):
                if candidate >= output and quoted_price(model, tokens, candidate, now, settings, counted, 0, True,
                                                        fees=fees)[0] <= available:
                    files, output = True, candidate
                    break
        price = lambda count: quoted_price(model, tokens, output, now, settings, counted, count, files, fees=fees)
        wanted = search.wanted(search_mode, text)
        # The caller can lower the allowance (a project's limit, or 0 to turn search off), never raise it.
        if max_searches is not None:
            wanted = min(wanted, max_searches)
        searches = search.allowance(model, price, available, wanted)
        ceiling, revision, billed = price(searches)
    if searches or files or images:
        options, extra = tool_options(searches, files, images)
        url, headers, payload = adapter.request_for(model, body, output, settings, *options, **extra)
    requested = output
    expires = int(now.timestamp()) + QUOTE_TTL
    fingerprint = payload_fingerprint(settings, model, body, requested, url, payload)
    claims = f"{expires}.{tokens}.{searches}.{int(files)}.{images}.{revision}{quote_id}"
    response = {
        "quote_id": quote_id, "payload_fingerprint": fingerprint,
        "model": model.id, "currency": "USD", "max_cost_usd": format(ceiling, "f"),
        "pricing_version": model.version, "max_output_tokens": output, "input_tokens": tokens,
        "input_token_basis": "provider_count" if counter else "context_limit" if tokens == (model.max_input or model.context) else "byte_bound",
        "web_search": {"max_searches": searches, "input_token_bound": billed} if searches else None,
        "file_creation": files,
        "image_generation": {"max_images": images} if images else None,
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
    expires, tokens, searches, files, images = int(match[1]), int(match[2]), int(match[3]), match[4] == "1", int(match[5])
    if expires <= now.timestamp():
        raise GatewayError(409, "quote_expired", "The authorization quote has expired.")
    counted = hasattr(adapter, "count_input")
    wants_images = body.get("image_generation") is True
    if (searches > search.MAX_SEARCHES or (searches and not search.supported(model))
            or (files and not generated_files.supported(model)) or images > generated_images.MAX_IMAGES
            or wants_images != bool(images) or (images and (searches or files or not generated_images.supported(model)))):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    output = output_limit(model, body, requested, counted)
    if not counted and tokens != uncounted_tokens(adapter, model, adapter.request_for(model, body, output, settings)[2]):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    ceiling, revision, billed = quoted_price(model, tokens, output, now, settings, counted, searches, files, images,
                                             generated_images.input_images(body) if images else 0,
                                             deepseek_files.fee_bound(model, body))
    if match[6][:32] != revision:
        raise GatewayError(409, "quote_stale", "Model pricing or limits changed. Request a new quote.")
    options, extra = tool_options(searches, files, images)
    url, _, payload = adapter.request_for(model, body, output, settings, *options, **extra)
    fingerprint = payload_fingerprint(settings, model, body, requested, url, payload)
    expected = signature(settings, key, token.rsplit(".", 1)[0], fingerprint, ceiling)
    if not hmac.compare_digest(match[7], expected):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    if budget < ceiling:
        raise GatewayError(402, "budget_insufficient", "The authorized budget cannot cover this quote.")
    return output, ceiling, billed, expires, match[6][32:], searches, files, images, tokens
