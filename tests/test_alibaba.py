"""Alibaba Cloud Model Studio (Frankfurt, Global scope): exact settlement."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import base64

from providers import alibaba, openai_compatible
import pytest

from test_gateway import AUTH, client, settings  # noqa: F401
from test_search import ANSWER, NOW, run

MODEL = "qwen/qwen3.8-flash"


def reply(usage):
    return [{"id": "q", "model": "qwen3.8-flash", "choices": [{"index": 0, "delta": {"reasoning_content": "Thinking."}}]},
            {"id": "q", "model": "qwen3.8-flash", "choices": [{"index": 0, "delta": {"content": ANSWER},
                                                                "finish_reason": "stop"}]},
            {"id": "q", "model": "qwen3.8-flash", "choices": [], "usage": usage}]


def test_qwen_runs_with_reasoning_and_settles_cached_and_reasoning_tokens(settings, monkeypatch):
    usage = {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600,
             "prompt_tokens_details": {"cached_tokens": 20}, "completion_tokens_details": {"reasoning_tokens": 300}}
    quote, sent, frames, receipt = run(settings, monkeypatch, MODEL, reply(usage), count=0, max_searches=0)
    # A short text prompt reserves its byte bound, plus the output and the whole reasoning budget.
    tokens = int(quote["quote"].split(".")[1])
    assert quote["input_token_basis"] == "byte_bound" and tokens < 1_000
    assert Decimal(quote["max_cost_usd"]) >= (tokens * Decimal("0.113") + (256 + 4_096) * Decimal("0.382")) / 1_000_000
    assert sent[0]["model"] == "qwen3.8-flash" and sent[0]["enable_thinking"] is True and sent[0]["thinking_budget"] == 4_096
    assert sent[0]["max_completion_tokens"] == 256 + 4_096 and "max_tokens" not in sent[0]
    assert "tools" not in sent[0] and "enable_search" not in sent[0]
    # Global scope: 80 uncached at $0.113, 20 cached at $0.014 and 500 output (reasoning included) at $0.382 per 1M.
    assert receipt["billing_status"] == "actual", receipt
    assert Decimal(receipt["total_cost"]) == Decimal("0.00020032")
    text = "".join(choice["delta"].get("content") or "" for part in frames for choice in part.get("choices", []))
    assert text == ANSWER


def test_usage_beyond_the_quote_settles_exactly_within_the_hold_and_at_the_ceiling_above_it(settings, monkeypatch):
    # More input than the byte bound allowed, but the exact cost still fits the hold: charged, not left pending.
    usage = {"prompt_tokens": 10_000, "completion_tokens": 10, "total_tokens": 10_010, "prompt_tokens_details": {"cached_tokens": 0}}
    quote, _, _, receipt = run(settings, monkeypatch, MODEL, reply(usage), count=0, max_searches=0)
    assert receipt["billing_status"] == "actual"
    assert Decimal(receipt["total_cost"]) == (10_000 * Decimal("0.113") + 10 * Decimal("0.382")) / 1_000_000
    assert Decimal(receipt["total_cost"]) <= Decimal(quote["max_cost_usd"])
    # Above the hold, the reply is never charged more than was reserved.
    usage = {"prompt_tokens": 500_000, "completion_tokens": 10, "total_tokens": 500_010, "prompt_tokens_details": {"cached_tokens": 0}}
    quote, _, _, receipt = run(settings, monkeypatch, MODEL, reply(usage), count=0, max_searches=0)
    observed = (500_000 * Decimal("0.113") + 10 * Decimal("0.382")) / 1_000_000
    # It settles at once at the ceiling; the provider's real cost is kept, and Resolty absorbs the difference.
    assert receipt["billing_status"] == "actual" and receipt["cost_source"] == "ceiling" and receipt["ceiling_exceeded"]
    assert Decimal(receipt["total_cost"]) == Decimal(quote["max_cost_usd"]) < Decimal(receipt["observed_cost"]) == observed


def test_qwen_catalog_entry_advertises_only_verified_capabilities(settings):
    with client(settings, lambda request: None) as api:
        entry = next(model for model in api.get("/v1/models", headers=AUTH).json()["data"]
                     if model["id"] == MODEL)
    assert entry["provider"] == "alibaba" and entry["provider_name"] == "Alibaba Cloud" and entry["model_creator"] == "qwen"
    assert entry["architecture"]["input_modalities"] == ["text", "image", "text_file"]
    assert entry["capabilities"]["reasoning"] is True and entry["capabilities"]["web_search"] is True
    assert entry["capabilities"]["tool_calling"] is False and entry["max_input_tokens"] == 983_616
    assert entry["pricing"]["prompt"] == str(Decimal("0.113") / 1_000_000)
    model = settings.models[MODEL]
    image = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}
    assert openai_compatible.bound_input(model, image) is None
    text = {"messages": [{"role": "user", "content": "Hola " * 10}]}
    assert openai_compatible.bound_input(model, text) >= len(json.dumps(text["messages"][0]).encode())


GLOBAL = ["qwen/qwen3.8-max", "qwen/qwen3.7-plus", "moonshotai/kimi-k3.1-pro", "moonshotai/kimi-k3", "z-ai/glm-5.4"]


@pytest.mark.parametrize("model_id", GLOBAL)
def test_alibaba_models_settle_exactly_with_a_hard_reasoning_cap(settings, monkeypatch, model_id):
    model = settings.models[model_id]
    assert model.routing_allowed and settings.usable(model, datetime.now(timezone.utc))
    usage = {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600,
             "prompt_tokens_details": {"cached_tokens": 20}, "completion_tokens_details": {"reasoning_tokens": 300}}
    frames = [{**part, "model": model.native} for part in reply(usage)]
    quote, sent, _, receipt = run(settings, monkeypatch, model_id, frames, count=0, max_searches=0)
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


SOURCE = "https://weather.example.org/barcelona"


def responses_reply(model, searches, status="completed"):
    final = {"id": "r", "object": "response", "model": model.native, "status": status,
             "output": [{"type": "web_search_call", "id": "ws", "status": "completed",
                         "action": {"type": "search", "query": "Barcelona rain",
                                    "sources": [{"type": "url", "url": SOURCE}, {"type": "url", "url": "http://127.0.0.1/x"}]}},
                        {"type": "web_extractor_call", "id": "we", "status": "completed", "goal": "forecast",
                         "urls": [SOURCE], "output": "Rain at 18:00."},
                        {"type": "message", "content": [{"type": "output_text", "text": ANSWER, "annotations": []}]}],
             "usage": {"input_tokens": 3_000, "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 1_000},
                       "output_tokens": 400, "output_tokens_details": {"reasoning_tokens": 250}, "total_tokens": 3_400},
             "tool_usage": {"web_search": {"num_requests": searches}, "web_extractor": {"num_requests": 1}}}
    return [{"type": "response.created", "response": {"id": "r", "model": model.native}},
            {"type": "response.output_item.added", "item": {"type": "reasoning"}},
            {"type": "response.output_item.added", "item": {"type": "web_search_call"}},
            {"type": "response.output_text.delta", "delta": ANSWER},
            {"type": "response.completed", "response": final}]


@pytest.mark.parametrize("model_id", ["deepseek/deepseek-v4.1-flash", MODEL, "moonshotai/kimi-k3.1-pro"])
def test_search_uses_the_responses_api_with_native_tools_and_bills_completed_searches(settings, monkeypatch, model_id):
    model = settings.models[model_id]
    quote, sent, frames, receipt = run(settings, monkeypatch, model_id, responses_reply(model, 2), sse_done=False)
    body = sent[0]
    assert body["model"] == model.native and body["store"] is False and body["enable_thinking"] is True
    assert body["tools"] == [{"type": "web_search"}, {"type": "web_extractor"}] and body["tool_choice"] == "auto"
    assert body["max_output_tokens"] == 256 + model.thinking_bound and "messages" not in body
    assert body["input"][0] == {"role": "user", "content": "Will it rain in Barcelona?"}
    if model_id.startswith("deepseek/"):
        # The dated snapshot serves Responses in Frankfurt.
        assert body["model"] == "deepseek-v4.1-flash-1214" and body["reasoning"] == {"effort": "low"}
    searches = quote["web_search"]["max_searches"]
    assert searches >= 2
    research = frames[-1]["research"]
    # Only public sources become citations; Model Studio sends no titles or text positions.
    assert [citation["url"] for citation in research["citations"]] == [SOURCE]
    assert receipt["billing_status"] == "actual", receipt
    assert receipt["search_requests"] == 2
    rates = {key: Decimal(value) for key, value in model.pricing["base"].items()}
    if "off_peak" in model.pricing:
        rates = {key: Decimal(value) for key, value in model.pricing["off_peak"].items()} if NOW.hour >= 14 else rates
    expected = (2_000 * rates["input"] + 1_000 * rates["cache_read"] + 400 * rates["output"]) / 1_000_000
    assert Decimal(receipt["total_cost"]) == expected + 2 * Decimal("0.000573411")


def test_more_searches_than_quoted_are_charged_exactly_within_the_hold(settings, monkeypatch):
    model = settings.models[MODEL]
    quote, _, _, receipt = run(settings, monkeypatch, MODEL, responses_reply(model, 11), sse_done=False)
    assert quote["web_search"]["max_searches"] < 11
    assert receipt["billing_status"] == "actual" and receipt["search_requests"] == 11
    assert Decimal(receipt["search_cost_usd"]) == 11 * Decimal("0.000573411")


def test_models_without_search_in_frankfurt_never_get_the_tools(settings):
    for model_id in ("deepseek/deepseek-v4-pro", "z-ai/glm-5.4"):
        model = settings.models[model_id]
        assert "search" not in model.capabilities
        _, _, payload = openai_compatible.request_for(model, {"messages": [], "stream": True}, 10, settings)
        assert "tools" not in payload


def test_text_files_reach_every_alibaba_model_as_their_full_text(settings):
    rows = "\n".join(f"{n},{n * 2}" for n in range(5_000))
    data = "data:text/csv;base64," + base64.b64encode(rows.encode()).decode()
    message = {"role": "user", "content": [{"type": "text", "text": "Sum column b."},
                                           {"type": "file", "file": {"filename": "data.csv", "file_data": data}}]}
    for model_id in ("deepseek/deepseek-v4-pro", "z-ai/glm-5.4", MODEL):
        model = settings.models[model_id]
        _, _, payload = openai_compatible.request_for(model, {"messages": [message], "stream": True}, 10, settings)
        text = payload["messages"][0]["content"][1]["text"]
        assert text.startswith("Attached file data.csv:") and text.endswith("4999,9998")
    _, _, payload = alibaba.request_for(settings.models[MODEL], {"messages": [message], "stream": True}, 10, settings, 3)
    assert payload["input"][0]["content"][1]["type"] == "input_text" and "4999,9998" in payload["input"][0]["content"][1]["text"]


def test_flash_models_think_briefly_and_the_others_fully(settings):
    def sent(model_id):
        return openai_compatible.request_for(settings.models[model_id], {"messages": [], "stream": True}, 100, settings)[2]
    flash = sent("deepseek/deepseek-v4.1-flash")
    assert flash["reasoning_effort"] == "low" and flash["max_completion_tokens"] == 100 + 16_384
    assert sent("deepseek/deepseek-v4-pro")["reasoning_effort"] == "high"
    qwen = sent(MODEL)
    assert qwen["thinking_budget"] == 4_096 and "reasoning_effort" not in qwen
    assert sent("qwen/qwen3.8-max")["thinking_budget"] == 32_768
