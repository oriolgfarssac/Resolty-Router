"""Anthropic pauses long server tool loops (pause_turn). The Router resumes the same turn
instead of failing the reply, within the quoted output, and bills the calls together."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from protocol import frame
from test_gateway import AUTH, PAID, client, events, get_quote, quote_headers, settings  # noqa: F401

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
MODEL = "anthropic/claude-sonnet-5.5"


def paused_call(output_tokens=300):
    return [
        {"type": "message_start", "message": {"id": "msg", "model": "claude-sonnet-5-5",
                                              "container": {"id": "cntr_1"},
                                              "usage": {"input_tokens": 9000, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "server_tool_use", "id": "srv",
                                                                       "name": "web_search", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{\"query\": "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "\"rain\"}"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "web_search_tool_result", "tool_use_id": "srv",
         "content": [{"type": "web_search_result", "url": "https://weather.example.org/rain", "title": "Rain",
                      "encrypted_content": "x"}]}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Part one. "}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "pause_turn"},
         "usage": {"input_tokens": 9000, "output_tokens": output_tokens, "server_tool_use": {"web_search_requests": 1}}},
        {"type": "message_stop"},
    ]


FINAL_CALL = [
    {"type": "message_start", "message": {"id": "msg2", "model": "claude-sonnet-5-5",
                                          "usage": {"input_tokens": 9500, "output_tokens": 0}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Part two."}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"input_tokens": 9500, "output_tokens": 200}},
    {"type": "message_stop"},
]


def run(settings, monkeypatch, calls, max_tokens=2048):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    sent = []

    def endpoint(request):
        wire = json.loads(request.content)
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 25})
        sent.append(wire)
        return httpx.Response(200, text="".join(map(frame, calls[len(sent) - 1])))

    body = {"model": MODEL, "messages": [{"role": "user", "content": "Research the rain."}], "stream": True,
            "max_tokens": max_tokens}
    headers = {**PAID, "X-Resolty-Budget-USD": "20", "X-Resolty-Search": "required", "X-Resolty-Files": "required"}
    with client(settings, endpoint) as api:
        quote = get_quote(api, body, headers)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=body)
        assert response.status_code == 200
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": "one"}).json()["data"]
    frames = events(response)
    text = "".join(choice.get("delta", {}).get("content") or "" for part in frames for choice in part.get("choices", []))
    return sent, frames, text, receipt


def test_a_paused_turn_is_resumed_once_with_the_remaining_output_and_billed_together(settings, monkeypatch):
    sent, frames, text, receipt = run(settings, monkeypatch, [paused_call(), FINAL_CALL])
    assert len(sent) == 2
    # The App sees one finish reason, for the end of the whole turn.
    assert [choice["finish_reason"] for part in frames for choice in part.get("choices", [])
            if choice.get("finish_reason")] == ["stop"]
    assert text == "Part one. Part two."
    resumed = sent[1]
    # The paused content goes back unchanged, so Claude continues the same turn.
    assert resumed["messages"][:-1] == sent[0]["messages"]
    paused = resumed["messages"][-1]
    assert paused["role"] == "assistant"
    assert paused["content"][0] == {"type": "server_tool_use", "id": "srv", "name": "web_search", "input": {"query": "rain"}}
    assert paused["content"][1]["type"] == "web_search_tool_result"
    assert paused["content"][2] == {"type": "text", "text": "Part one. "}
    # Files written before the pause stay available: the resumed call uses the same sandbox.
    assert resumed["container"]["id"] == "cntr_1" and resumed["container"]["skills"] == sent[0]["container"]["skills"]
    # Only the output not yet used is authorized for the resumed call.
    assert resumed["max_tokens"] == sent[0]["max_tokens"] - 300
    assert receipt["execution_status"] == "completed" and receipt["billing_status"] == "actual"
    assert receipt["native_tokens_prompt"] == 18500 and receipt["native_tokens_completion"] == 500
    # 18,500 input and 500 output tokens at $2/$10 per million, plus one $0.01 search.
    assert Decimal(receipt["total_cost"]) == Decimal("0.052")
    assert not any("error" in part for part in frames)


def test_a_turn_that_cannot_resume_within_its_output_keeps_the_partial_reply(settings, monkeypatch):
    sent, frames, text, receipt = run(settings, monkeypatch, [paused_call(output_tokens=1900)])
    assert len(sent) == 1
    assert text == "Part one. "
    assert receipt["execution_status"] == "truncated" and receipt["billing_status"] == "actual"
    assert [choice["finish_reason"] for part in frames for choice in part.get("choices", [])
            if choice.get("finish_reason")] == ["length"]
    assert not any("error" in part for part in frames)
