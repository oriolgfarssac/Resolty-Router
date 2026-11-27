import hashlib
import hmac
import json
import re
from dataclasses import asdict
from decimal import localcontext

import httpx

from pricing import CACHE_WRITES, MILLION, count, rates_for
from protocol import GatewayError
from providers import openai_responses
from validation import invalid

QUOTE_HEADER = "X-Resolty-Quote"
QUOTE_TTL = 90
TOKEN = re.compile(r"([0-9]{1,12})\.([0-9]{1,10})\.([a-f0-9]{64})\.([a-f0-9]{64})")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def pricing_revision(model):
    return hashlib.sha256(canonical(asdict(model))).hexdigest()


def output_limit(model, body, requested):
    if any(not isinstance(message["content"], str) for message in body["messages"]):
        raise invalid("Quoted Sol requests require plain text messages.")
    if "temperature" in body or "top_p" in body or not 16 <= requested <= model.max_output:
        raise invalid("Quoted Sol requests require a supported output limit and default sampling.")
    return requested


def ceiling_for(model, tokens, output, now, settings):
    if tokens > (model.max_input or model.context) or tokens + output > model.context:
        raise invalid("The quoted input and output exceed this model's limits.")
    rates = rates_for(model, now, tokens, settings)
    if rates is None:
        raise GatewayError(503, "quote_unavailable", "Model pricing is temporarily unavailable.")
    # The exact input count selects the price tier. Reserve at the highest
    # applicable cached, uncached, or write rate for every input token.
    input_rate = max(rates["input"], rates["cache_read"], *(rates[key] for key in CACHE_WRITES))
    with localcontext() as context:
        context.prec = 60
        return (tokens * input_rate + (output + model.thinking_bound) * rates["output"]) / MILLION + rates["request"]


def signature(settings, key, model, body, output, claims):
    url, _, payload = openai_responses.request_for(model, body, output, settings)
    return hmac.digest(settings.token.encode(), canonical(["sol-quote-v1", key, claims, url, payload]), "sha256").hex()


async def issue_quote(client, settings, key, model, body, requested, clock):
    output = output_limit(model, body, requested)
    url, headers, _ = openai_responses.request_for(model, body, output, settings)
    try:
        response = await client.post(url + "/input_tokens", headers=headers,
                                     json=openai_responses.input_payload(model, body), timeout=4)
        response.raise_for_status()
        tokens = count(response.json()["input_tokens"])
        if tokens is None or tokens == 0:
            raise ValueError("Invalid provider input token count")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise GatewayError(503, "quote_unavailable", "The provider could not count the request tokens.") from None
    now = clock()
    ceiling = ceiling_for(model, tokens, output, now, settings)
    expires = int(now.timestamp()) + QUOTE_TTL
    claims = f"{expires}.{tokens}.{pricing_revision(model)}"
    return {
        "model": model.id, "currency": "USD", "max_cost_usd": format(ceiling, "f"),
        "pricing_version": model.version, "max_output_tokens": output, "input_tokens": tokens,
        "expires_at": expires, "quote": claims + "." + signature(settings, key, model, body, output, claims),
    }


def verify_quote(token, settings, key, model, body, requested, budget, now):
    if not token:
        raise GatewayError(400, "quote_required", "Request a quote before dispatching this Sol request.")
    match = TOKEN.fullmatch(token)
    if not match:
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    expires, tokens = int(match[1]), int(match[2])
    if expires <= now.timestamp():
        raise GatewayError(409, "quote_expired", "The authorization quote has expired.")
    if match[3] != pricing_revision(model):
        raise GatewayError(409, "quote_stale", "Model pricing or limits changed. Request a new quote.")
    output = output_limit(model, body, requested)
    expected = signature(settings, key, model, body, output, token.rsplit(".", 1)[0])
    if not hmac.compare_digest(match[4], expected):
        raise GatewayError(409, "quote_mismatch", "Request a new quote for this payload.")
    ceiling = ceiling_for(model, tokens, output, now, settings)
    if budget < ceiling:
        raise GatewayError(402, "budget_insufficient", "The authorized budget cannot cover this quote.")
    return output, ceiling, tokens, expires
