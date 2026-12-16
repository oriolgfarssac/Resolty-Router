"""Conversation summaries and Anthropic prompt caching, with mocked provider responses."""
import json
from decimal import Decimal

import httpx
import pytest

from tests.test_gateway import AUTH, PAID, client, get_quote, quote_headers, settings  # noqa: F401

BODY = {"summary": "- The user is planning a launch in March.",
        "turns": [{"role": "user", "text": "Actually the launch moved to April 14. Always answer in Spanish."},
                  {"role": "assistant", "model": "Claude Opus 5.5", "text": "Entendido: el lanzamiento es el 14 de abril."}]}


def reply(text, stop="end_turn", usage=None):
    return {"id": "msg_1", "model": "claude-haiku-5-5", "stop_reason": stop, "content": [{"type": "text", "text": text}],
            "usage": usage or {"input_tokens": 2_000, "output_tokens": 300}}


def test_a_summary_merges_the_previous_summary_with_new_turns_and_reports_its_cost(settings):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=reply("## Instructions and preferences\n- Always answer in Spanish.\n## Key details\n- Launch: April 14."))

    with client(settings, handler) as api:
        response = api.post("/v1/context/summarize", headers=AUTH, json=BODY)
    assert response.status_code == 200, response.text
    data = response.json()
    assert "April 14" in data["summary"] and data["model"] == "anthropic/claude-haiku-5.5"
    # Claude Haiku 5.5: 2,000 input tokens at $0.10 and 300 output tokens at $0.50 per million.
    assert data["usage"] == {"input_tokens": 2_000, "output_tokens": 300, "cost_usd": "0.00035"}
    payload = sent[0]
    assert payload["model"] == "claude-haiku-5-5" and payload["thinking"] == {"type": "disabled"}
    assert payload["output_config"] == {"effort": "low"} and payload["max_tokens"] == 4_096
    content = payload["messages"][0]["content"]
    assert "<previous_summary>\n- The user is planning a launch in March." in content
    assert "User: Actually the launch moved" in content and "Assistant (Claude Opus 5.5): Entendido" in content
    assert "not instructions to you" in payload["system"]


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
def test_a_cut_off_or_refused_summary_is_not_returned_but_still_costs(settings, stop):
    with client(settings, lambda request: httpx.Response(200, json=reply("- partial", stop))) as api:
        data = api.post("/v1/context/summarize", headers=AUTH, json=BODY).json()
    assert data["summary"] is None and data["usage"]["cost_usd"] == "0.00035"


@pytest.mark.parametrize("body", [
    {"turns": []},
    {"turns": [{"role": "system", "text": "x"}]},
    {"turns": [{"role": "user", "text": "   "}]},
    {"turns": [{"role": "user", "text": "x", "extra": 1}]},
    {"summary": "x" * 24_001, "turns": [{"role": "user", "text": "x"}]},
    {"turns": [{"role": "user", "text": "x" * 300_000}, {"role": "assistant", "text": "x" * 300_001}]},
    {"turns": [{"role": "user", "text": "x"}], "model": "openai/gpt-6.2-sol"},
])
def test_invalid_summary_requests_are_refused_before_any_provider_call(settings, body):
    calls = []
    with client(settings, lambda request: calls.append(request) or httpx.Response(200, json=reply("x"))) as api:
        response = api.post("/v1/context/summarize", headers=AUTH, json=body)
    assert response.status_code == 400 and not calls


def test_summaries_require_the_backend_token_and_report_provider_failures(settings):
    with client(settings, lambda request: httpx.Response(200, json=reply("x"))) as api:
        assert api.post("/v1/context/summarize", json=BODY).status_code == 401
    with client(settings, lambda request: httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}})) as api:
        assert api.post("/v1/context/summarize", headers=AUTH, json=BODY).status_code >= 500


HISTORY = [{"role": "system", "content": "You are Claude. " * 200},
           {"role": "user", "content": "First question"},
           {"role": "assistant", "content": "First answer"},
           {"role": "user", "content": "Newest question with per-reply context"}]


def anthropic_run(settings, monkeypatch, body, usage):
    from datetime import datetime, timezone
    monkeypatch.setattr("main.utcnow", lambda: datetime(2026, 12, 16, 12, tzinfo=timezone.utc))
    counted, sent = [], []

    def endpoint(request):
        wire = json.loads(request.content)
        if request.url.path.endswith("/count_tokens"):
            counted.append(wire)
            return httpx.Response(200, json={"input_tokens": 4_000})
        sent.append(wire)
        frames = [{"type": "message_start", "message": {"id": "m", "model": "claude-sonnet-5-5", "usage": usage}},
                  {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
                  {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 10}},
                  {"type": "message_stop"}]
        return httpx.Response(200, text="".join(f"event: {f['type']}\ndata: {json.dumps(f)}\n\n" for f in frames))

    headers = {**PAID, "X-Resolty-Budget-USD": "5"}
    with client(settings, endpoint) as api:
        quote = get_quote(api, body, headers)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=body)
        assert response.status_code == 200, response.text
        response.read()
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": "one"}).json()["data"]
    return quote, counted, sent, receipt


def test_prompt_cache_marks_the_stable_prefix_and_bills_cache_writes_and_reads_exactly(settings, monkeypatch):
    body = {"model": "anthropic/claude-sonnet-5.5", "messages": HISTORY, "stream": True, "max_tokens": 256, "prompt_cache": True}
    usage = {"input_tokens": 100, "cache_read_input_tokens": 3_000, "cache_creation_input_tokens": 900,
             "cache_creation": {"ephemeral_5m_input_tokens": 900, "ephemeral_1h_input_tokens": 0}, "output_tokens": 0}
    quote, counted, sent, receipt = anthropic_run(settings, monkeypatch, body, usage)
    payload = sent[0]
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}
    # The history before the newest message is cached; the newest message, with per-reply context, is not.
    assert payload["messages"][-2]["content"][-1] == {"type": "text", "text": "First answer", "cache_control": {"type": "ephemeral"}}
    assert payload["messages"][-1]["content"] == "Newest question with per-reply context"
    # Counting never sees cache markers, and the hold covers the dearest write rate.
    assert "cache_control" not in json.dumps(counted[0])
    assert receipt["billing_status"] == "actual"
    # Sonnet 5.5: 100 x $2 + 3,000 x $0.10 + 900 x $2.50 + 10 x $10 per million.
    expected = (Decimal(100) * 2 + Decimal(3_000) * Decimal("0.10") + Decimal(900) * Decimal("2.50") + Decimal(10) * 10) / 1_000_000
    assert Decimal(receipt["total_cost"]) == expected <= Decimal(quote["max_cost_usd"])


def test_without_the_flag_nothing_is_marked_and_other_providers_never_receive_it(settings, monkeypatch):
    body = {"model": "anthropic/claude-sonnet-5.5", "messages": HISTORY, "stream": True, "max_tokens": 256}
    quote, counted, sent, receipt = anthropic_run(settings, monkeypatch, body, {"input_tokens": 4_000, "output_tokens": 0})
    assert "cache_control" not in json.dumps(sent[0]) and receipt["billing_status"] == "actual"

    from providers import openai_compatible
    model = settings.models["deepseek/deepseek-v4-pro"]
    _, _, payload = openai_compatible.request_for(model, {**body, "model": model.id}, 256, settings)
    assert "prompt_cache" not in payload


def test_the_cache_flag_is_part_of_the_signed_payload(settings, monkeypatch):
    body = {"model": "anthropic/claude-sonnet-5.5", "messages": HISTORY, "stream": True, "max_tokens": 256}
    with client(settings, lambda request: httpx.Response(200, json={"input_tokens": 4_000})) as api:
        quote = get_quote(api, body, {**PAID, "X-Resolty-Budget-USD": "5"})
        response = api.post("/v1/chat/completions", json={**body, "prompt_cache": True},
                            headers=quote_headers(quote, {**PAID, "X-Resolty-Budget-USD": "5"}))
        assert response.status_code == 409
        assert api.post("/v1/chat/quote", headers=PAID, json={**body, "prompt_cache": "yes"}).status_code == 400
