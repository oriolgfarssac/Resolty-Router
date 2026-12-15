import json

import httpx
import pytest

import memory
from tests.test_gateway import AUTH, client, settings  # noqa: F401

KEEP = "11111111-1111-4111-8111-111111111111"
GONE = "22222222-2222-4222-8222-222222222222"
BODY = {
    "scopes": ["personal", "project"],
    "memories": [{"id": KEEP, "scope": "personal", "text": "Lives in Madrid."},
                 {"id": GONE, "scope": "project", "text": "Launch is in March."}],
    "user": "I moved to Barcelona. Forget the launch date. Remember that my dog is called Max.",
    "reply": "Noted!",
}


def reply(changes, stop="end_turn", usage=None):
    return {"id": "msg_1", "model": "claude-haiku-5-5", "stop_reason": stop,
            "content": [{"type": "text", "text": json.dumps({"changes": changes})}],
            "usage": usage or {"input_tokens": 1_000, "output_tokens": 100}}


def test_memory_extraction_sends_one_structured_call_and_returns_valid_changes_with_their_cost(settings):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=reply([
            {"action": "update", "id": KEEP, "scope": "personal", "text": "Lives in Barcelona."},
            {"action": "delete", "id": GONE, "scope": "project", "text": ""},
            {"action": "add", "id": "", "scope": "personal", "text": "Has a dog called Max."},
            # Ids the App did not send, a second change to one memory, and overlong text are dropped.
            {"action": "delete", "id": "33333333-3333-4333-8333-333333333333", "scope": "personal", "text": ""},
            {"action": "delete", "id": KEEP, "scope": "personal", "text": ""},
            {"action": "add", "id": "", "scope": "personal", "text": "x" * 201},
        ]))

    with client(settings, handler) as api:
        response = api.post("/v1/memory/extract", headers=AUTH, json=BODY)
    assert response.status_code == 200
    data = response.json()
    assert data["changes"] == [
        {"action": "update", "id": KEEP, "text": "Lives in Barcelona."},
        {"action": "delete", "id": GONE},
        {"action": "add", "scope": "personal", "text": "Has a dog called Max."},
    ]
    # Claude Haiku 5.5: 1,000 input tokens at $0.10 and 100 output tokens at $0.50 per million.
    assert data["usage"] == {"input_tokens": 1_000, "output_tokens": 100, "cost_usd": "0.00015"}
    assert len(sent) == 1 and sent[0].url.host == "api.anthropic.com"
    payload = json.loads(sent[0].content)
    assert payload["model"] == "claude-haiku-5-5" and payload["thinking"] == {"type": "disabled"}
    assert payload["output_config"]["effort"] == "low"
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert KEEP in payload["messages"][0]["content"] and "Barcelona" in payload["messages"][0]["content"]


def test_a_refused_or_cut_off_extraction_changes_nothing_but_reports_its_cost(settings):
    with client(settings, lambda request: httpx.Response(200, json=reply(
            [{"action": "add", "id": "", "scope": "personal", "text": "Fact."}], stop="refusal"))) as api:
        data = api.post("/v1/memory/extract", headers=AUTH, json=BODY).json()
    assert data["changes"] == [] and data["usage"]["cost_usd"] == "0.00015"


def test_project_only_extraction_never_adds_personal_memories(settings):
    body = {**BODY, "scopes": ["project"], "memories": [BODY["memories"][1]]}
    with client(settings, lambda request: httpx.Response(200, json=reply([
            {"action": "add", "id": "", "scope": "personal", "text": "Lives in Barcelona."},
            {"action": "add", "id": "", "scope": "project", "text": "Launch moved to April."}]))) as api:
        data = api.post("/v1/memory/extract", headers=AUTH, json=body).json()
    assert data["changes"] == [{"action": "add", "scope": "project", "text": "Launch moved to April."}]


@pytest.mark.parametrize("body", [
    {**BODY, "scopes": []},
    {**BODY, "scopes": ["global"]},
    {**BODY, "memories": [{"id": "not-a-uuid", "scope": "personal", "text": "x"}]},
    {**BODY, "memories": [{"id": KEEP, "scope": "personal", "text": "x" * 201}]},
    {**BODY, "user": "   "},
    {**BODY, "extra": True},
])
def test_invalid_memory_requests_never_reach_the_provider(settings, body):
    def handler(request):
        raise AssertionError("The provider must not be called.")

    with client(settings, handler) as api:
        assert api.post("/v1/memory/extract", headers=AUTH, json=body).status_code == 400


def test_memory_extraction_requires_backend_credentials_and_reports_provider_failures(settings):
    with client(settings, lambda request: httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}})) as api:
        assert api.post("/v1/memory/extract", json=BODY).status_code == 401
        assert api.post("/v1/memory/extract", headers=AUTH, json=BODY).status_code >= 429
    assert memory.MODEL in settings.models
