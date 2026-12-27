"""Auto quality profiles stored in models.json, one `auto` block per model.

status:
  benchmark_prior     derived from public benchmarks by tools/auto_profiles.py; an estimate, not verified
  founder_provisional set by a founder for testing; not verified
  evaluated           backed by Resolty's own evaluation (Phase 3); the only status production Auto uses
"""
from auto.taxonomy import TASKS

STATUSES = ("benchmark_prior", "founder_provisional", "evaluated")
# How directly the evidence measures each task: "high" a task-specific benchmark, "medium" a related one,
# "low" a proxy or a combination, "none" no evidence (level 0, never selected for that task).
CONFIDENCE = ("high", "medium", "low", "none")
MODES = {"evaluated": {"evaluated"}, "provisional": set(STATUSES)}


def validate(model_id, auto):
    if auto is None:
        return
    if not isinstance(auto, dict) or set(auto) - {"status", "levels", "confidence", "languages", "basis", "classifier", "notes"}:
        raise ValueError(f"Invalid auto profile for {model_id}")
    if "levels" in auto:
        levels = auto["levels"]
        if auto.get("status") not in STATUSES or set(levels) != set(TASKS) or any(
                type(value) is not int or not 0 <= value <= 4 for value in levels.values()):
            raise ValueError(f"Invalid auto levels for {model_id}")
        confidence = auto.get("confidence", {})
        if not isinstance(confidence, dict) or set(confidence) - set(TASKS) or any(value not in CONFIDENCE for value in confidence.values()):
            raise ValueError(f"Invalid auto confidence for {model_id}")
        languages = auto.get("languages", {})
        if not isinstance(languages, dict) or any(lang not in {"en", "es", "ca"} or value not in {-2, -1, 0} for lang, value in languages.items()):
            raise ValueError(f"Invalid auto language adjustments for {model_id}")
        if auto["status"] == "evaluated" and not (auto.get("basis") or {}).get("evaluation"):
            raise ValueError(f"{model_id} is marked evaluated without an evaluation reference")
    classifier = auto.get("classifier")
    if classifier is not None and (not isinstance(classifier, dict) or set(classifier) - {"priority", "timeout_ms"}
                                   or type(classifier.get("priority")) is not int
                                   or type(classifier.get("timeout_ms", 1000)) is not int
                                   or not 200 <= classifier.get("timeout_ms", 1000) <= 5000):
        raise ValueError(f"Invalid classifier configuration for {model_id}")


def in_pool(model, mode):
    """Previews keep their profiles (ready for when they become generally available) but stay out of Auto."""
    auto = model.auto or {}
    return not model.preview and "levels" in auto and auto.get("status") in MODES[mode]


def level(model, task, language):
    auto = model.auto or {}
    if "levels" not in auto:
        return 0
    return auto["levels"][task] + auto.get("languages", {}).get(language, 0)


def confidence(model, task):
    return ((model.auto or {}).get("confidence") or {}).get(task, "low" if level(model, task, "en") else "none")


def status(model):
    return (model.auto or {}).get("status")
