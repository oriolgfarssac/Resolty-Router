"""Qwen through Alibaba Cloud Model Studio: Frankfurt, EU-only inference, exact settlement."""

import json
from decimal import Decimal

from providers import openai_compatible
from test_gateway import AUTH, client, settings  # noqa: F401
from test_search import ANSWER, run

MODEL = "qwen/qwen3.8-flash"


def reply(usage):
    return [{"id": "q", "model": "qwen3.8-flash", "choices": [{"index": 0, "delta": {"reasoning_content": "Thinking."}}]},
            {"id": "q", "model": "qwen3.8-flash", "choices": [{"index": 0, "delta": {"content": ANSWER},
                                                                "finish_reason": "stop"}]},
            {"id": "q", "model": "qwen3.8-flash", "choices": [], "usage": usage}]


def test_qwen_runs_in_the_eu_workspace_with_reasoning_and_settles_cached_and_reasoning_tokens(settings, monkeypatch):
    usage = {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600,
             "prompt_tokens_details": {"cached_tokens": 20}, "completion_tokens_details": {"reasoning_tokens": 300}}
    quote, sent, frames, receipt = run(settings, monkeypatch, MODEL, reply(usage), count=0)
    # A short text prompt reserves its byte bound, plus the output and the whole reasoning budget.
    tokens = int(quote["quote"].split(".")[1])
    assert quote["input_token_basis"] == "byte_bound" and tokens < 1_000
    assert Decimal(quote["max_cost_usd"]) >= (tokens * Decimal("0.15") + (256 + 32_768) * Decimal("0.47")) / 1_000_000
    assert sent[0]["model"] == "qwen3.8-flash" and sent[0]["enable_thinking"] is True and sent[0]["thinking_budget"] == 32_768
    assert "tools" not in sent[0] and "enable_search" not in sent[0]
    # 80 uncached at $0.15, 20 cached at $0.016 and 500 output (reasoning included) at $0.47 per 1M tokens.
    assert receipt["billing_status"] == "actual", receipt
    assert Decimal(receipt["total_cost"]) == Decimal("0.00024732")
    text = "".join(choice["delta"].get("content") or "" for part in frames for choice in part.get("choices", []))
    assert text == ANSWER


def test_qwen_usage_beyond_the_quote_is_never_charged_blindly(settings, monkeypatch):
    # More input than the byte bound allowed: the reply stays pending instead of settling an unquoted amount.
    usage = {"prompt_tokens": 50_000, "completion_tokens": 10, "total_tokens": 50_010, "prompt_tokens_details": {"cached_tokens": 0}}
    _, _, _, receipt = run(settings, monkeypatch, MODEL, reply(usage), count=0)
    assert receipt["billing_status"] == "pending_reconciliation"


def test_qwen_catalog_entry_advertises_only_verified_capabilities(settings):
    with client(settings, lambda request: None) as api:
        entry = next(model for model in api.get("/v1/models", headers=AUTH).json()["data"]
                     if model["id"] == MODEL)
    assert entry["provider"] == "alibaba" and entry["provider_name"] == "Qwen" and entry["model_creator"] == "qwen"
    assert entry["architecture"]["input_modalities"] == ["text", "image"]
    assert entry["capabilities"]["reasoning"] is True and entry["capabilities"]["web_search"] is False
    assert entry["capabilities"]["tool_calling"] is False and entry["max_input_tokens"] == 983_616
    assert entry["pricing"]["prompt"] == str(Decimal("0.15") / 1_000_000)
    model = settings.models[MODEL]
    image = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}
    assert openai_compatible.bound_input(model, image) is None
    text = {"messages": [{"role": "user", "content": "Hola " * 10}]}
    assert openai_compatible.bound_input(model, text) >= len(json.dumps(text["messages"][0]).encode())
