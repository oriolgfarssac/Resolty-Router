"""Deterministic model selection: gate, revalidate, prune, apply the quality floor, rank by expected cost.

Every step is ordinary code over the registry. Nothing here can lower a request below its minimum
level without saying so: when no model qualifies, the result is a status the App must show, with the
below-floor options marked as needing the user's confirmation.
"""
from decimal import Decimal

import search as search_tool
from auto import profiles
from auto.classifier import Requirements
from auto.features import needs_original, simple_email, small_talk
from auto.cost import context_need, expected_cost, minimum_hold, output_floor
from auto.taxonomy import ATTACHMENT_CAPABILITY, DIFFICULTY_LABEL, TASK_LABEL, TASKS
from pricing import rates_for

PRICE_KEYS = ("input", "output", "cache_read", "search", "container", "image_output")


def can_search(model):
    return search_tool.supported(model)


def hard_missing(model, profile):
    """The first explicit need the model can't meet (an attachment it must read, a file or image the user asked
    for), or None."""
    explicit = profile.get("explicit") or {}
    # A document whose whole text Resolty already extracted can go to any model as text, unless the request is
    # about how it looks. Spreadsheets never arrive here as extracted: calculations need the original.
    extracted = set(profile.get("extracted") or ()) if not needs_original(profile.get("prompt") or "") else set()
    for kind in profile.get("attachments") or ():
        if ATTACHMENT_CAPABILITY[kind] not in model.capabilities and kind not in extracted:
            return f"reads_{kind}"
    if explicit.get("image") and not model.image_generation:
        return "makes_images"
    if explicit.get("file") and not model.file_creation:
        return "makes_files"
    return None


def hard_capable(model, profile, requirements):
    return hard_missing(model, profile) is None


def missing(model, requirements):
    """The first inferred need (after revalidation) the model can't meet, or None."""
    if requirements.search == "required" and not can_search(model):
        return "searches"
    if requirements.output == "image" and not model.image_generation:
        return "makes_images"
    if requirements.output == "file" and not model.file_creation:
        return "makes_files"
    return None


def meets(model, requirements):
    return missing(model, requirements) is None


def revalidate(requirements, profile, capable, notes):
    """Inferred needs are kept only when they can be met; explicit ones are never dropped here."""
    explicit = profile.get("explicit") or {}
    search_mode = explicit.get("search", "default")
    task, level, search, output = requirements.task, requirements.difficulty, requirements.search, requirements.output
    if explicit.get("image"):
        output = "image"
    elif explicit.get("file"):
        output = "file"
    tasks = list(requirements.tasks)
    integrations = set(explicit.get("integrations") or [])
    if integrations == {"calendar"}:
        # The App has already read and worked out the calendar data (events, free time), and the reply only presents
        # it and ends in a structured block: a conversation at the middle level, whatever the message looked like. It is
        # never the lightest tier (the block must be well formed), and never more, so the free model can take it.
        if (task, level) != ("conversation", 2):
            notes.append("integration_level")
        task, level, tasks = "conversation", 2, []
    elif integrations and level < 2:
        # Notion content is real document work (summaries, answers, changes to confirm): the task stays as classified,
        # and like Calendar's it is never the lightest tier.
        level = 2
        notes.append("integration_level")
    if search_mode == "off" and search != "none":
        search = "none"
        notes.append("search_off")
    elif search_mode == "prefer" and search == "none":
        search = "optional"
    if search == "required" and not any(can_search(model) for model in capable):
        search = "optional"
        notes.append("search_unavailable")
    if output != "text" and not explicit.get(output) and not any(
            (model.image_generation if output == "image" else model.file_creation) for model in capable):
        notes.append(f"{output}_unavailable")
        output = "text"
    return Requirements(task=task, difficulty=level, search=search, output=output, language=requirements.language,
                        source=requirements.source, confidence=requirements.confidence, escalation=requirements.escalation,
                        tasks=tasks)


def free_model_suits(model, requirements, profile, policy):
    """Resolty's free model is kept for simple things (a greeting, a one-line fix or translation, a short email);
    anything else goes to a paid model when one qualifies and is affordable. Calendar replies only present data
    the App already worked out, so they stay with it. policy.free_model sets the limits; without it, no limit."""
    scope = policy.get("free_model")
    if model.tier != "free" or not scope:
        return True
    if set((profile.get("explicit") or {}).get("integrations") or []) == {"calendar"}:
        return True
    limits = scope.get("max_difficulty") or {}
    if all(requirements.difficulty <= limits.get(task, 0) for task in (requirements.task, *requirements.tasks)):
        return True
    prompt = profile.get("prompt") or ""
    if requirements.task == "conversation" and not requirements.tasks and small_talk(prompt):
        return True
    return (requirements.task == "writing" and not requirements.tasks
            and requirements.difficulty <= scope.get("email_max_difficulty", 0) and simple_email(prompt))


def floor_level(model, requirements, language, margin=None):
    """The model's level for the request: its weakest level across every plausible task. A request that needs
    live web search is also judged on research (at most `margin` levels below), since its answer rests on
    finding and weighing sources; a model with no research evidence scores 0 there."""
    level = min(profiles.level(model, task, language) for task in (requirements.task, *requirements.tasks))
    if margin is not None and requirements.search == "required" and requirements.task != "research":
        level = min(level, profiles.level(model, "research", language) + margin)
    return level


def prices(model, now, tokens, settings):
    rates = rates_for(model, now, tokens, settings) or {}
    return {key: rates.get(key, Decimal(0)) for key in PRICE_KEYS}


def dominates(better, worse, language, price_of):
    """`better` is at least as good on everything that could matter and no more expensive on any price."""
    if not set(worse.capabilities) <= set(better.capabilities):
        return False
    if better.image_generation < worse.image_generation or better.file_creation < worse.file_creation:
        return False
    if (better.max_input or better.context) < (worse.max_input or worse.context) or better.max_output < worse.max_output:
        return False
    if any(profiles.level(better, task, language) < profiles.level(worse, task, language) for task in TASKS):
        return False
    high, low = price_of(better), price_of(worse)
    if any(high[key] > low[key] for key in PRICE_KEYS if low[key] or high[key]):
        return False
    strictly = (any(profiles.level(better, task, language) > profiles.level(worse, task, language) for task in TASKS)
                or any(high[key] < low[key] for key in PRICE_KEYS)
                or set(better.capabilities) > set(worse.capabilities))
    return strictly


def prune(models, language, price_of, mode="same_processor", protected=()):
    """Drop models another model beats on every level and every price.

    "same_processor" compares only models of one processor, so a pruned model never costs a fallback on
    another provider; "any" compares across processors; "off" keeps everything. The conversation's
    previous model is never pruned: its warm cache can make it cheaper than its list prices say.
    """
    if mode == "off":
        return list(models)
    kept = []
    for model in models:
        rivals = [other for other in models if other is not model
                  and (mode == "any" or other.provider == model.provider)]
        if model.id in protected or not any(dominates(other, model, language, price_of) for other in rivals):
            kept.append(model)
    return kept


def score(model, cost, profile, policy):
    stats = (profile.get("model_stats") or {}).get(model.id) or {}
    failure = float(stats.get("failure_rate") or 0)
    ttft = float(stats.get("ttft_ms") or 0)
    latency = policy["latency"]
    penalty = 1 + max(0.0, ttft - latency["free_ms"]) * latency["per_ms"]
    return cost * Decimal(str((1 + policy["reliability_weight"] * failure) * penalty))


def reason_text(code, requirements, model, family=None, cached=False):
    task = TASK_LABEL[requirements.task]
    level = DIFFICULTY_LABEL[requirements.difficulty]
    prefix = []
    if requirements.output == "file":
        prefix.append("Creates the file you asked for.")
    elif requirements.output == "image":
        prefix.append("Creates the image you asked for.")
    if requirements.search == "required":
        prefix.append("Uses live web search.")
    if code == "explicit_request":
        body = f"Using {model.name}, as you asked."
    elif code == "explicit_family":
        body = f"Using {family.title()}, as you asked: {model.name} fits this {level} {task.lower()} request best."
    elif code == "continuity":
        body = (f"Kept {model.name}: it meets this {level} {task.lower()} request and reuses the cached conversation."
                if cached else f"Kept {model.name}: it meets this {level} {task.lower()} request and keeps the conversation consistent.")
    elif code == "free_model":
        body = f"{task} · {level}: Resolty's free model meets this level."
    else:
        body = f"{task} · {level}: the lowest-cost model that meets this level."
    return " ".join(prefix + [body])[:240]


def entry(model, item, requirements, code):
    return {"model": model.id, "provider": model.provider, "reason_code": code,
            "level": floor_level(model, requirements, requirements.language),
            "profile_status": profiles.status(model),
            "expected_cost_usd": format(item["cost"]["usd"].quantize(Decimal("0.0000001")), "f"),
            "minimum_hold_usd": format(item["hold"].quantize(Decimal("0.0000001")), "f"),
            "minimum_output_tokens": item["floor"],
            "cache_hit": item["cost"]["cache_hit"]}


def rank(models, profile, requirements, policy, now, settings, usable, durable=True):
    """The routing decision. Besides the candidates it lists, in `left_out`, every eligible model that is not a
    candidate with the one reason it was passed over, so a wrong choice can be traced to its cause."""
    why, sizes, unmet = {}, {}, {}
    decision = choose(models, profile, requirements, policy, now, settings, usable, durable, why, sizes, unmet)
    if unmet:
        # The member asked for a model Auto couldn't use: the decision says which and why, so the App can tell them.
        decision["request_unmet"] = unmet
    listed = {item["model"] for item in decision["candidates"]}
    # A model left out for its context carries the tokens the reply needs and the model's limit, so a refusal can be
    # checked against the numbers. Counts only: nothing of the conversation.
    decision["left_out"] = [{"model": model_id, "reason": why.get(model_id, "ranked_lower"),
                             **(sizes[model_id] if why.get(model_id, "").startswith("context") else {})}
                            for model_id in profile["eligible"] if model_id not in listed]
    return decision


# Why an explicit request couldn't be honoured, most specific first. Shown to the member, so no internals.
UNMET_ORDER = ("over_ceiling", "over_budget", "lacks", "context", "not_in_auto_pool")


def unmet_reason(reasons):
    for code in UNMET_ORDER:
        if any(reason == code or reason.startswith(code + ":") or reason.startswith(code) for reason in reasons):
            return code
    return "unavailable"


def choose(models, profile, requirements, policy, now, settings, usable, durable, why, sizes, unmet):
    notes = []
    excluded = {}

    def drop(reason, model_id, detail=None):
        excluded[reason] = excluded.get(reason, 0) + 1
        why.setdefault(model_id, reason + (":" + detail if detail else ""))

    permitted = []
    for model_id in profile["eligible"]:
        model = models.get(model_id)
        if model is None or not usable(model):
            drop("unavailable", model_id)
        elif model.id in profile.get("excluded_models", ()) or model.model_creator in profile.get("excluded_creators", ()):
            drop("user_excluded", model_id)
        else:
            permitted.append(model)
    able_to_read = []
    for model in permitted:
        lacking = hard_missing(model, profile)
        if lacking:
            drop("capability", model.id, lacking)
        else:
            able_to_read.append(model)
    # Context comes before any ranking. A model takes the reply when its window holds everything; when no model can,
    # one that holds what the App never leaves out still can (the oldest turns and optional context then stay out,
    # as the App does today). Resolty's own model only ever takes the complete context.
    needs = {model.id: context_need(model, profile, policy, requirements) for model in able_to_read}
    complete = {model.id for model in able_to_read if needs[model.id]["complete"] <= needs[model.id]["limit"]}
    capable, windowed = [], set()
    for model in able_to_read:
        need = needs[model.id]
        if model.id in complete:
            capable.append(model)
        elif not model.local and need["required"] <= need["limit"]:
            capable.append(model)
            windowed.add(model.id)
        else:
            needed = need["complete"] if model.local else need["required"]
            sizes[model.id] = {"need_tokens": needed, "limit_tokens": need["limit"]}
            drop("context", model.id, "local_window" if model.local else None)
    requested = profile.get("requested") or {}
    pool = [model for model in capable if profiles.in_pool(model, profile["profile_mode"])]
    for model in capable:
        if model not in pool:
            why.setdefault(model.id, "not_in_auto_pool")
    drop_count = len(capable) - len(pool)
    if drop_count:
        excluded["not_in_auto_pool"] = drop_count
    final = revalidate(requirements, profile, pool or [model for model in capable if not model.preview] or capable, notes)
    language = final.language if final.language in {"en", "es", "ca"} else "en"
    final.language = language
    tokens = None

    def price_of(model):
        return prices(model, now, tokens, settings)

    def priced(model):
        cost = expected_cost(model, final, profile, policy, now, settings)
        if cost is None:
            return None
        return {"model": model, "cost": cost, "hold": minimum_hold(model, final, profile, policy),
                "floor": output_floor(final, policy), "windowed": model.id in windowed,
                "score": score(model, cost["usd"], profile, policy)}

    budget = profile.get("budget_usd")
    ceiling = profile.get("cost_ceiling_usd")

    # An explicit request is honoured when the member could pick that model themselves and it can do the job.
    if requested:
        before = dict(why)
        # A family ("use Gemini") is answered by its models Auto may choose: previews only for an exact model request.
        named = [model for model in capable if model.id == requested.get("model")
                 or (model.id in requested.get("models", ()) and not model.preview)]
        wanted = []
        for model in capable:
            if model not in named:
                why.setdefault(model.id, "not_requested")
            elif not meets(model, final):
                why.setdefault(model.id, "lacks:" + missing(model, final))
            else:
                wanted.append(model)
        if wanted:
            items = [item for item in (priced(model) for model in wanted) if item]
            # A request never lifts the workspace's Auto cost limit: "use Opus" is honoured only within it.
            within = [item for item in items if ceiling is None or item["cost"]["usd"] <= ceiling]
            for item in items:
                if item not in within:
                    why.setdefault(item["model"].id, "over_ceiling")
            affordable = [item for item in within if budget is None or item["hold"] <= budget]
            for item in within:
                if item not in affordable:
                    why.setdefault(item["model"].id, "over_budget")
            if affordable:
                if requested.get("model"):
                    choice, code = affordable[0], "explicit_request"
                else:
                    floor = [item for item in affordable if floor_level(item["model"], final, language) >= final.difficulty]
                    choice = min(floor, key=lambda item: item["score"]) if floor else max(
                        affordable, key=lambda item: (floor_level(item["model"], final, language), -item["score"]))
                    code = "explicit_family"
                model = choice["model"]
                for item in affordable:
                    why.setdefault(item["model"].id, "requested_family_member")
                return {"status": "routed", "requirements": final.public(), "notes": notes, "excluded": excluded,
                        "candidates": [entry(model, choice, final, code)],
                        "reason": {"code": code, "text": reason_text(code, final, model, requested.get("family"))}}
        notes.append("requested_model_unavailable")
        asked_ids = {requested["model"]} if requested.get("model") else set(requested.get("models", ()))
        unmet.update(reason=unmet_reason([why.get(model_id, "") for model_id in asked_ids] or [""]))
        # The request can't be met, so every model is weighed again on its merits.
        why.clear()
        why.update(before)

    if not pool and able_to_read and not capable:
        # Every model the member may use for Auto can read the request, and none has room for it.
        largest = max(needs.values(), key=lambda need: need["limit"])
        return {"status": "context_limit", "requirements": final.public(), "notes": notes, "excluded": excluded,
                "candidates": [], "context": {"need_tokens": min(sizes[model.id]["need_tokens"] for model in able_to_read),
                                              "largest_limit_tokens": largest["limit"]},
                "reason": {"code": "context_limit",
                           "text": "This request is longer than the context of every model available to Auto."}}
    if not pool:
        return {"status": "no_eligible_model", "requirements": final.public(), "notes": notes, "excluded": excluded,
                "candidates": [], "reason": {"code": "no_eligible_model",
                                             "text": "No model available to Auto can handle this request. Choose a model."}}
    able = [model for model in pool if meets(model, final)]
    for model in pool:
        if model not in able:
            why.setdefault(model.id, "lacks:" + missing(model, final))
    if len(able) < len(pool):
        excluded["inferred_capability"] = len(pool) - len(able)
    previous = (profile.get("history") or {}).get("previous_model")
    kept = prune(able, language, price_of, policy.get("dominance", "same_processor"), {previous})
    if len(kept) < len(able):
        excluded["dominated"] = len(able) - len(kept)
    for model in able:
        if model not in kept:
            why.setdefault(model.id, "dominated")
    items = [item for item in (priced(model) for model in kept) if item]
    for model in kept:
        if not any(item["model"] is model for item in items):
            why.setdefault(model.id, "unpriced")
    margin = policy.get("search_research_margin")
    qualifying = [item for item in items if floor_level(item["model"], final, language, margin) >= final.difficulty]
    below = sorted((item for item in items if item not in qualifying),
                   key=lambda item: (-floor_level(item["model"], final, language, margin), item["score"]))
    for item in below:
        why.setdefault(item["model"].id, "below_level")

    def alternatives(rows, code):
        return [entry(item["model"], item, final, code) | {"requires_confirmation": True} for item in rows[:3]]

    if not qualifying:
        return {"status": "no_qualifying_model", "requirements": final.public(), "notes": notes, "excluded": excluded,
                "candidates": [], "alternatives": alternatives(below, "below_floor"),
                "reason": {"code": "no_qualifying_model",
                           "text": "No model available to Auto meets this request's level. Choose a model or confirm a lower one."}}
    if ceiling is not None:
        within = [item for item in qualifying if item["cost"]["usd"] <= ceiling]
        for item in qualifying:
            if item not in within:
                why.setdefault(item["model"].id, "over_ceiling")
        if not within:
            over = sorted(qualifying, key=lambda item: item["score"])
            return {"status": "cost_ceiling", "requirements": final.public(), "notes": notes, "excluded": excluded,
                    "candidates": [], "alternatives": alternatives(over, "over_ceiling"),
                    "reason": {"code": "cost_ceiling",
                               "text": "Every model that meets this request's level costs more than your workspace's Auto limit."}}
        qualifying = within
    if budget is not None:
        affordable = [item for item in qualifying if item["hold"] <= budget]
        for item in qualifying:
            if item not in affordable:
                why.setdefault(item["model"].id, "over_budget")
        if not affordable:
            cheaper = sorted((item for item in below if item["hold"] <= budget),
                             key=lambda item: (-floor_level(item["model"], final, language, margin), item["score"]))
            return {"status": "insufficient_budget", "requirements": final.public(), "notes": notes, "excluded": excluded,
                    "candidates": [], "alternatives": alternatives(cheaper, "below_floor"),
                    "reason": {"code": "insufficient_budget",
                               "text": "The remaining budget doesn't cover a model that meets this request's level."}}
        qualifying = affordable
    # The free model stays in reserve for anything beyond simple requests: it answers only when no paid model that
    # meets the level fits the budget and the ceiling (a member without budget, a ceiling of zero).
    preferred = [item for item in qualifying if free_model_suits(item["model"], final, profile, policy)]
    if preferred and len(preferred) < len(qualifying):
        excluded["free_model_scope"] = len(qualifying) - len(preferred)
        for item in qualifying:
            if item not in preferred:
                why.setdefault(item["model"].id, "free_model_scope")
        qualifying = preferred
    # A model that holds the whole conversation ranks before one that would leave its oldest turns out.
    ranked = sorted(qualifying, key=lambda item: (item["windowed"], item["score"], item["model"].id))
    best = ranked[0]
    code = "lowest_cost"
    tolerance = Decimal(str(policy["continuity_tolerance"]))
    keep = next((item for item in ranked if item["model"].id == previous), None)
    if keep is not None and keep["windowed"] <= best["windowed"] and keep["score"] <= best["score"] * (1 + tolerance):
        best, code = keep, "continuity"
    if code == "lowest_cost" and best["model"].tier == "free":
        code = "free_model"
    chosen = [best]
    providers = {best["model"].provider}
    # Fallbacks are tried only before any hold exists. Without the durable ledger the request key can't move
    # to another processor, so fallbacks then stay with the first candidate's processor.
    # First prefer fallbacks on other processors (an outage rarely hits two), then fill by rank.
    for distinct in (True, False):
        for item in ranked:
            if len(chosen) >= policy["candidates"]:
                break
            same = item["model"].provider == best["model"].provider
            if item in chosen or (not durable and not same) or (distinct and item["model"].provider in providers):
                continue
            chosen.append(item)
            providers.add(item["model"].provider)
    model = best["model"]
    return {"status": "routed", "requirements": final.public(), "notes": notes, "excluded": excluded,
            "candidates": [entry(item["model"], item, final, code if item is best else "fallback") for item in chosen],
            "reason": {"code": code, "text": reason_text(code, final, model, cached=best["cost"]["cache_hit"] > 0)}}
