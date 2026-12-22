"""Per-reply thinking: Auto's effort reaches each provider in its documented, cache-preserving form, or not at all."""
import json
from datetime import datetime, timezone

import httpx
import pytest

from auto.taxonomy import effort_for
from providers import anthropic, google, openai_compatible, openai_responses
from protocol import frame
from test_gateway import PAID, client, events, get_quote, quote_headers, settings  # noqa: F401
from validation import validate

HAIKU, SONNET, FABLE5 = "anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5.5", "anthropic/claude-fable-5"
LUNA, ASTRA, GPT54 = "openai/gpt-6-luna", "openai/gpt-6-astra", "openai/gpt-5.4"
HISTORY = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "First question " + "x" * 9000},
           {"role": "assistant", "content": "First answer."}, {"role": "user", "content": "Thanks, and now?"}]
HAIKU_STREAM = [
    {"type": "message_start", "message": {"id": "msg-1", "model": "claude-haiku-5-5", "usage": {"input_tokens": 8, "output_tokens": 1}}},
    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "answer"}},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}},
    {"type": "message_stop"},
]


def body(effort=None, cache=False, messages=HISTORY):
    data = {"messages": [dict(message) for message in messages], "stream": True}
    if effort:
        data["effort"] = effort
    if cache:
        data["prompt_cache"] = True
    return data


@pytest.mark.parametrize("task, level, expected", [
    ("conversation", 1, "minimal"), ("writing", 2, "low"), ("writing", 3, "medium"), ("coding", 3, "high"),
    ("math_reasoning", 3, "high"), ("data_analysis", 3, "high"), ("creative", 4, "high"), ("transform", 1, "minimal"),
])
def test_effort_follows_the_requests_difficulty_and_task(task, level, expected):
    assert effort_for(task, level) == expected


def test_claude_gets_a_per_message_effort_after_the_newest_message_and_keeps_its_cache_marks(settings):
    model = settings.models[HAIKU]
    _, plain_headers, plain = anthropic.request_for(model, body(cache=True), 500, settings)
    _, headers, payload = anthropic.request_for(model, body("minimal", cache=True), 500, settings)
    assert headers["anthropic-beta"] == anthropic.EFFORT_BETA and "anthropic-beta" not in plain_headers
    # Same top level and the same cached prefix as without effort: only a trailing effort message is added.
    assert "output_config" not in payload and payload["system"] == plain["system"]
    assert payload["messages"][:-1] == plain["messages"]
    assert payload["messages"][-1] == {"role": "system", "content": [], "output_config": {"effort": "low"}}
    assert payload["messages"][-2]["role"] == "user"
    assert anthropic.request_for(model, body("high"), 500, settings)[2]["messages"][-1]["output_config"] == {"effort": "high"}
    # Token counting never sees the effort message.
    assert all(message["role"] != "system" for message in anthropic.counted(payload)["messages"])


def test_a_resumed_claude_turn_and_models_without_per_message_effort_keep_their_default(settings):
    paused = {"content": [{"type": "text", "text": "partial"}]}
    for model_id, extra in ((HAIKU, {"paused": paused}), (FABLE5, {})):
        _, headers, payload = anthropic.request_for(settings.models[model_id], body("minimal"), 500, settings, **extra)
        assert "anthropic-beta" not in headers and all(message["role"] != "system" for message in payload["messages"])


def test_gpt6_gets_a_configuration_update_before_the_newest_message_only_with_documented_values(settings):
    _, _, plain = openai_responses.request_for(settings.models[LUNA], body(), 500, settings)
    _, _, payload = openai_responses.request_for(settings.models[LUNA], body("minimal"), 500, settings)
    assert "reasoning" not in payload and payload["input"][-1] == plain["input"][-1]
    assert payload["input"][:-2] == plain["input"][:-1]
    assert payload["input"][-2] == {"type": "configuration_update", "reasoning": {"effort": "none"}}
    # GPT-6 Astra's page doesn't list "none": its quickest documented level is "low".
    astra = openai_responses.request_for(settings.models[ASTRA], body("minimal"), 500, settings)[2]
    assert astra["input"][-2] == {"type": "configuration_update", "reasoning": {"effort": "low"}}
    # GPT-5.x and image mode keep the model's default.
    assert all(item.get("type") != "configuration_update"
               for item in openai_responses.request_for(settings.models[GPT54], body("minimal"), 500, settings)[2]["input"])
    image = openai_responses.request_for(settings.models[LUNA], body("minimal"), 500, settings, images=1)[2]
    assert all(item.get("type") != "configuration_update" for item in image["input"])


def test_other_providers_never_receive_the_effort_field(settings):
    for model_id in ("mistralai/mistral-large-4-0", "deepseek/deepseek-v4.1-flash"):
        payload = openai_compatible.request_for(settings.models[model_id], body("high"), 500, settings)[2]
        assert "effort" not in payload and "prompt_cache" not in payload
    # Gemini keeps one thinking level for the whole conversation: changing it would discard its cache.
    gemini = google.request_for(settings.models["google/gemini-3.6-flash"], body("high"), 500, settings)[2]
    assert gemini["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "low"


def test_the_app_can_only_send_resoltys_own_effort_levels():
    request = {"model": HAIKU, "messages": [{"role": "user", "content": "Hi"}], "reasoning_effort": "minimal"}
    assert validate(request)[1]["effort"] == "minimal"
    for bad in ("max", "xhigh", "none", 3, None):
        with pytest.raises(Exception):
            validate({**request, "reasoning_effort": bad})


def test_effort_controls_only_name_documented_values(settings):
    controlled = {model.id: model.effort_control for model in settings.models.values() if model.effort_control}
    assert set(controlled) >= {HAIKU, SONNET, LUNA, ASTRA}
    for model_id, control in controlled.items():
        assert control["via"] == {"anthropic": "anthropic_message", "openai": "openai_update"}[settings.models[model_id].provider]
    assert settings.models[ASTRA].native_effort("minimal") == "low" and settings.models[LUNA].native_effort("minimal") == "none"
    assert settings.models[GPT54].native_effort("minimal") is None and settings.models[FABLE5].native_effort("high") is None


def test_a_provider_that_refuses_the_effort_gets_the_same_request_without_it_once(settings, monkeypatch):
    monkeypatch.setattr("main.utcnow", lambda: datetime(2026, 11, 27, 12, tzinfo=timezone.utc))
    sent = []

    def endpoint(request):
        wire = json.loads(request.content)
        if request.url.path.endswith("/count_tokens"):
            assert all(message["role"] != "system" for message in wire["messages"])
            return httpx.Response(200, json={"input_tokens": 8})
        sent.append(wire)
        if any(message["role"] == "system" for message in wire["messages"]):
            return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error",
                                                                        "message": "output_config: Extra inputs are not permitted"}})
        return httpx.Response(200, text="".join(map(frame, HAIKU_STREAM)))

    request = {"model": HAIKU, "messages": [{"role": "user", "content": "Hi"}], "stream": True, "max_tokens": 64,
               "reasoning_effort": "minimal"}
    with client(settings, endpoint) as api:
        for key in ("one", "two"):
            headers = {**PAID, "Idempotency-Key": key}
            quote = get_quote(api, request, headers)
            response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=request)
            assert response.status_code == 200, response.text
            assert "".join(choice["delta"].get("content") or "" for part in events(response)
                           for choice in part.get("choices", [])) == "answer"
    # The first reply was refused with effort and sent again without it; the second never sends it.
    assert [any(message["role"] == "system" for message in wire["messages"]) for wire in sent] == [True, False, False]


def test_autos_cost_estimate_follows_the_replys_effort(settings):
    from test_auto import NOW, POLICY, needs, profile
    from auto.cost import expected_cost
    model = settings.models[SONNET]
    demanding = expected_cost(model, needs(task="writing", difficulty=3), profile(settings), POLICY, NOW, settings)
    expert = expected_cost(model, needs(task="writing", difficulty=4), profile(settings), POLICY, NOW, settings)
    # Medium effort at level 3, high at level 4: more thinking is priced in, as the reply will use it.
    assert expert["parts"]["output"] > demanding["parts"]["output"]
    simple = expected_cost(settings.models[LUNA], needs(task="conversation", difficulty=1), profile(settings), POLICY, NOW, settings)
    assert simple["parts"]["output"] > 0
