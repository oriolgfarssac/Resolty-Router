"""Propose Auto quality profiles from the public benchmark snapshot and write them into models.json.

    .venv/Scripts/python.exe -m tools.auto_profiles [--write] [--table docs/auto-mode-v1-model-profiles.md]

Every profile this writes has status "benchmark_prior": an estimate from public benchmarks, not a
Resolty evaluation. Production Auto ignores it unless a profile is promoted to "evaluated" after the
Phase 3 evaluation. Profiles already marked founder_provisional or evaluated are never overwritten.

Rules (auto-profiles-2). Each task level comes from the most direct evidence available, and carries a
confidence that says how direct it is. A task without evidence gets level 0 (never selected for it).
- Language tasks (conversation, writing, transform, support, creative): LMArena text, banded by the gap
  to the best current model (≤45 Elo → 4, ≤105 → 3, ≤165 → 2, else 1). Arena measures general chat
  preference, mostly in English: confidence medium. Level 4 also needs reasoning level ≥ 3, because
  frontier writing tasks (strategic plans, investor letters) need more than style.
- Maths and reasoning: FrontierMath (0.50 / 0.75 / 0.88), confidence high; without it GPQA Diamond,
  capped at 3 because it saturates near the top, confidence medium.
- Coding: SWE-bench Verified (0.70 / 0.78 / 0.84), confidence high. Without it, the reasoning level at
  confidence low, capped at 3 unless the model is a frontier generalist (FrontierMath ≥ 0.88 and language
  level ≥ 3): reasoning helps with code but is not a coding measurement.
- Research: SimpleQA Verified (0.40 / 0.55 / 0.70) for factual accuracy, confidence medium. No proxy.
- Document analysis: the lower of the language and reasoning levels, confidence low.
- Data analysis: the reasoning level, capped at 3 unless coding is 4, confidence low.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SNAPSHOT = ROOT / "datasets" / "benchmarks" / "snapshot.json"
REGISTRY = ROOT / "models.json"
RULES = "auto-profiles-2"
LANGUAGE_TASKS = ("conversation", "writing", "transform", "support", "creative")
# The registry's classifier models, in priority order, chosen from the Phase 1.5 measurements.
# Deadlines from the measured latency: Haiku answered 97.5% of calls within 1.5 s, Luna 96% within 2.5 s.
CLASSIFIERS = {"anthropic/claude-haiku-5.5": {"priority": 1, "timeout_ms": 1500},
               "openai/gpt-6-luna": {"priority": 2, "timeout_ms": 2500}}


def band(value, edges):
    """Level 1–4 from ascending thresholds for levels 2, 3 and 4."""
    return 1 + sum(value >= edge for edge in edges)


def profile_for(scores, best_arena):
    levels, confidence, basis = {}, {}, {}
    frontier, gpqa = scores.get("frontiermath"), scores.get("gpqa_diamond")
    if frontier is not None:
        reasoning, reasoning_confidence, reasoning_basis = band(frontier, (0.5, 0.75, 0.88)), "high", f"frontiermath {frontier:.2f}"
    elif gpqa is not None:
        reasoning, reasoning_confidence, reasoning_basis = min(3, band(gpqa, (0.80, 0.88, 2))), "medium", f"gpqa_diamond {gpqa:.2f} (capped at 3)"
    else:
        reasoning, reasoning_confidence, reasoning_basis = 0, "none", "no reasoning benchmark"
    levels["math_reasoning"], confidence["math_reasoning"], basis["math_reasoning"] = reasoning, reasoning_confidence, reasoning_basis

    arena = scores.get("arena_text")
    if arena is not None:
        gap = best_arena - arena
        language = 4 if gap <= 45 else 3 if gap <= 105 else 2 if gap <= 165 else 1
        note = f"arena_text {arena:.0f} ({gap:.0f} below best)"
        if language == 4 and reasoning < 3:
            language, note = 3, note + "; level 4 needs reasoning ≥ 3"
        for task in LANGUAGE_TASKS:
            levels[task], confidence[task], basis[task] = language, "medium", note
    else:
        language = 0
        for task in LANGUAGE_TASKS:
            levels[task], confidence[task], basis[task] = 0, "none", "no arena_text score"

    # Only six models have a SWE-bench score and none reaches the expert band, so without this no model
    # could take a level-4 coding or data request. A frontier generalist (FrontierMath ≥ 0.88 and language
    # level ≥ 3) may reach level 4 by proxy, always at low confidence.
    frontier_generalist = reasoning == 4 and reasoning_confidence == "high" and language >= 3
    swe = scores.get("swe_bench_verified")
    if swe is not None:
        levels["coding"], confidence["coding"], basis["coding"] = band(swe, (0.70, 0.78, 0.84)), "high", f"swe_bench_verified {swe:.2f}"
    elif reasoning:
        cap = 4 if frontier_generalist else 3
        levels["coding"], confidence["coding"], basis["coding"] = min(cap, reasoning), "low", f"reasoning proxy, capped at {cap} (no SWE-bench score)"
    else:
        levels["coding"], confidence["coding"], basis["coding"] = 0, "none", "no coding or reasoning benchmark"

    simpleqa = scores.get("simpleqa_verified")
    if simpleqa is not None:
        levels["research"], confidence["research"], basis["research"] = band(simpleqa, (0.40, 0.55, 0.70)), "medium", f"simpleqa_verified {simpleqa:.2f}"
    else:
        levels["research"], confidence["research"], basis["research"] = 0, "none", "no simpleqa_verified score"

    if language and reasoning:
        levels["document_analysis"], confidence["document_analysis"], basis["document_analysis"] = min(language, reasoning), "low", "lower of language and reasoning"
    else:
        levels["document_analysis"], confidence["document_analysis"], basis["document_analysis"] = 0, "none", "needs language and reasoning evidence"
    cap = 4 if levels["coding"] == 4 else 3
    levels["data_analysis"] = min(cap, reasoning)
    confidence["data_analysis"] = "low" if reasoning else "none"
    basis["data_analysis"] = f"reasoning, capped at {cap}" if reasoning else "no reasoning benchmark"
    return levels, confidence, basis


def propose():
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    scores = {}
    for row in snapshot["rows"]:
        scores.setdefault(row["model_id"], {})[row["benchmark"]] = row["score"]
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    enabled = {entry["id"] for entry in registry if entry.get("enabled")}
    best_arena = max(values["arena_text"] for model, values in scores.items() if "arena_text" in values and model in enabled)
    proposals = {}
    for entry in registry:
        current = entry.get("auto") or {}
        keep = current.get("status") in {"founder_provisional", "evaluated"}
        profile = dict(current) if keep else {}
        if not keep:
            levels, confidence, basis = profile_for(scores.get(entry["id"], {}), best_arena)
            if any(levels.values()):
                profile = {"status": "benchmark_prior", "levels": levels, "confidence": confidence,
                           "basis": {"rules": RULES, "snapshot": snapshot["sources"]["arena"]["data_date"],
                                     "tasks": basis, "evaluation": None}}
            proposals[entry["id"]] = profile
        profile.pop("classifier", None)
        if entry["id"] in CLASSIFIERS:
            profile["classifier"] = dict(CLASSIFIERS[entry["id"]])
        if profile:
            entry["auto"] = profile
        else:
            entry.pop("auto", None)
    return registry, proposals, scores


def table(registry, scores):
    short = {"conversation": "conv", "writing": "write", "transform": "xform", "support": "supp", "creative": "creat",
             "coding": "code", "math_reasoning": "math", "research": "rsrch", "document_analysis": "doc", "data_analysis": "data"}
    mark = {"high": "", "medium": "·", "low": "?", "none": "–"}
    lines = ["| Model | Enabled | Capabilities | Arena | FM | GPQA | SWE | SimpleQA | " + " | ".join(short.values()) + " |",
             "|---|---|---|---|---|---|---|---|" + "---|" * len(short)]
    for entry in registry:
        auto = entry.get("auto") or {}
        levels, confidence = auto.get("levels") or {}, auto.get("confidence") or {}
        s = scores.get(entry["id"], {})
        value = lambda key, fmt: format(s[key], fmt) if key in s else "—"
        caps = ", ".join(c for c in entry.get("capabilities", []) if c != "text")
        cells = [f"{levels[task]}{mark[confidence.get(task, 'none')]}" if levels else "—" for task in short]
        lines.append(f"| {entry['name']} | {'yes' if entry.get('enabled') else 'no'} | {caps} | {value('arena_text', '.0f')} | "
                     f"{value('frontiermath', '.2f')} | {value('gpqa_diamond', '.2f')} | {value('swe_bench_verified', '.2f')} | "
                     f"{value('simpleqa_verified', '.2f')} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main():
    registry, proposals, scores = propose()
    for model, profile in proposals.items():
        levels = profile.get("levels")
        print(model.ljust(32), " ".join(f"{k[:5]}={v}" for k, v in levels.items()) if levels else "no evidence")
    if "--write" in sys.argv:
        REGISTRY.write_text(json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("models.json updated")
    if "--table" in sys.argv:
        path = Path(sys.argv[sys.argv.index("--table") + 1])
        path.write_text(table(registry, scores) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
