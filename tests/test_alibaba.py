"""Qwen through Alibaba Cloud Model Studio: Frankfurt, EU-only inference, exact settlement."""

import json
from datetime import datetime, timezone
from decimal import Decimal

from providers import openai_compatible
import pytest

from config import Settings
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
    assert sent[0]["max_completion_tokens"] == 256 + 32_768 and "max_tokens" not in sent[0]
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
    assert entry["provider"] == "alibaba" and entry["provider_name"] == "Alibaba Cloud" and entry["model_creator"] == "qwen"
    assert entry["architecture"]["input_modalities"] == ["text", "image"]
    assert entry["capabilities"]["reasoning"] is True and entry["capabilities"]["web_search"] is False
    assert entry["capabilities"]["tool_calling"] is False and entry["max_input_tokens"] == 983_616
    assert entry["pricing"]["prompt"] == str(Decimal("0.15") / 1_000_000)
    model = settings.models[MODEL]
    image = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}
    assert openai_compatible.bound_input(model, image) is None
    text = {"messages": [{"role": "user", "content": "Hola " * 10}]}
    assert openai_compatible.bound_input(model, text) >= len(json.dumps(text["messages"][0]).encode())


GLOBAL = ["qwen/qwen3.8-max", "qwen/qwen3.7-plus", "moonshotai/kimi-k3.1-pro", "moonshotai/kimi-k3", "z-ai/glm-5.4"]


@pytest.mark.parametrize("model_id", GLOBAL)
def test_global_scope_models_use_the_global_workspace_and_a_hard_reasoning_cap(settings, monkeypatch, model_id):
    model = settings.models[model_id]
    assert model.scope == "global" and model.routing_allowed and settings.usable(model, datetime.now(timezone.utc))
    usage = {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600,
             "prompt_tokens_details": {"cached_tokens": 20}, "completion_tokens_details": {"reasoning_tokens": 300}}
    frames = [{**part, "model": model.native} for part in reply(usage)]
    quote, sent, _, receipt = run(settings, monkeypatch, model_id, frames, count=0)
    body = sent[0]
    assert body["model"] == model.native
    family = model.native.split("-", 1)[0]
    if family == "glm":
        # GLM-5.4 documents no reasoning cap: its whole output limit is reserved as the thinking bound.
        assert body["max_tokens"] == 256 and model.thinking_bound == model.max_output and "enable_thinking" not in body
    else:
        assert body["max_completion_tokens"] == 256 + model.thinking_bound and "max_tokens" not in body
        if family == "kimi":
            assert body["reasoning_effort"] == "high" and "thinking_budget" not in body
        else:
            assert body["enable_thinking"] is True and body["thinking_budget"] == model.thinking_bound
    rates = model.pricing["base"]
    expected = (80 * Decimal(rates["input"]) + 20 * Decimal(rates["cache_read"]) + 500 * Decimal(rates["output"])) / 1_000_000
    assert receipt["billing_status"] == "actual", receipt
    assert Decimal(receipt["total_cost"]) == expected
    assert Decimal(quote["max_cost_usd"]) >= (256 + model.thinking_bound) * Decimal(rates["output"]) / 1_000_000


def test_global_scope_needs_its_own_workspace_and_key(settings, monkeypatch):
    calls = []

    def endpoint(request):
        calls.append(request)
        return None

    model = settings.models["moonshotai/kimi-k3"]
    url, headers, _ = openai_compatible.request_for(model, {"messages": [], "stream": True}, 10, settings)
    assert url.startswith("https://llm-global.eu-central-1.maas.aliyuncs.com/")
    assert headers["Authorization"] == "Bearer alibaba-global-server-key"
    eu = settings.models[MODEL]
    url, headers, _ = openai_compatible.request_for(eu, {"messages": [], "stream": True}, 10, settings)
    assert url.startswith("https://llm-example.eu-central-1.") and headers["Authorization"] == "Bearer alibaba-server-key"
    now = datetime.now(timezone.utc)
    settings.dashscope_global_key = None
    assert settings.configuration_status(model, now) == "credential_missing" and settings.usable(eu, now)
    settings.dashscope_global_key = "k"
    settings.dashscope_global_workspace = ""
    assert settings.configuration_status(model, now) == "configuration_incomplete" and settings.usable(eu, now)
    assert not any(m.scope == "global" and m.provider != "alibaba" for m in Settings().models.values())
