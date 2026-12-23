"""Expected cost of one reply on one model, and the smallest hold its quote could need.

Cache savings enter only through the expected input price of the model that holds the cache, so
continuity is never paid for twice. Future cache reads a write would enable are not counted.
"""
from decimal import Decimal

from pricing import MILLION, bound_rates, input_rate_bound, rates_for

ZERO = Decimal(0)


def dec(value):
    return Decimal(str(value))


def attachment_tokens(profile, policy):
    """Each attachment counts: a text file by its size, other kinds by their typical size. The quote counts them
    exactly before any hold; a file larger than this guess is caught there and the App routes again without that model."""
    tokens = policy["tokens"]
    context = profile.get("context")
    if context is None:
        return sum(tokens["attachment"].get(kind, 0) for kind in profile.get("attachments") or ())
    return sum(item["bytes"] // tokens["text_file_bytes_per_token"] + 1 if item["kind"] == "text_file"
               else tokens["attachment"].get(item["kind"], 0) for item in context["files"])


def input_tokens(profile, policy):
    """Tokens the reply sends: prompt (new this reply), prefix (repeated from earlier replies), total, and required,
    the part the App never leaves out. With the App's measure (profile["context"]) these are its own counts; an older
    App sends only the message and the history size, so the system message is a flat allowance."""
    tokens = policy["tokens"]
    attachments = attachment_tokens(profile, policy)
    context = profile.get("context")
    if context is not None:
        fresh = context["fixed_tokens"] + context["optional_tokens"] + attachments
        return {"prompt": fresh, "prefix": context["history_tokens"], "total": fresh + context["history_tokens"],
                "required": context["fixed_tokens"] + attachments}
    prompt = len(profile["prompt"].encode("utf-8")) // tokens["bytes_per_token"] + 1
    history = int((profile.get("history") or {}).get("tokens") or 0)
    total = prompt + attachments + history + tokens["system_overhead"]
    return {"prompt": prompt + attachments, "prefix": history + tokens["system_overhead"], "total": total, "required": total}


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


def context_need(model, profile, policy, requirements=None):
    """What one model's context must hold for this reply, in tokens: `complete` (everything, nothing left out),
    `required` (what the App never leaves out) and `limit` (the input the model takes once its output is reserved).

    The App builds the context with the same numbers: it reserves the reply's output, caps every context at its
    window, and then fits the conversation newest first, leaving out optional context and the oldest turns only
    when they don't fit. Resolty's own model reserves its whole output (the server's slot holds input and reply).
    """
    tokens = input_tokens(profile, policy)
    context = profile.get("context")
    if model.local:
        reserve = model.max_output
    elif context is not None and context["output_tokens"]:
        reserve = min(context["output_tokens"], model.max_output)
    else:
        reserve = output_floor(requirements, policy)
    limit = min(model.max_input or model.context, model.context - reserve)
    if context is not None and context["window_tokens"]:
        limit = min(limit, context["window_tokens"])
    return {"complete": tokens["total"], "required": tokens["required"], "limit": max(0, limit)}


def fits_context(model, profile, policy, requirements=None, complete=True):
    """Whether the model can take this reply. Resolty's own model always needs the complete context: its window is
    small, and answering with most of the conversation left out would be a worse reply, not a cheaper one."""
    need = context_need(model, profile, policy, requirements)
    return (need["complete"] if complete or model.local else need["required"]) <= need["limit"]
