"""Expected cost of one reply on one model, and the smallest hold its quote could need.

Cache savings enter only through the expected input price of the model that holds the cache, so
continuity is never paid for twice. Future cache reads a write would enable are not counted.
"""
from decimal import Decimal

from pricing import MILLION, bound_rates, input_rate_bound, rates_for

ZERO = Decimal(0)


def dec(value):
    return Decimal(str(value))


def input_tokens(profile, policy):
    tokens = policy["tokens"]
    prompt = len(profile["prompt"].encode("utf-8")) // tokens["bytes_per_token"] + 1
    history = int((profile.get("history") or {}).get("tokens") or 0)
    attachments = sum(tokens["attachment"].get(kind, 0) for kind in profile.get("attachments") or ())
    return {"prompt": prompt + attachments, "prefix": history + tokens["system_overhead"],
            "total": prompt + attachments + history + tokens["system_overhead"]}


def cache_hit(model, profile, policy):
    history = profile.get("history") or {}
    idle = history.get("idle_seconds")
    if history.get("previous_model") != model.id or idle is None:
        return 0.0
    cache = policy["cache"]
    if idle > cache["ttl_seconds"].get(model.provider, 0):
        return 0.0
    return cache["hit_probability"].get(model.provider, 0.0)


def expected_cost(model, requirements, profile, policy, now, settings):
    """USD for a typical reply, with the components that make it up; None when the model has no current price."""
    tokens = input_tokens(profile, policy)
    rates = rates_for(model, now, tokens["total"], settings)
    if rates is None:
        return None
    hit = cache_hit(model, profile, policy) if rates["cache_read"] else 0.0
    prefix, fresh = dec(tokens["prefix"]), dec(tokens["prompt"])
    hit = dec(hit)
    reading = prefix * (hit * rates["cache_read"] + (1 - hit) * rates["input"]) + fresh * rates["input"]
    write = ZERO
    write_field = policy["cache"]["anthropic_write_field"]
    if model.provider == "anthropic" and hit > 0 and rates.get(write_field):
        # The App requests Anthropic caching only for a warm conversation; uncached input is then written.
        write = ((1 - hit) * prefix + fresh) * (rates[write_field] - rates["input"])
    level = str(requirements.difficulty)
    output = dec(policy["output_tokens"][level]) * dec(policy["task_output_factor"][requirements.task])
    thinking = ZERO
    if "reasoning" in model.capabilities:
        # The reply's own effort where the model takes one per reply, otherwise the model's registry default.
        effort = policy["reasoning_effort_factor"][model.native_effort(requirements.effort) or model.reasoning_effort or "medium"]
        thinking = dec(policy["reasoning_tokens"][requirements.reasoning]) * dec(effort)
        if model.thinking_bound:
            thinking = min(thinking, dec(model.thinking_bound))
    searches = dec(policy["searches"][requirements.search]) if "search" in model.capabilities else ZERO
    search = searches * (rates["search"] + dec(policy["search_result_tokens"]) * rates["input"] / MILLION)
    tool = ZERO
    if requirements.output == "file":
        tool = dec(policy["file"]["containers"]) * rates["container"]
        output += dec(policy["file"]["output_tokens"])
    elif requirements.output == "image":
        image = policy["image"]
        tool = (dec(image["output_tokens"]) * rates["image_output"] + dec(image["text_output_tokens"]) * rates["image_text_output"]) / MILLION
    parts = {
        "input": (reading + write) / MILLION,
        "output": (output + thinking) * rates["output"] / MILLION,
        "search": search,
        "tools": tool + rates["request"],
    }
    return {"usd": sum(parts.values()), "parts": parts, "cache_hit": float(hit), "input_tokens": tokens["total"]}


def output_floor(requirements, policy):
    """The smallest output a quote may be re-quoted down to. Simple text replies (difficulty ≤ 2, no tools)
    use the light floor; everything else keeps the standard one. The App applies the same floor."""
    hold = policy["hold"]
    light = hold.get("light_minimum_output_tokens")
    if (light and requirements is not None and requirements.difficulty <= hold.get("light_max_difficulty", 0)
            and requirements.output == "text" and requirements.search != "required"):
        return light
    return hold["minimum_output_tokens"]


def minimum_hold(model, requirements, profile, policy):
    """The smallest hold a quote could settle on: the App's affordable-output re-quote goes down to this output."""
    tokens = input_tokens(profile, policy)
    limit = model.max_input or model.context
    counted = min(limit, int(tokens["total"] * policy["hold"]["input_margin"]))
    rates = bound_rates(model, counted)
    output = output_floor(requirements, policy) + model.thinking_bound
    hold = (dec(counted) * input_rate_bound(rates) + dec(output) * rates["output"]) / MILLION + rates["request"]
    if requirements.search == "required" and "search" in model.capabilities:
        hold += rates["search"]
    if requirements.output == "file":
        hold += rates["container"]
    elif requirements.output == "image":
        image = policy["image"]
        hold += (dec(image["output_tokens"]) * rates["image_output"] + dec(image["text_output_tokens"]) * rates["image_text_output"]) / MILLION
    return hold


def fits_context(model, profile, policy, requirements=None):
    tokens = input_tokens(profile, policy)
    if model.local:
        # Resolty's own server has a small window that holds the input and the whole reply: the App reserves the
        # model's full output, so the conversation must fit in what is left without dropping any of it.
        return tokens["total"] + model.max_output <= model.context
    return tokens["total"] + output_floor(requirements, policy) <= (model.max_input or model.context)
