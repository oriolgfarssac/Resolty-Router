"""Train the Auto CPU classifier on the train split and calibrate and tune it on validation only.

    .venv/Scripts/python.exe -m tools.auto_train [--llm docs/auto-mode-v1-phase1-5-llm.json --llm-model openai/gpt-6-luna]
        [--deadline-ms 2500] [--out auto/weights.json]

Steps:
1. Fit the task, difficulty, search and output heads on train.
2. Error detector: out-of-fold predictions on train (5 folds by group) say where the CPU labels would
   change routing in the unsafe direction; a small head learns to spot those requests.
3. Temperature calibration of every head on validation.
4. Thresholds by coordinate descent on validation, scored by real routing outcomes. Escalated requests
   use the measured LLM labels when given (and only if the call beat the deadline), else the conservative
   fallback. The degraded path (no LLM) is scored too, so both stay safe.
The evaluation and holdout splits are never read.
"""
import json
import math
import sys
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from auto import dataset, decision  # noqa: E402
from auto.classifier import Requirements  # noqa: E402
from auto.features import extract, language, vectorize  # noqa: E402
from auto.linear import Head, Model  # noqa: E402
from auto.taxonomy import DIFFICULTIES, OUTPUTS, SEARCH, TASKS  # noqa: E402

VERSION = "auto-cpu-2"
PRUNE = 0.02
FOLDS = 5
MAX_ESCALATION = 0.35
HEADS = {"task": TASKS, "difficulty": DIFFICULTIES, "search": SEARCH, "output": OUTPUTS}


def argument(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def profile(example):
    data = {"prompt": example.text, "attachments": example.attachments,
            "history": {"previous": example.previous} if example.previous else {}}
    data["language"] = language(example.text).split("+")[0]
    return data


def class_weights(labels, power=0.5):
    counts = Counter(labels)
    return {label: (len(labels) / (len(counts) * count)) ** power for label, count in counts.items()}


def fit_heads(examples, bases):
    vectors = [vectorize(base) for base in bases]
    heads = {}
    for name, classes in HEADS.items():
        labels = [getattr(example, name) for example in examples]
        heads[name] = Head(classes).fit(vectors, labels, class_weight=class_weights(labels)).prune(PRUNE)
    return heads


def predict(heads, base):
    vector = vectorize(base)
    raw = {name: dict(zip(head.classes, head.probabilities(vector))) for name, head in heads.items()}
    raw["difficulty"] = {int(level): value for level, value in raw["difficulty"].items()}
    return raw


def out_of_fold(examples, bases, profiles):
    """Error-detector training rows from predictions on examples the heads were not trained on."""
    groups = sorted({example.group for example in examples})
    fold_of = {group: index % FOLDS for index, group in enumerate(groups)}
    rows = [None] * len(examples)
    for fold in range(FOLDS):
        inside = [i for i, example in enumerate(examples) if fold_of[example.group] != fold]
        heads = fit_heads([examples[i] for i in inside], [bases[i] for i in inside])
        for i, example in enumerate(examples):
            if fold_of[example.group] == fold:
                probabilities = predict(heads, bases[i])
                labels = decision.decide(probabilities, profiles[i], profiles[i]["language"], decision.DEFAULTS)
                rows[i] = (decision.meta_vector(probabilities, profiles[i], bases[i]),
                           "error" if decision.routing_error(labels, example) else "ok")
        print(f"fold {fold + 1}/{FOLDS} done", flush=True)
    return rows


def calibration_report(head, vectors, labels):
    """Validation log-loss and expected calibration error at a given temperature."""
    def measure(temperature):
        saved = head.temperature
        head.temperature = temperature
        loss, bins = 0.0, [[0, 0.0, 0] for _ in range(10)]
        for vector, label in zip(vectors, labels):
            probabilities = dict(zip(head.classes, head.probabilities(vector)))
            loss -= math.log(max(1e-12, probabilities[label]))
            top = max(probabilities, key=probabilities.get)
            cell = bins[min(9, int(probabilities[top] * 10))]
            cell[0] += 1
            cell[1] += probabilities[top]
            cell[2] += top == label
        head.temperature = saved
        ece = sum(abs(cell[1] - cell[2]) for cell in bins if cell[0]) / len(vectors)
        return {"log_loss": round(loss / len(vectors), 4), "ece": round(ece, 4)}
    return measure


class Simulator:
    """Routes validation requests under candidate thresholds; ranking results are memoised per label set."""

    def __init__(self, examples, profiles, probabilities, llm_labels):
        import os
        os.environ.setdefault("GATEWAY_ENV", "development")
        os.environ.setdefault("GATEWAY_API_TOKEN", "offline-evaluation")
        from config import Settings
        from tools import auto_eval
        self.eval = auto_eval
        self.settings = Settings()
        self.policy = auto_eval.load_policy()
        self.examples, self.profiles, self.probabilities, self.llm = examples, profiles, probabilities, llm_labels
        eligible = [model.id for model in self.settings.models.values() if model.enabled]
        self.routing = [auto_eval.profile_for(example, self.settings, eligible, auto_eval.SCENARIOS["full"]["budget"])
                        for example in examples]
        self.cache = {}

    def outcome(self, index, labels):
        from auto.rank import rank
        key = (index, labels.task, labels.difficulty, labels.search, labels.output)
        if key in self.cache:
            return self.cache[key]
        example, routing, models = self.examples[index], self.routing[index], self.settings.models
        usable = lambda model: model.enabled
        if (index, "oracle") not in self.cache:
            oracle = rank(models, routing, self.eval.truth(example), self.policy, self.eval.NOW, self.settings, usable)
            self.cache[(index, "oracle")] = Decimal(oracle["candidates"][0]["expected_cost_usd"]) if oracle["candidates"] else None
        chosen = rank(models, routing, labels, self.policy, self.eval.NOW, self.settings, usable)
        model = models[chosen["candidates"][0]["model"]] if chosen["candidates"] else None
        self.cache[key] = self.eval.judge(example, model, models, routing, self.policy, self.settings,
                                          self.cache[(index, "oracle")], None)
        return self.cache[key]

    def score(self, limits):
        hybrid, degraded, escalated = Counter(), Counter(), 0
        for index, example in enumerate(self.examples):
            probabilities, data = self.probabilities[index], self.profiles[index]
            labels = decision.decide(probabilities, data, data["language"], limits, probabilities.get("error"))
            fallback = labels
            if labels.escalation:
                escalated += 1
                fallback = decision.conservative(labels, probabilities, limits)
            degraded[self.outcome(index, fallback)] += 1
            final = fallback
            llm = self.llm.get(example.id) if labels.escalation else None
            if llm is not None:
                levels = probabilities["difficulty"]
                final = decision.merge_llm(labels, Requirements(**llm, language=data["language"], source="llm"),
                                           limits, max(levels, key=levels.get))
            hybrid[self.outcome(index, final)] += 1
        n = len(self.examples)
        return {"hybrid": {key: round(value / n, 3) for key, value in hybrid.items()},
                "degraded": {key: round(value / n, 3) for key, value in degraded.items()},
                "escalation": round(escalated / n, 3)}


def objective(result):
    """Lower is better. Under-provisioning weighs most; paid classification costs a little."""
    if result["escalation"] > MAX_ESCALATION:
        return float("inf")
    hybrid, degraded = result["hybrid"], result["degraded"]
    return (3 * hybrid.get("under", 0) + hybrid.get("over", 0)
            + 0.5 * (3 * degraded.get("under", 0) + degraded.get("over", 0)) + 0.1 * result["escalation"])


SEARCH_SPACE = {
    "decision": ["quantile", "loss"], "risk": [0.05, 0.1, 0.15, 0.2, 0.3], "loss_ratio": [1.5, 2, 3, 5],
    "level_cost": [0, 0.05, 0.15], "task": [0.4, 0.5, 0.6, 0.7, 0.8, 0.9], "under": [0.3, 0.4, 0.5, 0.6, 0.7],
    "search_low": [0.03, 0.05, 0.1, 0.2], "search_high": [0.4, 0.5, 0.7], "search_required": [0.3, 0.4, 0.5],
    "conservative_search": [0.2, 0.3, 0.5, 0.7], "conservative_risk": [0.03, 0.05, 0.1],
    "error": [0.3, 0.4, 0.5, 0.6, 0.7, 1.01], "follow_alpha": [0, 0.2, 0.4, 0.6], "llm_merge": ["llm", "safe"],
    "output_low": [0.05, 0.1, 0.2],
}


def tune(simulator):
    limits = dict(decision.DEFAULTS)
    best = objective(simulator.score(limits))
    for _ in range(3):
        improved = False
        for name, values in SEARCH_SPACE.items():
            for value in values:
                trial = {**limits, name: value}
                score = objective(simulator.score(trial))
                if score < best - 1e-9:
                    best, limits, improved = score, trial, True
        if not improved:
            break
    return limits, simulator.score(limits)


def load_llm(path, model, deadline_ms):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {row["id"]: row["labels"] for row in data["rows"]
            if row["model"] == model and row["labels"] and row.get("latency_ms", 1e9) <= deadline_ms}


def main():
    training, validation = dataset.load("train"), dataset.load("validation")
    problems = dataset.check_splits()
    if problems:
        raise SystemExit("Dataset split problems:\n" + "\n".join(problems))
    train_profiles = [profile(example) for example in training]
    train_bases = [extract(data) for data in train_profiles]
    heads = fit_heads(training, train_bases)
    print("heads trained", flush=True)
    rows = out_of_fold(training, train_bases, train_profiles)
    error_labels = [label for _, label in rows]
    error = Head(["ok", "error"]).fit([vector for vector, _ in rows], error_labels,
                                     class_weight=class_weights(error_labels, power=1.0)).prune(PRUNE)

    validation_profiles = [profile(example) for example in validation]
    validation_bases = [extract(data) for data in validation_profiles]
    vectors = [vectorize(base) for base in validation_bases]
    calibration = {}
    for name in HEADS:
        labels = [getattr(example, name) for example in validation]
        measure = calibration_report(heads[name], vectors, labels)
        before = measure(1.0)
        heads[name].calibrate(vectors, labels)
        calibration[name] = {"uncalibrated": before, "temperature": heads[name].temperature,
                             "calibrated": measure(heads[name].temperature)}
    probabilities = [predict(heads, base) for base in validation_bases]
    error_vectors = [decision.meta_vector(p, d, b) for p, d, b in zip(probabilities, validation_profiles, validation_bases)]
    error_targets = ["error" if decision.routing_error(decision.decide(p, d, d["language"], decision.DEFAULTS), example) else "ok"
                     for p, d, example in zip(probabilities, validation_profiles, validation)]
    measure = calibration_report(error, error_vectors, error_targets)
    before = measure(1.0)
    error.calibrate(error_vectors, error_targets)
    calibration["error"] = {"uncalibrated": before, "temperature": error.temperature, "calibrated": measure(error.temperature),
                            "train_error_rate": round(error_labels.count("error") / len(error_labels), 3),
                            "validation_error_rate": round(error_targets.count("error") / len(error_targets), 3)}
    for p, vector in zip(probabilities, error_vectors):
        p["error"] = dict(zip(error.classes, error.probabilities(vector)))["error"]
    heads["error"] = error

    llm_model = argument("--llm-model")
    deadline = float(argument("--deadline-ms", "2500"))
    llm_labels = load_llm(argument("--llm"), llm_model, deadline)
    simulator = Simulator(validation, validation_profiles, probabilities, llm_labels)
    limits, result = tune(simulator)
    model = Model(heads)
    model.meta = {
        "version": VERSION, "trained": date.today().isoformat(), "train_examples": len(training),
        "validation_examples": len(validation), "thresholds": limits, "prune": PRUNE,
        "tuned_with": {"llm_model": llm_model, "llm_labels": len(llm_labels), "deadline_ms": deadline,
                       "max_escalation": MAX_ESCALATION},
        "validation": result, "calibration": calibration,
    }
    model.save(argument("--out", str(ROOT / "auto" / "weights.json")))
    print(json.dumps({key: model.meta[key] for key in ("thresholds", "validation", "tuned_with", "calibration")}, indent=1))


if __name__ == "__main__":
    main()
