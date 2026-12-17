"""Propose Auto quality profiles from the public benchmark snapshot and write them into models.json.

    .venv/Scripts/python.exe -m tools.auto_profiles [--write]

Every profile this writes has status "benchmark_prior": an estimate from public benchmarks, not a
Resolty evaluation. Production Auto ignores it unless a profile is promoted to "evaluated" after the
Phase 3 evaluation. Models with too little benchmark coverage get no levels and stay out of Auto.
Profiles already marked founder_provisional or evaluated are never overwritten.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "datasets" / "benchmarks" / "snapshot.json"
REGISTRY = ROOT / "models.json"
# The registry's classifier models, in priority order (Phase 1 decision: Anthropic and OpenAI only).
CLASSIFIERS = {"anthropic/claude-haiku-5.5": 1, "openai/gpt-6-luna": 2}


def band(value, edges):
    """Level 1–4 from ascending thresholds for levels 2, 3 and 4."""
    return 1 + sum(value >= edge for edge in edges)


def levels_for(scores):
    arena = scores.get("arena_text")
    frontier = scores.get("frontiermath")
    gpqa = scores.get("gpqa_diamond")
    simpleqa = scores.get("simpleqa_verified")
    swe = scores.get("swe_bench_verified")
    if arena is None or (frontier is None and gpqa is None):
        return None, "insufficient benchmark coverage"
    writing = band(arena, (1385, 1450, 1495))
    if frontier is not None:
        reasoning = band(frontier, (0.5, 0.75, 0.88))
    else:
        # GPQA alone saturates near the top, so it can't support the expert level.
        reasoning = min(3, band(gpqa, (0.80, 0.88, 2)))
    # Current models have no SWE-bench Verified scores in the snapshot; FrontierMath stands in, marked as a proxy.
    coding = band(swe, (0.70, 0.78, 0.84)) if swe is not None else min(reasoning, band(frontier or 0, (0.6, 0.8, 0.9)))
    research = band(simpleqa, (0.40, 0.55, 0.70)) if simpleqa is not None else min(2, reasoning)
    document = max(1, min(4, (writing + reasoning) // 2))
    data = max(1, min(4, (reasoning + coding) // 2))
    levels = {"conversation": writing, "writing": writing, "transform": writing, "support": writing,
              "creative": writing, "coding": coding, "math_reasoning": reasoning, "research": research,
              "document_analysis": document, "data_analysis": data}
    basis = ["arena_text → conversation, writing, transform, support, creative",
             ("frontiermath" if frontier is not None else "gpqa_diamond (capped at 3)") + " → math_reasoning",
             "swe_bench_verified → coding" if swe is not None else "frontiermath proxy → coding (no current SWE-bench score)",
             "simpleqa_verified → research" if simpleqa is not None else "reasoning proxy → research (capped at 2)",
             "mean of writing and reasoning → document_analysis", "mean of reasoning and coding → data_analysis"]
    return levels, basis


def propose():
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    scores = {}
    for row in snapshot["rows"]:
        scores.setdefault(row["model_id"], {})[row["benchmark"]] = row["score"]
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    report = []
    for entry in registry:
        current = entry.get("auto") or {}
        keep = current.get("status") in {"founder_provisional", "evaluated"}
        profile = {} if not keep else dict(current)
        if not keep:
            levels, basis = levels_for(scores.get(entry["id"], {}))
            if levels:
                profile = {"status": "benchmark_prior", "levels": levels,
                           "basis": {"snapshot": snapshot["sources"]["arena"]["data_date"], "method": basis,
                                     "evaluation": None}}
            report.append((entry["id"], levels or basis))
        if entry["id"] in CLASSIFIERS:
            profile["classifier"] = {"priority": CLASSIFIERS[entry["id"]]}
        if profile:
            entry["auto"] = profile
        else:
            entry.pop("auto", None)
    return registry, report


def main():
    registry, report = propose()
    for model, result in report:
        print(model.ljust(32), result if isinstance(result, str) else " ".join(f"{k[:5]}={v}" for k, v in result.items()))
    if "--write" in sys.argv:
        REGISTRY.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        print("models.json updated")


if __name__ == "__main__":
    main()
