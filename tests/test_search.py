"""Native web search through each provider's official tool, with recorded (mocked) provider responses."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

import search
from protocol import frame
from test_gateway import AUTH, PAID, client, events, get_quote, quote_headers, settings  # noqa: F401

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
ANSWER = "Rain is likely in Barcelona ☔ today."
CITED_END = len("Rain is likely in Barcelona ☔")


def run(settings, monkeypatch, model_id, provider_frames, budget="20", count=25):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    sent = []

    def endpoint(request):
        wire = json.loads(request.content)
        if request.url.path.endswith(("/input_tokens", "/count_tokens")):
            assert "tools" not in wire
            return httpx.Response(200, json={"input_tokens": count})
        if request.url.path.endswith(":countTokens"):
            assert "tools" not in wire["generateContentRequest"]
            return httpx.Response(200, json={"totalTokens": count})
        sent.append(wire)
        return httpx.Response(200, text="".join(map(frame, provider_frames)) + (
            "data: [DONE]\n\n" if model_id.startswith(("deepseek/", "qwen/", "moonshotai/", "z-ai/")) else ""))

    headers = {**PAID, "X-Resolty-Budget-USD": budget}
    body = {"model": model_id, "messages": [{"role": "user", "content": "Will it rain in Barcelona?"}],
            "stream": True, "max_tokens": 256}
    with client(settings, endpoint) as api:
        quote = get_quote(api, body, headers)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=body)
        assert response.status_code == 200, response.text
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": "one"}).json()["data"]
    return quote, sent, events(response), receipt


def check_reply(frames, quote, receipt, searches, fee):
    text = "".join(choice["delta"].get("content") or "" for part in frames for choice in part.get("choices", []))
    assert text == ANSWER
    progress = [part["research"] for part in frames if "research" in part and "usage" not in part]
    assert progress[0] == {"status": "searching", "citations": []}
    final = frames[-1]
    research = final["research"]
    assert research["status"] == "verified"
    cited = research["citations"][0]
    assert cited["url"] == "https://weather.example.org/barcelona" and cited["title"] == "Barcelona forecast"
    assert cited["location"]["end"] == CITED_END
    assert receipt["billing_status"] == "actual", receipt
    assert receipt["search_requests"] == searches
    assert Decimal(receipt["search_cost_usd"]) == searches * Decimal(fee)
    assert Decimal(receipt["total_cost"]) == Decimal(receipt["model_cost_usd"]) + Decimal(receipt["search_cost_usd"])
    assert Decimal(receipt["total_cost"]) <= Decimal(quote["max_cost_usd"])
    assert receipt["research"] == research
    return research


def test_anthropic_native_search_streams_progress_citations_and_settles_the_fee(settings, monkeypatch):
    provider_frames = [
        {"type": "message_start", "message": {"id": "msg", "model": "claude-sonnet-5-5",
                                              "usage": {"input_tokens": 25, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "server_tool_use", "id": "srv",
                                                                       "name": "web_search", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta",
                                                              "partial_json": "{\"query\": \"Barcelona rain\"}"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "web_search_tool_result", "tool_use_id": "srv",
         "content": [{"type": "web_search_result", "url": "https://weather.example.org/barcelona",
                      "title": "Barcelona forecast", "encrypted_content": "x", "page_age": "2026-12-07"},
                     {"type": "web_search_result", "url": "http://localhost/secret", "title": "Private"}]}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": "", "citations": []}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "citations_delta", "citation": {
            "type": "web_search_result_location", "url": "https://weather.example.org/barcelona",
            "title": "Barcelona forecast", "cited_text": "rain", "encrypted_index": "y"}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Rain is likely in Barcelona ☔"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_start", "index": 3, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 3, "delta": {"type": "text_delta", "text": " today."}},
        {"type": "content_block_stop", "index": 3},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
         "usage": {"input_tokens": 9000, "output_tokens": 40, "server_tool_use": {"web_search_requests": 1}}},
        {"type": "message_stop"},
    ]
    quote, sent, frames, receipt = run(settings, monkeypatch, "anthropic/claude-sonnet-5.5", provider_frames)
    assert quote["web_search"]["max_searches"] == search.MAX_SEARCHES
    assert sent[0]["tools"][0] == {"type": "web_search_20250305", "name": "web_search", "max_uses": search.MAX_SEARCHES}
    research = check_reply(frames, quote, receipt, 1, "0.01")
    assert research["citations"][0]["published_date"] == "2026-12-07"
    # Unsafe source URLs never reach the App.
    assert all("localhost" not in item["url"] for item in research["citations"])
    # 9,000 input and 40 output tokens at $2/$10 per million, plus one $0.01 search.
    assert Decimal(receipt["total_cost"]) == Decimal("0.0284")


def test_openai_native_search_counts_calls_and_maps_annotations(settings, monkeypatch):
    output = [
        {"type": "web_search_call", "id": "ws", "status": "completed", "action": {
            "type": "search", "query": "Barcelona rain",
            "sources": [{"type": "url", "url": "https://weather.example.org/barcelona"}]}},
        {"type": "web_search_call", "id": "ws2", "status": "failed", "action": {"type": "search"}},
        {"type": "message", "content": [{"type": "output_text", "text": ANSWER, "annotations": [
            {"type": "url_citation", "url": "https://weather.example.org/barcelona", "title": "Barcelona forecast",
             "start_index": 0, "end_index": CITED_END}]}]},
    ]
    provider_frames = [
        {"type": "response.created", "response": {"id": "resp", "model": "gpt-6.2-sol"}},
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "web_search_call", "id": "ws",
                                                                            "status": "in_progress"}},
        {"type": "response.output_text.delta", "delta": ANSWER},
        {"type": "response.completed", "response": {"id": "resp", "model": "gpt-6.2-sol", "status": "completed",
         "output": output, "usage": {"input_tokens": 9000, "output_tokens": 40,
                                     "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}}},
    ]
    quote, sent, frames, receipt = run(settings, monkeypatch, "openai/gpt-6.2-sol", provider_frames)
    assert sent[0]["tools"][0] == {"type": "web_search"} and sent[0]["tool_choice"] == "auto"
    # Search and the file sandbox share OpenAI's per-response tool call limit.
    assert sent[0]["max_tool_calls"] == quote["web_search"]["max_searches"] + 6
    # The failed call is not billed.
    check_reply(frames, quote, receipt, 1, "0.01")


def test_gemini_grounding_bills_queries_converts_byte_offsets_and_keeps_search_suggestions(settings, monkeypatch):
    first, rest = "Rain is likely in Barcelona ☔", " today."
    provider_frames = [
        {"responseId": "g", "modelVersion": "gemini-3.8-flash",
         "candidates": [{"content": {"parts": [{"text": first}]}, "groundingMetadata": {
             "webSearchQueries": ["Barcelona rain", "Barcelona rain", ""],
             "groundingChunks": [{"web": {"uri": "https://weather.example.org/barcelona", "title": "Barcelona forecast"}}]}}]},
        {"responseId": "g", "modelVersion": "gemini-3.8-flash",
         "candidates": [{"content": {"parts": [{"text": rest}]}, "finishReason": "STOP", "groundingMetadata": {
             "webSearchQueries": ["Barcelona weather today"],
             "searchEntryPoint": {"renderedContent": "<div class=\"chips\">Google Search</div>"},
             "groundingSupports": [{"segment": {"startIndex": 0, "endIndex": len(first.encode())},
                                    "groundingChunkIndices": [0, 7]}]}}],
         "usageMetadata": {"promptTokenCount": 25, "toolUsePromptTokenCount": 900, "candidatesTokenCount": 40,
                           "totalTokenCount": 965}},
    ]
    quote, sent, frames, receipt = run(settings, monkeypatch, "google/gemini-3.8-flash", provider_frames)
    assert sent[0]["tools"] == [{"google_search": {}}]
    research = check_reply(frames, quote, receipt, 2, "0.014")
    assert research["search_suggestions"] == "<div class=\"chips\">Google Search</div>"
    # Tool-use prompt tokens are billed as input.
    assert receipt["native_tokens_prompt"] == 925


def test_deepseek_flash_search_strips_provider_fields_and_has_no_search_fee(settings, monkeypatch):
    sources = [{"url": "https://weather.example.org/barcelona", "title": "Barcelona forecast", "published_at": "2026-12-06"}]
    provider_frames = [
        {"id": "d", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {
            "server_tool_event": {"type": "call_started", "kind": "search"}}, "finish_reason": None}]},
        {"id": "d", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {"content": ANSWER}, "finish_reason": None}]},
        {"id": "d", "model": "deepseek-flash", "choices": [{"index": 0, "delta": {
            "server_tool_calls": [{"index": 0, "calls": [{"id": "c", "type": "deepseek_web_search", "kind": "search",
                                                          "status": "completed", "sources": sources}]}],
            "annotations": [{"type": "url_citation", "url": sources[0]["url"], "title": "Barcelona forecast",
                             "start_index": 0, "end_index": CITED_END}]}, "finish_reason": "stop"}]},
        {"id": "d", "model": "deepseek-flash", "choices": [], "usage": {
            "prompt_tokens": 9000, "completion_tokens": 40, "total_tokens": 9040, "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 9000, "server_tool_use": {"tool_search": 1}}},
    ]
    quote, sent, frames, receipt = run(settings, monkeypatch, "deepseek/deepseek-v4.1-flash", provider_frames)
    assert sent[0]["tools"] == [{"type": "deepseek_web_search"}] and "tool_choice" not in sent[0]
    research = check_reply(frames, quote, receipt, 1, "0")
    assert research["citations"][0]["published_date"] == "2026-12-06"
    assert not any(key in choice["delta"] for part in frames for choice in part.get("choices", [])
                   for key in ("server_tool_calls", "annotations", "server_tool_event"))


def test_models_without_native_search_and_unaffordable_searches_stay_offline(settings, monkeypatch):
    plain = [{"id": "d", "model": "deepseek-v4-pro", "choices": [{"index": 0, "delta": {"content": ANSWER},
                                                                "finish_reason": "stop"}]},
             {"id": "d", "model": "deepseek-v4-pro", "choices": [], "usage": {
                 "prompt_tokens": 25, "completion_tokens": 40, "total_tokens": 65, "prompt_cache_hit_tokens": 0,
                 "prompt_cache_miss_tokens": 25}}]
    quote, sent, frames, receipt = run(settings, monkeypatch, "deepseek/deepseek-v4-pro", plain)
    assert quote["web_search"] is None and "tools" not in sent[0]
    assert "research" not in frames[-1] and "research" not in receipt and receipt["billing_status"] == "actual"

    reply = [{"type": "message_start", "message": {"id": "m", "model": "claude-sonnet-5-5",
                                                   "usage": {"input_tokens": 25, "output_tokens": 0}}},
             {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": ANSWER}},
             {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}},
             {"type": "message_stop"}]
    # The budget covers the reply but not one search with its result tokens.
    quote, sent, frames, receipt = run(settings, monkeypatch, "anthropic/claude-sonnet-5.5", reply, budget="0.01")
    assert quote["web_search"] is None and "tools" not in sent[0]


def test_wallet_alone_sizes_the_search_allowance(settings):
    model = settings.models["anthropic/claude-opus-5.5"]
    price = lambda searches: (search.input_bound(model, 1000, 2048, searches) * Decimal(4) / 1_000_000
                              + 2068 * Decimal(20) / 1_000_000 + searches * Decimal("0.01"), None, None)
    assert search.allowance(price, None) == 0
    assert search.allowance(price, Decimal("0.05")) == 0
    small, large = search.allowance(price, Decimal("0.50")), search.allowance(price, Decimal("1000"))
    assert 1 <= small < large == search.MAX_SEARCHES
    assert price(small)[0] <= Decimal("0.50") < price(small + 1)[0]


def test_search_quotes_cannot_be_replayed_with_another_allowance(settings, monkeypatch):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    body = {"model": "anthropic/claude-haiku-5.5", "messages": [{"role": "user", "content": "News?"}],
            "stream": True, "max_tokens": 256}
    headers = {**PAID, "X-Resolty-Budget-USD": "5"}
    with client(settings, lambda request: httpx.Response(200, json={"input_tokens": 25})) as api:
        quote = get_quote(api, body, headers)
        expires, tokens, searches, rest = quote["quote"].split(".", 3)
        forged = ".".join([expires, tokens, str(int(searches) - 1), rest])
        response = api.post("/v1/chat/completions", json=body,
                            headers={**quote_headers(quote, headers), "X-Resolty-Quote": forged})
        assert response.status_code == 409


def test_search_bound_reserves_every_loop_step_and_caps_at_the_context(settings):
    claude = settings.models["anthropic/claude-sonnet-5.5"]
    assert search.input_bound(claude, 1000, 100, 0) == 1000
    prompt = 1000 + search.TOOL_TOKENS
    assert search.input_bound(claude, 1000, 100, 2) == prompt + (prompt + 32_000 + 100) + (prompt + 64_000 + 100)
    gemini = settings.models["google/gemini-3.8-flash"]
    assert search.input_bound(gemini, 1000, 100, 3) == prompt + 3 * search.RESULT_TOKENS["google"]
    assert search.input_bound(claude, claude.context, 0, 3) == 4 * claude.context


@pytest.mark.parametrize("limit, expected", [("0", None), ("2", 2), ("10", 10)])
def test_the_app_can_lower_the_search_allowance_or_turn_search_off(settings, monkeypatch, limit, expected):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    body = {"model": "anthropic/claude-haiku-5.5", "messages": [{"role": "user", "content": "News?"}],
            "stream": True, "max_tokens": 256}
    sent = []

    def endpoint(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"input_tokens": 25})

    headers = {**PAID, "X-Resolty-Budget-USD": "1000", "X-Resolty-Max-Searches": limit}
    with client(settings, endpoint) as api:
        quote = get_quote(api, body, headers)
    if expected is None:
        assert quote["web_search"] is None
    else:
        # A large budget would allow the maximum; the limit binds instead, and the quote seals it.
        assert quote["web_search"]["max_searches"] == expected
        assert quote["quote"].split(".")[2] == str(expected)


@pytest.mark.parametrize("limit", ["11", "-1", "two", ""])
def test_an_invalid_search_limit_is_refused(settings, limit):
    body = {"model": "anthropic/claude-haiku-5.5", "messages": [{"role": "user", "content": "News?"}], "max_tokens": 256}
    with client(settings, lambda request: httpx.Response(200, json={"input_tokens": 25})) as api:
        response = api.post("/v1/chat/quote", json=body, headers={**PAID, "X-Resolty-Max-Searches": limit})
    assert response.status_code == 400


def test_deepseek_text_prompts_reserve_their_byte_bound_not_the_whole_context(settings, monkeypatch):
    from providers import openai_compatible

    plain = [{"id": "d", "model": "deepseek-v4-pro", "choices": [{"index": 0, "delta": {"content": ANSWER},
                                                                "finish_reason": "stop"}]},
             {"id": "d", "model": "deepseek-v4-pro", "choices": [], "usage": {
                 "prompt_tokens": 25, "completion_tokens": 40, "total_tokens": 65, "prompt_cache_hit_tokens": 0,
                 "prompt_cache_miss_tokens": 25}}]
    quote, sent, frames, receipt = run(settings, monkeypatch, "deepseek/deepseek-v4-pro", plain)
    tokens = int(quote["quote"].split(".")[1])
    # A one-line question reserves a few hundred tokens, where the whole 1M-token context cost about $1.32.
    assert tokens < 1_000 and Decimal(quote["max_cost_usd"]) < Decimal("0.2") and quote["input_token_basis"] == "byte_bound"
    assert tokens >= len(json.dumps(sent[0]["messages"][0], ensure_ascii=False).encode())
    # The dispatch re-derives the same bound, and the reply settles exactly.
    assert receipt["billing_status"] == "actual" and Decimal(receipt["total_cost"]) <= Decimal(quote["max_cost_usd"])

    model = settings.models["deepseek/deepseek-v4-pro"]
    text = "¿Qué tiempo hace? 天气" * 50
    bound = openai_compatible.bound_input(model, {"messages": [{"role": "user", "content": text}]})
    assert bound >= len(text.encode()) + openai_compatible.TEMPLATE_TOKENS
    image = {"messages": [{"role": "user", "content": [{"type": "text", "text": "What is this?"},
                                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}
    assert openai_compatible.bound_input(model, image) is None
    assert openai_compatible.bound_input(settings.models["anthropic/claude-haiku-5.5"], image) is None
