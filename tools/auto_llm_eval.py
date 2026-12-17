"""Paid, capped evaluation of the LLM classifiers on the synthetic validation set. Classification calls only.

    .venv/Scripts/python.exe -m tools.auto_llm_eval --limit-usd 0.10 [--env-file .env] [--split validation]
        [--models anthropic/claude-haiku-5.5,openai/gpt-6-luna] [--out docs/auto-mode-v1-phase1-5-llm.json]

Safety:
- Before every call, the call's worst case (whole message billed at the input rate, plus the full output
  allowance) is added to the money already spent. If that would pass the limit, the run stops.
- Spent money is the price of the usage the provider reports, or the worst case when it reports none.
- Only the classifier request runs: 160 output tokens at most, no tools, no search, no full answers.
- Keys are read from the environment (or --env-file) and never printed or written.
Both models classify the same examples, interleaved, so a stop leaves comparable sets.
"""
import asyncio
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TIMEOUT_SECONDS = 10.0  # Measurement timeout; production uses AUTO_CLASSIFIER_TIMEOUT_SECONDS (1.2 s).


CLASSIFIER_KEYS = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}


def load_env(path):
    """Loads only the two classifier provider keys; every other setting in the file is ignored."""
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            if key.strip() in CLASSIFIER_KEYS:
                os.environ[key.strip()] = value.strip().strip('"').strip("'")


def argument(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def worst_case(model, payload):
    """The most this call can cost: every byte of the request as an input token, plus the output allowance."""
    from auto.classifier import LLM_OUTPUT_TOKENS
    base = model.pricing["base"]
    input_tokens = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return (Decimal(input_tokens) * Decimal(base["input"]) + Decimal(LLM_OUTPUT_TOKENS) * Decimal(base["output"])) / Decimal(1_000_000)


async def classify(client, settings, model, example, language):
    from auto.classifier import call_for, read_reply
    from auto.taxonomy import DIFFICULTIES, OUTPUTS, SEARCH, TASKS
    from pricing import Usage, price_usage
    profile = {"prompt": example.text, "attachments": example.attachments, "language": language,
               "history": {"previous": example.previous} if example.previous else {}}
    url, headers, payload = call_for(model, settings, profile)
    started_at = datetime.now(timezone.utc)
    started = time.perf_counter()
    row = {"id": example.id, "model": model.id, "status": "ok", "labels": None, "cost_usd": None,
           "input_tokens": None, "output_tokens": None}
    try:
        response = await client.post(url, headers=headers, json=payload, timeout=TIMEOUT_SECONDS)
    except httpx.TimeoutException:
        row.update(status="timeout", latency_ms=round((time.perf_counter() - started) * 1000, 1))
        return row, None
    except httpx.HTTPError as error:
        row.update(status="network_error", error=type(error).__name__, latency_ms=round((time.perf_counter() - started) * 1000, 1))
        return row, None
    row["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    row["http_status"] = response.status_code
    if not response.is_success:
        # Error bodies can carry account details; keep only the provider's error type.
        try:
            row["error"] = (response.json().get("error") or {}).get("type")
        except ValueError:
            row["error"] = None
        row["status"] = "http_error"
        return row, None
    body = response.json()
    usage, text, complete = read_reply(model, body)
    cost = None
    if isinstance(usage, Usage):
        row["input_tokens"], row["output_tokens"] = usage.input, usage.output
        _, priced = price_usage(model, usage, started_at, datetime.now(timezone.utc), settings)
        cost = None if priced is None else Decimal(priced)
        row["cost_usd"] = None if cost is None else format(cost, "f")
    if not complete:
        row["status"] = "incomplete"
        return row, cost
    try:
        labels = json.loads(text)
        valid = (labels.get("task") in TASKS and labels.get("difficulty") in DIFFICULTIES
                 and labels.get("search") in SEARCH and labels.get("output") in OUTPUTS)
    except (ValueError, AttributeError):
        valid = False
    if not valid:
        row["status"] = "malformed"
        return row, cost
    row["labels"] = {key: labels[key] for key in ("task", "difficulty", "search", "output")}
    return row, cost


async def run(limit, split, model_ids, out):
    os.environ["GATEWAY_ENV"] = "development"
    os.environ["GATEWAY_API_TOKEN"] = "offline-evaluation"
    for name in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        os.environ.pop(name, None)
    from auto import dataset, features
    from config import Settings
    settings = Settings()
    models = []
    for model_id in model_ids:
        model = settings.models.get(model_id)
        if model is None or not settings.keys.get(model.provider):
            print(f"skip {model_id}: not in the registry or no key")
            continue
        models.append(model)
    examples = dataset.load(split)
    if "--only-escalated" in sys.argv:
        # Only requests the frozen CPU classifier would send to the LLM: the real production traffic.
        from auto.classifier import CpuClassifier
        cpu = CpuClassifier()
        chosen = []
        for example in examples:
            data = {"prompt": example.text, "attachments": example.attachments,
                    "history": {"previous": example.previous} if example.previous else {}}
            data["language"] = features.language(example.text).split("+")[0]
            if cpu.decide(data, data["language"])[0].escalation:
                chosen.append(example)
        print(f"{len(chosen)} of {len(examples)} {split} requests escalate under {cpu.meta.get('version')}")
        examples = chosen
    spent = Decimal(0)
    rows = []
    stopped = None
    async with httpx.AsyncClient(trust_env=False) as client:
        for example in examples:
            language = features.language(example.text).split("+")[0]
            for model in models:
                from auto.classifier import call_for
                profile = {"prompt": example.text, "attachments": example.attachments, "language": language,
                           "history": {"previous": example.previous} if example.previous else {}}
                ceiling = worst_case(model, call_for(model, settings, profile)[2])
                if spent + ceiling > limit:
                    stopped = f"limit: spent {spent} + next worst case {ceiling} > {limit}"
                    break
                row, cost = await classify(client, settings, model, example, language)
                spent += cost if cost is not None else (ceiling if row["status"] not in {"network_error"} else Decimal(0))
                rows.append(row)
            if stopped:
                break
    report = {"split": split, "only_escalated": "--only-escalated" in sys.argv, "limit_usd": str(limit), "spent_usd": format(spent, "f"), "stopped": stopped,
              "timeout_seconds": TIMEOUT_SECONDS, "production_deadline_seconds": 1.2,
              "models": summarize(rows, examples), "rows": rows}
    Path(out).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "rows"}, indent=1))


def summarize(rows, examples):
    truth = {example.id: example for example in examples}
    out = {}
    for model in sorted({row["model"] for row in rows}):
        mine = [row for row in rows if row["model"] == model]
        good = [row for row in mine if row["labels"]]
        latencies = sorted(row["latency_ms"] for row in mine if "latency_ms" in row and row["status"] in {"ok", "malformed", "incomplete"})
        costs = [Decimal(row["cost_usd"]) for row in mine if row["cost_usd"]]

        def accuracy(field):
            return round(sum(row["labels"][field] == getattr(truth[row["id"]], field) for row in good) / max(1, len(good)), 3)
        under = sum(row["labels"]["difficulty"] < truth[row["id"]].difficulty for row in good)
        required = [row for row in good if truth[row["id"]].search == "required"]
        out[model] = {
            "calls": len(mine), "valid": len(good),
            "status": {status: sum(row["status"] == status for row in mine) for status in sorted({row["status"] for row in mine})},
            "task_accuracy": accuracy("task"), "difficulty_accuracy": accuracy("difficulty"),
            "difficulty_within_1": round(sum(abs(row["labels"]["difficulty"] - truth[row["id"]].difficulty) <= 1 for row in good) / max(1, len(good)), 3),
            "difficulty_under": round(under / max(1, len(good)), 3),
            "search_accuracy": accuracy("search"),
            "search_required_recall": round(sum(row["labels"]["search"] == "required" for row in required) / max(1, len(required)), 3),
            "output_accuracy": accuracy("output"),
            "latency_p50_ms": round(statistics.median(latencies), 1) if latencies else None,
            "latency_p95_ms": latencies[max(0, int(0.95 * len(latencies)) - 1)] if latencies else None,
            "over_production_deadline": round(sum(value > 1200 for value in latencies) / max(1, len(latencies)), 3),
            "input_tokens_mean": round(statistics.mean(row["input_tokens"] for row in mine if row["input_tokens"]), 1) if any(row["input_tokens"] for row in mine) else None,
            "output_tokens_mean": round(statistics.mean(row["output_tokens"] for row in mine if row["output_tokens"]), 1) if any(row["output_tokens"] for row in mine) else None,
            "cost_usd_total": format(sum(costs), "f") if costs else "0",
            "cost_usd_mean": format(sum(costs) / len(costs), "f") if costs else None,
        }
    return out


def main():
    if "--env-file" in sys.argv:
        load_env(argument("--env-file", ".env"))
    limit = Decimal(argument("--limit-usd", "0.10"))
    if limit > Decimal("0.10"):
        raise SystemExit("The approved limit is $0.10.")
    model_ids = argument("--models", "anthropic/claude-haiku-5.5,openai/gpt-6-luna").split(",")
    asyncio.run(run(limit, argument("--split", "validation"), model_ids, argument("--out", str(ROOT / "docs" / "auto-mode-v1-phase1-5-llm.json"))))


if __name__ == "__main__":
    main()
