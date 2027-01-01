"""From classifier probabilities to routing labels, escalation and fallbacks.

One implementation, shared by production (CpuClassifier), the trainer and the evaluator, so tuned
thresholds mean the same thing everywhere. Every threshold comes from `weights.json` meta.
"""
import math

from auto.features import fold, vectorize
from auto.taxonomy import DIFFICULTIES

# Tasks whose model levels come from the same evidence. Confusing two tasks in one group can't change
# which models qualify, so it isn't a routing error and needn't trigger paid classification.
TASK_GROUP = {"conversation": "language", "writing": "language", "transform": "language", "support": "language",
              "creative": "language", "coding": "coding", "math_reasoning": "math_reasoning", "research": "research",
              "document_analysis": "document_analysis", "data_analysis": "data_analysis"}

DEFAULTS = {
    "decision": "quantile", "risk": 0.1, "loss_ratio": 3.0, "level_cost": 0.05,
    "task": 0.6, "under": 0.5, "search_low": 0.05, "search_high": 0.5, "search_required": 0.3,
    "output": 0.6, "output_low": 0.1, "output_high": 0.7,
    "conservative_risk": 0.05, "conservative_search": 0.3,
    "error": 1.01, "follow_alpha": 0.0, "follow_chars": 120, "llm_merge": "llm",
}


def limits_from(meta):
    return {**DEFAULTS, **(meta or {})}


def at_least(distribution, risk):
    """The smallest level whose chance of the request needing more stays within `risk`."""
    above = 1.0
    for level in DIFFICULTIES:
        above -= distribution[level]
        if above <= risk:
            return level
    return DIFFICULTIES[-1]


def expected_loss_level(distribution, ratio, level_cost):
    """The level with the least expected loss: under-provisioning costs `ratio`, two or more levels too high
    costs 1, and every level adds `level_cost` for price. A level one above the need is acceptable."""
    def loss(level):
        under = sum(p for need, p in distribution.items() if need > level)
        over = sum(p for need, p in distribution.items() if need < level - 1)
        return ratio * under + over + level_cost * level
    return min(DIFFICULTIES, key=lambda level: (loss(level), level))


def blend_followup(probabilities, profile, limits):
    """A short follow-up usually continues the previous turn: pull task and level towards its labels."""
    previous = (profile.get("history") or {}).get("previous")
    alpha = limits["follow_alpha"]
    if not previous or not alpha or len(profile["prompt"]) > limits["follow_chars"]:
        return probabilities
    blended = dict(probabilities)
    blended["task"] = {task: (1 - alpha) * value + alpha * (task == previous["task"]) for task, value in probabilities["task"].items()}
    blended["difficulty"] = {level: (1 - alpha) * value + alpha * (level == previous["difficulty"])
                             for level, value in probabilities["difficulty"].items()}
    return blended


def bin_of(value, steps=10):
    return min(steps - 1, int(value * steps))


def meta_vector(probabilities, profile, base_features):
    """Inputs of the error detector: the text, plus how confident and how consistent the heads are."""
    task = sorted(probabilities["task"].values(), reverse=True)
    levels = probabilities["difficulty"]
    likely = max(levels, key=levels.get)
    entropy = -sum(p * math.log(p) for p in levels.values() if p > 0) / math.log(len(levels))
    top_task = max(probabilities["task"], key=probabilities["task"].get)
    words = len(fold(profile["prompt"]).split())
    meta = {
        f"meta:task_max:{bin_of(task[0])}": 1.0, f"meta:task_margin:{bin_of(task[0] - task[1])}": 1.0,
        f"meta:level_max:{bin_of(levels[likely])}": 1.0, f"meta:level_entropy:{bin_of(entropy)}": 1.0,
        f"meta:search_req:{bin_of(probabilities['search']['required'])}": 1.0,
        f"meta:output_text:{bin_of(probabilities['output']['text'])}": 1.0,
        f"meta:task_level:{top_task}:{likely}": 1.0, f"meta:task:{top_task}": 1.0,
        f"meta:words:{min(6, int(math.log2(words + 1)))}": 1.0,
        f"meta:followup:{bool((profile.get('history') or {}).get('previous'))}": 1.0,
        f"meta:attachments:{bool(profile.get('attachments'))}": 1.0,
    }
    return vectorize({**base_features, **meta})


def decide(probabilities, profile, language, limits, error_probability=None):
    """Routing labels and the reasons the request should go to the LLM classifier (empty when sure)."""
    from auto.classifier import Requirements
    from auto import features
    prompt = profile.get("prompt") or ""
    if features.acknowledgement(prompt) and not profile.get("attachments"):
        # A thank-you never inherits the previous turn's task or level, and needs no LLM.
        return Requirements(task="conversation", difficulty=1, search="none", output="text", language=language,
                            source="cpu", confidence={"task": 1.0, "difficulty": 1.0, "search": 1.0, "output": 1.0},
                            escalation=[])
    probabilities = blend_followup(probabilities, profile, limits)
    task = max(probabilities["task"], key=probabilities["task"].get)
    levels = probabilities["difficulty"]
    likely = max(levels, key=levels.get)
    if limits["decision"] == "loss":
        level = expected_loss_level(levels, limits["loss_ratio"], limits["level_cost"])
    else:
        level = at_least(levels, limits["risk"])
    search = probabilities["search"]
    output = probabilities["output"]
    chosen_search = "required" if search["required"] >= limits["search_required"] else max(("none", "optional"), key=search.get)
    chosen_output = max(output, key=output.get)
    if chosen_output != "text" and output[chosen_output] < limits["output"]:
        chosen_output = "text"
    if chosen_output == "text" and features.file_request(prompt):
        chosen_output = "file"
    asked_search = features.search_request(prompt)
    if asked_search:
        chosen_search = "required"
    # A greeting or a question about the assistant ("hi! what can you do today?") never needs the web: the CPU's search
    # score on such short texts is noise, and a forced search made "Hi" a paid, searched reply.
    # A greeting that opens a real question ("Hola, ¿quién ganó ayer?") is not small talk for search.
    chatting = not asked_search and features.chit_chat(prompt)
    if chatting:
        chosen_search = "none"
    escalation = []
    if probabilities["task"][task] < limits["task"]:
        escalation.append("task")
    if sum(value for key, value in levels.items() if key > likely) > limits["under"] or level - likely >= 2:
        escalation.append("difficulty")
    if not asked_search and not chatting and limits["search_low"] <= search["required"] < limits["search_high"]:
        escalation.append("search")
    if chosen_output == "text" and limits["output_low"] <= 1 - output["text"] < limits["output_high"]:
        escalation.append("output")
    if error_probability is not None and error_probability >= limits["error"]:
        escalation.append("likely_error")
    return Requirements(
        task=task, difficulty=level, search=chosen_search, output=chosen_output, language=language, source="cpu",
        confidence={"task": round(probabilities["task"][task], 3), "difficulty": round(levels[likely], 3),
                    "search": round(max(search.values()), 3), "output": round(max(output.values()), 3),
                    **({"error": round(error_probability, 3)} if error_probability is not None else {})},
        escalation=escalation)


def conservative(requirements, probabilities, limits):
    """Without an LLM, an unsure request is treated as harder rather than easier. Search uses its own
    threshold: the escalation band's lower edge is deliberately low, so it must not force search."""
    from auto.classifier import Requirements
    levels = probabilities["difficulty"]
    safer = max(requirements.difficulty, at_least(levels, limits["conservative_risk"]))
    search = "required" if probabilities["search"]["required"] >= limits["conservative_search"] else requirements.search
    return Requirements(task=requirements.task, difficulty=safer, search=search, output=requirements.output,
                        language=requirements.language, source="fallback", confidence=requirements.confidence,
                        escalation=requirements.escalation, tasks=list(requirements.tasks))


def merge_llm(cpu, llm, limits, cpu_likely):
    """Combine the LLM's labels with the CPU's. "llm" trusts the LLM; "safe" never goes below the CPU's
    most likely level and keeps a required search either one asked for."""
    if limits["llm_merge"] != "safe":
        return llm
    from auto.classifier import Requirements
    return Requirements(task=llm.task, difficulty=max(llm.difficulty, cpu_likely),
                        search="required" if "required" in {llm.search, cpu.search} else llm.search,
                        output=llm.output, language=llm.language, source="llm", confidence=cpu.confidence,
                        escalation=cpu.escalation)


def routing_error(requirements, example):
    """Whether CPU labels would change routing in the unsafe direction (the error detector's target)."""
    return (TASK_GROUP[requirements.task] != TASK_GROUP[example.task]
            or requirements.difficulty < example.difficulty
            or (example.search == "required" and requirements.search != "required")
            or (example.output != "text" and requirements.output != example.output))

