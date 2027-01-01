"""Multilingual routing regression: the same request in English, Spanish and Catalan should route the same.

    .venv/Scripts/python.exe -m tools.auto_multilingual [--split multilingual] [--weights auto/weights.json] [--json out.json]
    .venv/Scripts/python.exe -m tools.auto_multilingual --compare before.json after.json

Offline, no network, no paid calls. For every example it runs the production decision path without the LLM
classifier (what the Router does when classification is unavailable, and what it starts from otherwise) and the
real ranking, with the "full" scenario of tools/auto_eval.py. It reports:
- outcomes against the labels: acceptable, under-provisioned, unnecessary escalation (tools/auto_eval.py judge);
- search: required without need (the label says none), and missed (the label says required);
- how many requests would go to the paid LLM classifier;
- estimated cost per request (USD, the Router's own estimate for the labelled need);
- consistency: groups whose three languages get a different difficulty, search, output, task family or model.
"""
import json
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import auto_eval  # noqa: E402  (sets the offline environment)
from auto import dataset  # noqa: E402
from auto.classifier import CpuClassifier  # noqa: E402
from auto.cost import expected_cost  # noqa: E402
from auto.decision import TASK_GROUP  # noqa: E402
from auto.rank import rank  # noqa: E402
from auto.route import load_policy  # noqa: E402
from config import Settings  # noqa: E402

SEARCH = {"n": "none", "o": "optional", "r": "required", "none": "none", "optional": "optional", "required": "required"}


def run(split, weights=None):
    settings = Settings()
    models, policy = settings.models, load_policy()
    usable = lambda model: model.enabled
    cpu = CpuClassifier(weights) if weights else CpuClassifier()
    eligible = [model.id for model in models.values() if model.enabled]
    budget = auto_eval.SCENARIOS["full"]["budget"]
    rows = []
    for example in dataset.load(split):
        profile = auto_eval.profile_for(example, settings, eligible, budget)
        oracle = rank(models, profile, auto_eval.truth(example), policy, auto_eval.NOW, settings, usable)
        oracle_cost = Decimal(oracle["candidates"][0]["expected_cost_usd"]) if oracle["candidates"] else None
        requirements, probabilities = cpu.decide(profile, profile["language"])
        decision = rank(models, profile, requirements, policy, auto_eval.NOW, settings, usable)
        model = models[decision["candidates"][0]["model"]] if decision["candidates"] else None
        outcome = auto_eval.judge(example, model, models, profile, policy, settings, oracle_cost, budget)
        cost = expected_cost(model, auto_eval.truth(example), profile, policy, auto_eval.NOW, settings)["usd"] if model else None
        rows.append({
            "id": example.id, "group": example.group, "lang": example.lang, "text": example.text,
            "label": {"task": example.task, "difficulty": example.difficulty, "search": SEARCH[example.search], "output": example.output},
            "predicted": {"task": requirements.task, "difficulty": requirements.difficulty, "search": requirements.search,
                          "output": requirements.output},
            "search_probability": round(probabilities["search"]["required"], 3),
            "escalation": requirements.escalation, "model": model.id if model else None, "outcome": outcome,
            "cost_usd": str(cost) if cost is not None else None,
        })
    return {"split": split, "rows": rows, "summary": summarize(rows)}


def summarize(rows):
    count = len(rows) or 1
    rate = lambda predicate: round(sum(1 for row in rows if predicate(row)) / count, 3)
    groups = defaultdict(list)
    for row in rows:
        groups[row["group"]].append(row)
    multi = {group: items for group, items in groups.items() if len({item["lang"] for item in items}) > 1}
    differs = lambda key: sorted(group for group, items in multi.items() if len({key(item) for item in items}) > 1)
    costs = [Decimal(row["cost_usd"]) for row in rows if row["cost_usd"] is not None]
    return {
        "examples": len(rows),
        "acceptable": rate(lambda row: row["outcome"] == "acceptable"),
        "under": rate(lambda row: row["outcome"] == "under"),
        "over": rate(lambda row: row["outcome"] == "over"),
        "escalated": rate(lambda row: bool(row["escalation"])),
        "search_required_without_need": rate(lambda row: row["predicted"]["search"] == "required" and row["label"]["search"] == "none"),
        "search_missed": rate(lambda row: row["label"]["search"] == "required" and row["predicted"]["search"] != "required"),
        "difficulty_exact": rate(lambda row: row["predicted"]["difficulty"] == row["label"]["difficulty"]),
        "difficulty_under": rate(lambda row: row["predicted"]["difficulty"] < row["label"]["difficulty"]),
        "mean_cost_usd": str(round(sum(costs) / len(costs), 6)) if costs else None,
        "by_language": {lang: {
            "acceptable": round(sum(1 for row in rows if row["lang"] == lang and row["outcome"] == "acceptable")
                                / max(1, sum(1 for row in rows if row["lang"] == lang)), 3),
            "mean_difficulty": round(sum(row["predicted"]["difficulty"] for row in rows if row["lang"] == lang)
                                     / max(1, sum(1 for row in rows if row["lang"] == lang)), 3),
            "search_required": sum(1 for row in rows if row["lang"] == lang and row["predicted"]["search"] == "required"),
            "mean_cost_usd": str(round(sum(Decimal(row["cost_usd"]) for row in rows if row["lang"] == lang and row["cost_usd"])
                                       / max(1, sum(1 for row in rows if row["lang"] == lang and row["cost_usd"])), 6)),
        } for lang in sorted({row["lang"] for row in rows})},
        "groups": len(multi),
        "inconsistent": {
            "difficulty": differs(lambda row: row["predicted"]["difficulty"]),
            "search": differs(lambda row: row["predicted"]["search"]),
            "output": differs(lambda row: row["predicted"]["output"]),
            "task_family": differs(lambda row: TASK_GROUP[row["predicted"]["task"]]),
            "model": differs(lambda row: row["model"]),
        },
    }


def show(summary, title):
    print(f"== {title}: {summary['examples']} examples, {summary['groups']} multilingual groups")
    for key in ("acceptable", "under", "over", "escalated", "search_required_without_need", "search_missed",
                "difficulty_exact", "difficulty_under", "mean_cost_usd"):
        print(f"  {key:30} {summary[key]}")
    for lang, data in summary["by_language"].items():
        print(f"  {lang}: {data}")
    for key, groups in summary["inconsistent"].items():
        print(f"  inconsistent {key:12} {len(groups):3}  {' '.join(groups)}")


def compare(before_path, after_path):
    before, after = (json.loads(Path(path).read_text(encoding="utf-8")) for path in (before_path, after_path))
    show(before["summary"], "before")
    show(after["summary"], "after")
    old = {row["id"]: row for row in before["rows"]}
    print("== changed decisions")
    for row in after["rows"]:
        prior = old.get(row["id"])
        if not prior:
            continue
        fields = [key for key in ("predicted", "model", "outcome") if prior[key] != row[key]]
        if fields:
            print(f"  {row['id']:16} {prior['outcome']:>10} -> {row['outcome']:<10} "
                  f"{prior['predicted']} {prior['model']} -> {row['predicted']} {row['model']} | {row['text'][:70]}")


def main():
    if "--compare" in sys.argv:
        index = sys.argv.index("--compare")
        return compare(sys.argv[index + 1], sys.argv[index + 2])
    split = sys.argv[sys.argv.index("--split") + 1] if "--split" in sys.argv else "multilingual"
    result = run(split, sys.argv[sys.argv.index("--weights") + 1] if "--weights" in sys.argv else None)
    show(result["summary"], split)
    if "--json" in sys.argv:
        Path(sys.argv[sys.argv.index("--json") + 1]).write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
