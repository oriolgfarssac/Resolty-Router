"""Train the Auto CPU classifier on datasets/auto/train.txt and calibrate it on validation.txt only.

    .venv/Scripts/python.exe -m tools.auto_train

The held-out evaluation set is never read here. Output: auto/weights.json (weights, temperatures,
escalation thresholds and the validation metrics they were chosen with).
"""
import itertools
import math
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from auto import dataset  # noqa: E402
from auto.classifier import at_least  # noqa: E402
from auto.features import extract, language, vectorize  # noqa: E402
from auto.linear import Head, Model  # noqa: E402
from auto.taxonomy import DIFFICULTIES, OUTPUTS, SEARCH, TASKS  # noqa: E402

VERSION = "auto-cpu-1"
# Paid classification budget while tuning: the Phase 1 brief caps it at 40% and aims for 20%.
MAX_ESCALATION = 0.30
PRUNE = 0.05


def profile(example):
    return {"prompt": example.text, "attachments": example.attachments,
            "history": {"previous": example.previous} if example.previous else {}}


def vectors(examples):
    rows = []
    for example in examples:
        data = profile(example)
        data["language"] = language(example.text).split("+")[0]
        rows.append(vectorize(extract(data)))
    return rows


def weights_for(labels, power=0.5):
    counts = Counter(labels)
    total = len(labels)
    return {label: (total / (len(counts) * count)) ** power for label, count in counts.items()}


def train(examples):
    rows = vectors(examples)
    heads = {
        "task": Head(TASKS).fit(rows, [example.task for example in examples], class_weight=weights_for([e.task for e in examples])),
        "difficulty": Head(DIFFICULTIES).fit(rows, [example.difficulty for example in examples],
                                             class_weight=weights_for([e.difficulty for e in examples])),
        "search": Head(SEARCH).fit(rows, [example.search for example in examples], class_weight=weights_for([e.search for e in examples])),
        "output": Head(OUTPUTS).fit(rows, [example.output for example in examples], class_weight=weights_for([e.output for e in examples])),
    }
    return heads, rows


def predictions(model, rows):
    out = []
    for row in rows:
        predicted = model.predict(row)
        predicted["difficulty"] = {int(level): value for level, value in predicted["difficulty"].items()}
        out.append(predicted)
    return out


def escalated(probabilities, limits):
    task = max(probabilities["task"].values())
    levels = probabilities["difficulty"]
    likely = max(levels, key=levels.get)
    level = at_least(levels, limits["risk"])
    reasons = []
    if task < limits["task"]:
        reasons.append("task")
    if sum(value for key, value in levels.items() if key > likely) > limits["under"] or level - likely >= 2:
        reasons.append("difficulty")
    if limits["search_low"] <= probabilities["search"]["required"] < limits["search_high"]:
        reasons.append("search")
    non_text = 1 - probabilities["output"]["text"]
    if limits["output_low"] <= non_text < limits["output_high"]:
        reasons.append("output")
    return reasons, level


def decide(predicted, limits):
    """The labels the CPU path would route with (mirrors CpuClassifier.decide)."""
    task = max(predicted["task"], key=predicted["task"].get)
    level = at_least(predicted["difficulty"], limits["risk"])
    search = "required" if predicted["search"]["required"] >= limits["search_required"] else "other"
    output = max(predicted["output"], key=predicted["output"].get)
    if output != "text" and predicted["output"][output] < limits["output"]:
        output = "text"
    return task, level, search, output


def score(examples, probabilities, limits):
    """Validation outcome for one threshold set.

    A request the CPU path decides counts as a routing error when any label that changes which models
    qualify is wrong in the unsafe direction: the task, a lower level, a missed required search, or a
    missed file or image. Escalated requests go to the LLM classifier, so they are counted separately.
    """
    decided = errors = over = escalations = 0
    for example, predicted in zip(examples, probabilities):
        reasons, _ = escalated(predicted, limits)
        if reasons:
            escalations += 1
            continue
        decided += 1
        task, level, search, output = decide(predicted, limits)
        errors += (task != example.task or level < example.difficulty
                   or (example.search == "required" and search != "required")
                   or (example.output != "text" and output != example.output))
        over += level > example.acceptable[1]
    n = len(examples)
    return {"escalation": escalations / n, "decided_error": errors / n, "decided_over": over / n, "decided": decided}


def tune(examples, probabilities):
    grid = {
        "task": (0.5, 0.6, 0.7, 0.8, 0.9, 0.95),
        "under": (0.1, 0.2, 0.3, 0.4, 0.5),
        "risk": (0.1, 0.15, 0.2, 0.3),
        "search_low": (0.03, 0.05, 0.1, 0.2, 0.3),
        "search_high": (0.5, 0.7, 0.9),
        "search_required": (0.3, 0.4, 0.5),
        "output_low": (0.05, 0.1, 0.25),
    }
    best = None
    for values in itertools.product(*grid.values()):
        limits = dict(zip(grid, values), output_high=0.7, output=0.6, conservative_risk=0.05, task_alternative=1.01)
        if limits["search_low"] >= limits["search_high"]:
            continue
        result = score(examples, probabilities, limits)
        if result["escalation"] > MAX_ESCALATION:
            continue
        # Fewest routing errors on CPU-decided requests, then the least over-provisioning, then the least paid escalation.
        key = (result["decided_error"], round(0.3 * result["decided_over"], 4), result["escalation"])
        if best is None or key < best[0]:
            best = (key, limits, result)
    return best[1], best[2]


def accuracy(examples, probabilities, field):
    hits = sum(max(predicted[field], key=predicted[field].get) == getattr(example, field)
               for example, predicted in zip(examples, probabilities))
    return round(hits / len(examples), 3)


def main():
    training = dataset.load("train")
    validation = dataset.load("validation")
    problems = dataset.check_splits()
    if problems:
        raise SystemExit("Dataset split problems:\n" + "\n".join(problems))
    heads, _ = train(training)
    for head in heads.values():
        head.prune(PRUNE)
    validation_rows = vectors(validation)
    for name, head in heads.items():
        head.calibrate(validation_rows, [getattr(example, name) for example in validation])
    model = Model(heads)
    probabilities = predictions(model, validation_rows)
    limits, result = tune(validation, probabilities)
    model.meta = {
        "version": VERSION, "trained": date.today().isoformat(), "train_examples": len(training),
        "validation_examples": len(validation), "thresholds": limits,
        "validation": {"task_accuracy": accuracy(validation, probabilities, "task"),
                       "difficulty_accuracy": accuracy(validation, probabilities, "difficulty"),
                       "search_accuracy": accuracy(validation, probabilities, "search"),
                       "output_accuracy": accuracy(validation, probabilities, "output"),
                       **{key: round(value, 3) if isinstance(value, float) else value for key, value in result.items()}},
        "prune": PRUNE,
        "temperatures": {name: head.temperature for name, head in heads.items()},
    }
    model.save(ROOT / "auto" / "weights.json")
    print(model.meta)


if __name__ == "__main__":
    main()
