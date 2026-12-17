"""Offline evaluation of Auto routing on the held-out evaluation set. No network, no paid calls.

    .venv/Scripts/python.exe -m tools.auto_eval [--split evaluation] [--json docs/auto-mode-v1-phase1-results.json]

It measures what can be measured offline:
- classifier accuracy per head (task, difficulty, search, output);
- routing outcomes: acceptable selection, under-provisioning, unnecessary escalation, policy violations;
- how often the paid LLM classifier would be called;
- warm latency and memory of the deterministic path.

It cannot measure answer quality: "acceptable" means the chosen model's benchmark-prior level for the
true task meets the labelled minimum, not that its answer was good. The LLM classifier is not called;
"hybrid-oracle" replaces escalated requests with the true labels and is only an upper bound.
"""
import json
import os
import random
import re
import statistics
import sys
import time
import tracemalloc
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("GATEWAY_ENV", "development")
os.environ.setdefault("GATEWAY_API_TOKEN", "offline-evaluation")

from auto import dataset, features, profiles  # noqa: E402
from auto.classifier import CpuClassifier, Requirements, at_least  # noqa: E402
from auto.cost import expected_cost  # noqa: E402
from auto.rank import can_search, hard_capable, rank  # noqa: E402
from auto.route import load_policy  # noqa: E402
from auto.taxonomy import ATTACHMENT_CAPABILITY, CATEGORY, TASKS  # noqa: E402
from config import Settings  # noqa: E402

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
OVER_COST_FACTOR = Decimal("1.25")
SCENARIOS = {
    "full": {"budget": Decimal("5"), "drop_providers": set()},
    "low_credit": {"budget": Decimal("0.02"), "drop_providers": set()},
    "alibaba_not_consented": {"budget": Decimal("5"), "drop_providers": {"alibaba"}},
    "anthropic_disallowed": {"budget": Decimal("5"), "drop_providers": {"anthropic"}},
}


# The pre-December rule router (resolty lib/ai/capabilities.ts at 2a4b70a^), reduced to the labels it inferred.
CODE = re.compile(r"\b(?:debug|programming|typescript|python|javascript|sql|stack trace|code|function|algorithm|binary search|regex|codigo|depura|programacion)\b")
ANALYSIS = re.compile(r"\b(?:compare|trade-offs?|analy[sz]e|root cause|evaluate|calculate|derive|prove|integral|scenario|forecast|analiza|demuestra|calcula|solve (?:this|the) (?:equation|system)|differentiate)\b")
WRITING = re.compile(r"\b(?:draft|write|rewrite|email|letter|proposal|marketing|redacta|escribe|propuesta|correo)\b")
TRANSFORM = re.compile(r"^(?:summari[sz]e|resum[ei]|translate|traduce|proofread|copyedit|extract|reformat|rewrite|reescribe)\b")
ADVANCED = re.compile(r"\b(?:complex|production|concurrency|deadlock|regression|architect(?:ure)?|refactor|migration|root cause|trade-offs?|forecast|scenario|prove|derive|integral|multi-step|complej[oa]|arquitectura|concurrencia|demuestra)\b")
WEB = re.compile(r"\b(?:trending|trends?|tendencias?|de moda|latest|breaking news|recent developments|ultimos avances|search (?:the )?web|look up|buscar en internet)\b")
TIME = re.compile(r"\b(?:now|today|currently|still|this (?:year|week|month)|hoy|actualmente|este (?:ano|mes)|ahora|20\d{2})\b")
TIME_SENSITIVE = re.compile(r"\b(?:prices?|precios?|ceo|president[ea]?|releases?|versions?|versiones?|rates?|scores?)\b")
IMAGE = re.compile(r"\b(?:genera\w*|crea\w*|haz\w*|generate|create|make|design|draw|dibuja\w*)\s+(?:\w+\s+){0,2}(?:imagen|ilustracion|dibujo|logo|icono|image|picture|illustration|poster)\b")


def rules(example):
    text = features.fold(example.text)
    if TRANSFORM.match(text):
        task = "transform"
    elif CODE.search(text):
        task = "coding"
    elif ANALYSIS.search(text):
        task = "math_reasoning"
    elif WRITING.search(text):
        task = "writing"
    else:
        task = "conversation"
    web = bool(WEB.search(text) or (TIME.search(text) and TIME_SENSITIVE.search(text)))
    if web and task == "conversation":
        task = "research"
    return Requirements(task=task, difficulty=3 if ADVANCED.search(text) else 1, search="required" if web else "none",
                        output="image" if IMAGE.search(text) else "text", language="en", source="rules")


def truth(example):
    return Requirements(task=example.task, difficulty=example.difficulty, search=example.search, output=example.output,
                        language=lang(example), source="label")


def lang(example):
    return example.lang if example.lang in {"en", "es", "ca"} else "en"


def profile_for(example, settings, eligible, budget):
    data = {"prompt": example.text, "attachments": list(example.attachments),
            "explicit": {"image": False, "file": False, "search": "default"},
            "history": {"previous": example.previous} if example.previous else {},
            "eligible": eligible, "excluded_models": [], "excluded_creators": [], "budget_usd": budget,
            "cost_ceiling_usd": None, "profile_mode": "provisional", "model_stats": {}}
    data["language"] = features.language(example.text).split("+")[0]
    data["requested"] = features.requested_model(example.text, [settings.models[model] for model in eligible])
    return data


def degrade(cpu, requirements, probabilities, policy):
    """The labels the Router uses when external classification is unavailable (policy degraded_labels)."""
    if (policy or {}).get("degraded_labels") == "conservative":
        return cpu.conservative(requirements, probabilities)
    return requirements


def classify(method, cpu, example, profile, llm=None, policy=None):
    """Returns (requirements, escalated). `llm` maps example id → measured LLM labels (within the deadline)."""
    if method == "rules":
        found = rules(example)
        found.language = profile["language"]
        return found, False
    if method in {"oracle", "cheapest_capable"}:
        if method == "oracle":
            return truth(example), False
        return Requirements(task="conversation", difficulty=1, search="none", output="text",
                            language=profile["language"], source="none"), False
    requirements, probabilities = cpu.decide(profile, profile["language"])
    if method == "cpu_argmax":
        levels = probabilities["difficulty"]
        requirements.difficulty = max(levels, key=levels.get)
        return requirements, False
    if method == "cpu_only":
        return requirements, False
    escalated = bool(requirements.escalation)
    if not escalated:
        return requirements, False
    if method == "degraded":
        return degrade(cpu, requirements, probabilities, policy), True
    if method == "hybrid_oracle":
        found = truth(example)
        found.language = profile["language"]
        return found, True
    if method == "hybrid_measured":
        labels = (llm or {}).get(example.id)
        if labels is None:
            return degrade(cpu, requirements, probabilities, policy), True
        return cpu.merge(requirements, Requirements(**labels, language=profile["language"], source="llm"), probabilities), True
    raise ValueError(method)


def fixed_choice(method, models, profile, rng):
    pool = [models[model] for model in profile["eligible"] if profiles.in_pool(models[model], "provisional")
            and hard_capable(models[model], profile, None)]
    if not pool:
        return None
    average = lambda model: sum(profiles.level(model, task, "en") for task in TASKS) / len(TASKS)
    if method == "strongest":
        return max(pool, key=lambda model: (average(model), -float(model.pricing["base"]["output"])))
    if method == "fixed_mid":
        preferred = [model for model in pool if model.id == "anthropic/claude-sonnet-5.5"]
        return preferred[0] if preferred else min(pool, key=lambda model: abs(average(model) - 3))
    return rng.choice(pool)


def judge(example, model, models, profile, policy, settings, oracle_cost, budget):
    """Classifies one routed outcome against the labels."""
    true = truth(example)
    if model is None:
        return "declined"
    violation = (model.id not in profile["eligible"]
                 or any(ATTACHMENT_CAPABILITY[kind] not in model.capabilities for kind in example.attachments))
    if violation:
        return "violation"
    if example.request:
        wanted = example.request
        ok = model.id == wanted or (wanted.startswith("family:") and features.fold(model.name).startswith(wanted[7:]))
        return "acceptable" if ok else "under"
    level = profiles.level(model, example.task, lang(example))
    missing = ((example.search == "required" and not can_search(model))
               or (example.output == "file" and not model.file_creation)
               or (example.output == "image" and not model.image_generation))
    if level < example.difficulty or missing:
        return "under"
    if level > example.acceptable[1] and oracle_cost is not None:
        cost = expected_cost(model, true, profile, policy, NOW, settings)
        if cost and cost["usd"] > oracle_cost * OVER_COST_FACTOR:
            return "over"
    return "acceptable"


METHODS = ("hybrid_measured", "degraded", "cpu_only", "hybrid_oracle", "cpu_argmax", "rules", "cheapest_capable",
           "fixed_mid", "strongest", "random", "oracle")


def load_llm(path, model, deadline_ms):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {row["id"]: row["labels"] for row in data["rows"]
            if row["model"] == model and row["labels"] and row.get("latency_ms", 1e9) <= deadline_ms}


def scenario_labels(llm, settings, dropped):
    """Measured labels from the classifier the Router would use in this scenario: the highest-priority
    classifier whose processor is allowed. `llm` maps classifier model id → {example id → labels}."""
    ranked = sorted((model for model in settings.models.values() if (model.auto or {}).get("classifier")),
                    key=lambda model: model.auto["classifier"]["priority"])
    for model in ranked:
        if model.provider not in dropped:
            return llm.get(model.id, {}), model.id
    return {}, None


def evaluate(split="evaluation", llm=None, weights=None, dominance=None):
    settings = Settings()
    models = settings.models
    policy = load_policy()
    if dominance:
        policy = {**policy, "dominance": dominance}
    usable = lambda model: model.enabled
    examples = dataset.load(split)
    cpu = CpuClassifier(weights) if weights else CpuClassifier()
    rng = random.Random(7)
    all_eligible = [model.id for model in models.values() if model.enabled]
    results = {"split": split, "examples": len(examples), "scenarios": {}}
    for scenario, setup in SCENARIOS.items():
        eligible = [model for model in all_eligible if models[model].provider not in setup["drop_providers"]]
        rows = {method: [] for method in METHODS}
        labels, classifier_model = scenario_labels(llm or {}, settings, setup["drop_providers"])
        for example in examples:
            profile = profile_for(example, settings, eligible, setup["budget"])
            oracle = rank(models, profile, truth(example), policy, NOW, settings, usable)
            oracle_model = models[oracle["candidates"][0]["model"]] if oracle["candidates"] else None
            oracle_cost = Decimal(oracle["candidates"][0]["expected_cost_usd"]) if oracle["candidates"] else None
            for method in METHODS:
                escalated = False
                if method in {"fixed_mid", "strongest", "random"}:
                    model = fixed_choice(method, models, profile, rng)
                    if model is not None and setup["budget"] < Decimal("0.05"):
                        # The fixed baselines ignore the budget; record a decline when even the minimum hold doesn't fit.
                        from auto.cost import minimum_hold
                        if minimum_hold(model, truth(example), profile, policy) > setup["budget"]:
                            model = None
                    requirements = None
                elif method == "oracle":
                    model, requirements = oracle_model, truth(example)
                else:
                    requirements, escalated = classify(method, cpu, example, profile, labels, policy)
                    decision = rank(models, profile, requirements, policy, NOW, settings, usable)
                    model = models[decision["candidates"][0]["model"]] if decision["candidates"] else None
                outcome = judge(example, model, models, profile, policy, settings, oracle_cost, setup["budget"])
                cost = expected_cost(model, truth(example), profile, policy, NOW, settings)["usd"] if model else None
                rows[method].append({"id": example.id, "lang": example.lang, "category": CATEGORY[example.task],
                                     "task": example.task, "difficulty": example.difficulty, "outcome": outcome,
                                     "escalated": escalated, "model": model.id if model else None,
                                     "oracle_model": oracle_model.id if oracle_model else None,
                                     "cost": str(cost) if cost is not None else None,
                                     "predicted": requirements.public() if requirements else None})
        results["scenarios"][scenario] = {method: summarize(rows[method]) | {"rows": rows[method]} for method in METHODS}
        results["scenarios"][scenario]["hybrid_measured"]["classifier"] = {"model": classifier_model, "labels": len(labels)}
    results["classifier"] = classifier_metrics(cpu, examples, settings)
    results["performance"] = performance(cpu, examples, settings, policy, all_eligible, usable, weights)
    results["llm_labels"] = {model: len(rows) for model, rows in (llm or {}).items()}
    return results


def summarize(rows):
    def rate(items, outcome):
        return round(sum(row["outcome"] == outcome for row in items) / max(1, len(items)), 3)

    def block(items):
        costs = [Decimal(row["cost"]) for row in items if row["cost"]]
        return {"n": len(items), "acceptable": rate(items, "acceptable"), "under": rate(items, "under"),
                "over": rate(items, "over"), "violation": rate(items, "violation"), "declined": rate(items, "declined"),
                "paid_classifier": round(sum(row["escalated"] for row in items) / max(1, len(items)), 3),
                "mean_cost_usd": format((sum(costs) / len(costs)).quantize(Decimal("0.000001")), "f") if costs else None}

    by_lang = {}
    by_category = {}
    for row in rows:
        by_lang.setdefault(row["lang"], []).append(row)
        by_category.setdefault(row["category"], []).append(row)
    return {"overall": block(rows), "language": {key: block(value) for key, value in sorted(by_lang.items())},
            "category": {key: block(value) for key, value in sorted(by_category.items())}}


def classifier_metrics(cpu, examples, settings):
    metrics = {"task": 0, "difficulty": 0, "difficulty_within_1": 0, "difficulty_under": 0, "search": 0,
               "search_required_recall": [0, 0], "output": 0, "language_id": 0, "language_id_n": 0,
               "escalated": 0, "confusion_task": {}}
    for example in examples:
        profile = profile_for(example, settings, [], None)
        probabilities = cpu.probabilities(profile)
        task = max(probabilities["task"], key=probabilities["task"].get)
        levels = probabilities["difficulty"]
        likely = max(levels, key=levels.get)
        requirements, _ = cpu.decide(profile, profile["language"])
        metrics["task"] += task == example.task
        if task != example.task:
            key = f"{example.task}->{task}"
            metrics["confusion_task"][key] = metrics["confusion_task"].get(key, 0) + 1
        metrics["difficulty"] += likely == example.difficulty
        metrics["difficulty_within_1"] += abs(likely - example.difficulty) <= 1
        metrics["difficulty_under"] += requirements.difficulty < example.difficulty
        metrics["search"] += requirements.search == example.search
        if example.search == "required":
            metrics["search_required_recall"][1] += 1
            metrics["search_required_recall"][0] += requirements.search == "required"
        metrics["output"] += requirements.output == example.output
        metrics["escalated"] += bool(requirements.escalation)
        if example.lang in {"en", "es", "ca"}:
            metrics["language_id_n"] += 1
            metrics["language_id"] += profile["language"] == example.lang
    n = len(examples)
    hit, total = metrics.pop("search_required_recall")
    out = {key: round(value / n, 3) for key, value in metrics.items() if isinstance(value, int) and not key.startswith("language")}
    out["search_required_recall"] = round(hit / max(1, total), 3)
    out["language_id"] = round(metrics["language_id"] / max(1, metrics["language_id_n"]), 3)
    out["confusion_task"] = dict(sorted(metrics["confusion_task"].items(), key=lambda item: -item[1]))
    out["meta"] = {key: cpu.meta.get(key) for key in ("version", "trained", "train_examples", "validation_examples", "thresholds", "validation")}
    return out


def performance(cpu, examples, settings, policy, eligible, usable, weights=None):
    weights = Path(weights) if weights else ROOT / "auto" / "weights.json"
    started = time.perf_counter()
    fresh = CpuClassifier(weights)
    load_ms = (time.perf_counter() - started) * 1000
    # Memory is measured on a second load: tracemalloc slows Python down, so it can't time the first.
    tracemalloc.start()
    CpuClassifier(weights)
    _, load_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    timings = []
    for _ in range(3):
        for example in examples:
            profile = profile_for(example, settings, eligible, Decimal("5"))
            started = time.perf_counter()
            requirements, probabilities = fresh.decide(profile, profile["language"])
            if requirements.escalation:
                requirements = fresh.conservative(requirements, probabilities)
            rank(settings.models, profile, requirements, policy, NOW, settings, usable)
            timings.append((time.perf_counter() - started) * 1000)
    timings.sort()
    return {"weights_bytes": weights.stat().st_size, "weights_load_ms": round(load_ms, 1),
            "weights_load_peak_mb": round(load_peak / 1e6, 1), "decisions": len(timings),
            "p50_ms": round(statistics.median(timings), 2), "p95_ms": round(timings[int(0.95 * len(timings)) - 1], 2),
            "max_ms": round(timings[-1], 2), "python": sys.version.split()[0]}


def print_summary(results):
    print(f"split={results['split']} examples={results['examples']}")
    for scenario, methods in results["scenarios"].items():
        print(f"\n== {scenario}")
        print("method".ljust(22), "accept under  over  viol  decl  paid  mean$")
        for method, data in methods.items():
            o = data["overall"]
            print(method.ljust(22), *(f"{o[key]:.3f}" for key in ("acceptable", "under", "over", "violation", "declined", "paid_classifier")), o["mean_cost_usd"])
    print("\nclassifier", {key: value for key, value in results["classifier"].items() if key not in {"meta", "confusion_task"}})
    print("confusions", results["classifier"]["confusion_task"])
    print("performance", results["performance"])
    for method in ("hybrid_measured", "degraded", "cpu_only"):
        data = results["scenarios"]["full"][method]
        print(f"\n{method} by language", {k: (v["acceptable"], v["under"], v["over"], v["declined"]) for k, v in data["language"].items()})
        print(f"{method} by category", {k: (v["acceptable"], v["under"], v["over"], v["declined"]) for k, v in data["category"].items()})


def main():
    split = sys.argv[sys.argv.index("--split") + 1] if "--split" in sys.argv else "evaluation"
    get = lambda name, default=None: sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default
    # --llm path:model:deadline_ms, repeatable: one measured label file per classifier.
    llm = {}
    for index, value in enumerate(sys.argv):
        if value == "--llm":
            path, model, deadline = sys.argv[index + 1].rsplit(":", 2) if sys.argv[index + 1].count(":") >= 2 else (
                sys.argv[index + 1], get("--llm-model", "anthropic/claude-haiku-5.5"), get("--deadline-ms", "1500"))
            llm[model] = load_llm(path, model, float(deadline))
    results = evaluate(split, llm, get("--weights"), get("--dominance"))
    print_summary(results)
    if "--json" in sys.argv:
        path = Path(sys.argv[sys.argv.index("--json") + 1])
        # Per-example rows are kept only for the production path, to keep the file reviewable.
        for scenario, methods in results["scenarios"].items():
            for method, data in methods.items():
                if not (scenario == "full" and method in {"hybrid_measured", "degraded", "cpu_only", "hybrid_oracle"}):
                    data.pop("rows")
        path.write_text(json.dumps(results, indent=1, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
