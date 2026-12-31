"""Resolty's own free model: registry rules, catalog, admission, zero-cost receipts, slots, and Auto routing."""
import asyncio
import json
import time
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

import local_capacity
from auto.classifier import CpuClassifier
from config import load_models
from ledger import MemoryLedger
from local_capacity import MemoryCapacity, limits
from main import create_app
from protocol import frame
from test_auto import NOW, POLICY, needs, profile
from test_gateway import AUTH, settings  # noqa: F401
from auto.rank import rank

LOCAL = "qwen/qwen3.5-9b:free"
URL = "https://llm.example.test"
KEY = "6a1f6a52-0d6e-4f5e-9d1c-3b1a2f0c9e11"
SUBJECT = "a" * 32
HEADERS = {**AUTH, "Idempotency-Key": KEY, "X-Resolty-Processor": "resolty", "X-Resolty-Subject": SUBJECT,
           "X-Resolty-Budget-USD": "0"}
BODY = {"model": LOCAL, "messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}],
        "stream": True, "max_tokens": 512}
USAGE = {"prompt_tokens": 21, "completion_tokens": 3, "total_tokens": 24}


@pytest.fixture
def local_settings(settings):
    settings.local = replace(settings.local, url=URL, access_client_id="access-id", access_client_secret="access-secret")
    settings.require_processor = True
    return settings


def stream_chunks(text="Hello there"):
    return (frame({"id": "chatcmpl-1", "model": "qwen3.5-9b", "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
            + frame({"id": "chatcmpl-1", "model": "qwen3.5-9b", "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})
            + frame({"id": "chatcmpl-1", "model": "qwen3.5-9b", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            + frame({"id": "chatcmpl-1", "model": "qwen3.5-9b", "choices": [], "usage": USAGE})
            + "data: [DONE]\n\n")


def healthy_server(calls, chat=None, slot_context=4096, slots=10):
    def handler(request):
        calls.append(request)
        assert request.url.host == "llm.example.test", "Only Resolty's own server may be called"
        assert request.headers["CF-Access-Client-Id"] == "access-id"
        assert request.headers["CF-Access-Client-Secret"] == "access-secret"
        assert request.headers["Authorization"] == "Bearer resolty-server-key"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "qwen3.5-9b", "object": "model"}]})
        if request.url.path == "/props":
            # llama.cpp reports one slot's context and the slot count.
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": slot_context}, "total_slots": slots})
        assert request.url.path == "/v1/chat/completions"
        return chat(request) if chat else httpx.Response(200, content=stream_chunks())
    return handler


def app(settings, handler, capacity=None, ledger=None):
    return TestClient(create_app(settings, transport=httpx.MockTransport(handler), ledger=ledger or MemoryLedger(),
                                 capacity=capacity or MemoryCapacity()))


def data_frames(response):
    return [json.loads(line[6:]) for line in response.text.splitlines()
            if line.startswith("data: ") and not line.endswith("[DONE]")]


# Registry

def registry(tmp_path, **changes):
    entry = {"id": LOCAL, "provider": "resolty", "native": "qwen3.5-9b", "name": "Qwen 3.5 9B", "context": 4096,
             "max_output": 2048, "capabilities": ["text"], "tier": "free", "enabled": True,
             "pricing": {"base": {"input": "0", "output": "0"}}, "source": "test", "updated": "2026-12-22", "version": "t"}
    entry.update(changes)
    path = tmp_path / "models.json"
    path.write_text(json.dumps([entry]), encoding="utf-8")
    return path


def test_shipped_registry_serves_the_local_model_free_and_text_only():
    model = load_models("models.json")[LOCAL]
    assert model.tier == "free" and model.local and model.routing_allowed
    assert model.capabilities == ["text"] and model.context == 16384 and model.max_output == 4096
    assert not any(model.pricing["base"].values())
    assert model.auto["status"] == "founder_provisional"


@pytest.mark.parametrize("changes", [
    {"pricing": {"base": {"input": "0.1", "output": "0"}}},          # a free model with a price
    {"id": "qwen/qwen3.5-9b"},                                      # free without the :free suffix the App admits at zero
    {"provider": "alibaba"},                                        # free on a third-party provider
    {"tier": "paid", "pricing": {"base": {"input": "1", "output": "1"}}},  # :free on a paid model
    {"capabilities": ["text", "image"]},                            # media the deployment does not read
])
def test_registry_refuses_anything_but_a_free_text_model_on_resolty_servers(tmp_path, changes):
    load_models(registry(tmp_path))
    with pytest.raises(ValueError):
        load_models(registry(tmp_path, **changes))


def test_local_url_must_be_https_and_production_needs_an_access_token(monkeypatch):
    from config import Settings, local_origin
    assert local_origin("https://LLM.example.com/") == "https://llm.example.com"
    assert local_origin("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert local_origin("https://inference.example.com/v1") == "https://inference.example.com"
    assert local_origin("https://inference.example.com/v1/") == "https://inference.example.com"
    for bad in ("http://llm.example.com", "https://llm.example.com/v1/chat", "https://user:pass@llm.example.com"):
        with pytest.raises(ValueError):
            local_origin(bad)
    monkeypatch.setenv("GATEWAY_ENV", "production")
    monkeypatch.setenv("GATEWAY_API_TOKEN", "t" * 40)
    monkeypatch.setenv("SUPABASE_URL", "https://api.example.com")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "sb_secret_" + "x" * 40)
    monkeypatch.setenv("LOCAL_LLM_URL", "https://llm.example.com")
    with pytest.raises(ValueError, match="Access service token"):
        Settings()
    monkeypatch.setenv("LOCAL_LLM_ACCESS_CLIENT_ID", "id.access")
    with pytest.raises(ValueError, match="both"):
        Settings()
    monkeypatch.setenv("LOCAL_LLM_ACCESS_CLIENT_SECRET", "secret")
    assert Settings().local.access_headers == {"CF-Access-Client-Id": "id.access", "CF-Access-Client-Secret": "secret"}


# Catalog and health

def test_catalog_lists_the_free_model_only_when_configured_and_healthy(local_settings):
    calls = []
    local_settings.catalog_probe_seconds = 2
    server = healthy_server(calls)

    def handler(request):
        # Paid models' metadata checks go to their providers; only the local server is under test here.
        return server(request) if request.url.host == "llm.example.test" else httpx.Response(404)
    with app(local_settings, handler) as api:
        row = next(item for item in api.get("/v1/models", headers=AUTH).json()["data"] if item["id"] == LOCAL)
        assert row["tier"] == "free" and row["provider"] == "resolty" and row["provider_name"] == "Resolty Local"
        assert row["availability"] == "operational" and row["context_length"] == 16384
        assert row["top_provider"]["max_completion_tokens"] == local_settings.models[LOCAL].max_output == 4096
        assert row["pricing"]["prompt"] == "0" and row["pricing"]["completion"] == "0"
        assert row["architecture"]["input_modalities"] == ["text"]
        assert not any(row["capabilities"][key] for key in ("web_search", "document_generation", "image_generation", "multimodal_input"))
        assert [call.url.path for call in calls] == ["/v1/models", "/props"]

    down = lambda request: httpx.Response(530 if request.url.host == "llm.example.test" else 404, text="unavailable")
    with app(local_settings, down) as api:
        row = next(item for item in api.get("/v1/models", headers=AUTH).json()["data"] if item["id"] == LOCAL)
        assert row["availability"] == "provider_temporarily_unavailable"

    # Reachable, but the model is not loaded (or another one is): still unavailable.
    other = lambda request: (httpx.Response(200, json={"data": [{"id": "other-model"}]}) if request.url.host == "llm.example.test"
                             else httpx.Response(404))
    with app(local_settings, other) as api:
        row = next(item for item in api.get("/v1/models", headers=AUTH).json()["data"] if item["id"] == LOCAL)
        assert row["availability"] == "provider_temporarily_unavailable"

    local_settings.local = replace(local_settings.local, url="")
    with app(local_settings, lambda request: pytest.fail("No server is configured")) as api:
        assert LOCAL not in {item["id"] for item in api.get("/v1/models", headers=AUTH).json()["data"]}


def test_catalog_answers_from_the_last_health_check_while_it_refreshes(local_settings):
    """A stale check of Resolty's own server is refreshed in the background: the catalog never waits on the tunnel
    once the server has been checked, and the next catalog reflects the refreshed result."""
    import time
    calls, healthy = [], [True]
    local_settings.catalog_probe_seconds = 2
    server = healthy_server(calls)

    def handler(request):
        if request.url.host != "llm.example.test":
            return httpx.Response(404)
        return server(request) if healthy[0] else httpx.Response(530, text="unavailable")
    with app(local_settings, handler) as api:
        status = lambda: next(item for item in api.get("/v1/models", headers=AUTH).json()["data"] if item["id"] == LOCAL)["availability"]
        assert status() == "operational"
        healthy[0] = False
        gateway = api.app.state.gateway
        gateway.status.availability[LOCAL] = (time.monotonic() - 1, *gateway.status.availability[LOCAL][1:])
        assert status() == "operational", "the last result is served while the check refreshes"
        deadline = time.monotonic() + 3
        while LOCAL in gateway.status.probing and time.monotonic() < deadline:
            time.sleep(0.02)
        assert status() == "provider_temporarily_unavailable"


# Admission and receipts

def test_free_stream_needs_no_budget_and_settles_at_exactly_zero(local_settings):
    calls = []
    ledger, capacity = MemoryLedger(), MemoryCapacity()

    def chat(request):
        sent = json.loads(request.content)
        assert sent["model"] == "qwen3.5-9b" and sent["max_tokens"] == 512
        assert sent["chat_template_kwargs"] == {"enable_thinking": False}
        assert sent["stream_options"] == {"include_usage": True}
        assert sent["messages"][0] == {"role": "system", "content": "Be brief."}
        return httpx.Response(200, content=stream_chunks())

    with app(local_settings, healthy_server(calls, chat), capacity, ledger) as api:
        response = api.post("/v1/chat/completions", headers=HEADERS, json=BODY)
        assert response.status_code == 200, response.text
        frames = data_frames(response)
        assert {f["model"] for f in frames} == {LOCAL}, "chunks carry the public id the App checks"
        assert "".join(f["choices"][0]["delta"].get("content", "") for f in frames if f.get("choices")) == "Hello there"
        usage = frames[-1]["usage"]
        assert usage["billing_status"] == "actual" and usage["cost"] == "0" and usage["cost_source"] == "free"
        assert usage["prompt_tokens"] == 21 and usage["completion_tokens"] == 3
        record = next(iter(ledger.records.values()))
        assert record["ceiling"] == "0" and record["provider"] == "resolty" and record["execution_status"] == "completed"
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": KEY}).json()["data"]
        assert receipt["billing_status"] == "actual" and receipt["total_cost"] == "0"
        assert receipt["native_tokens_prompt"] == 21 and receipt["native_tokens_completion"] == 3
        # The slot is free again, and the member's usage counted one request and its tokens.
        assert asyncio.run(capacity.status()) == {"active": 0, "queued": 0}
        assert next(iter(capacity.usage.values())) == {"requests": 1, "tokens": 24}


def test_interrupted_free_stream_still_settles_at_zero(local_settings):
    def cut(request):
        return httpx.Response(200, content=frame({"id": "c", "model": "qwen3.5-9b",
                                                  "choices": [{"index": 0, "delta": {"content": "Par"}, "finish_reason": None}]}))
    ledger = MemoryLedger()
    with app(local_settings, healthy_server([], cut), ledger=ledger) as api:
        frames = data_frames(api.post("/v1/chat/completions", headers=HEADERS, json=BODY))
        assert frames[-2]["error"]["type"] == "provider_error"
        assert frames[-1]["usage"]["billing_status"] == "actual" and frames[-1]["usage"]["cost"] == "0"


@pytest.mark.parametrize("change, status, code", [
    ({"X-Resolty-Subject": None}, 400, "invalid_request"),
    ({"X-Resolty-Subject": "not-hex"}, 400, "invalid_request"),
    ({"X-Resolty-Processor": "alibaba"}, 403, "processor_not_authorized"),
    ({"X-Resolty-Quote": "forged"}, 400, "invalid_request"),
])
def test_free_admission_refuses_bad_headers_before_any_call(local_settings, change, status, code):
    headers = {key: value for key, value in {**HEADERS, **change}.items() if value is not None}
    with app(local_settings, lambda request: pytest.fail("Nothing may reach the server")) as api:
        response = api.post("/v1/chat/completions", headers=headers, json=BODY)
        assert response.status_code == status and response.json()["error"]["type"] == code


def test_free_model_refuses_media_quotes_and_paid_models_still_need_a_budget(local_settings):
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
    with app(local_settings, lambda request: pytest.fail("Nothing may reach a provider")) as api:
        media = {**BODY, "messages": [{"role": "user", "content": [{"type": "text", "text": "What is this?"}, image]}]}
        assert api.post("/v1/chat/completions", headers=HEADERS, json=media).status_code == 400
        assert api.post("/v1/chat/quote", headers=HEADERS, json=BODY).status_code == 400
        paid = {**BODY, "model": "openai/gpt-6.2-sol"}
        response = api.post("/v1/chat/completions", headers={**HEADERS, "X-Resolty-Processor": "openai"}, json=paid)
        assert response.status_code == 402 and response.json()["error"]["type"] == "budget_required"


def test_context_overflow_is_a_safe_rejection(local_settings):
    overflow = lambda request: httpx.Response(400, json={"error": {"code": 400, "type": "exceed_context_size_error",
                                                                  "message": "request exceeds the available context size"}})
    ledger, capacity = MemoryLedger(), MemoryCapacity()
    with app(local_settings, healthy_server([], overflow), capacity, ledger) as api:
        response = api.post("/v1/chat/completions", headers=HEADERS, json=BODY)
        assert response.status_code == 400 and response.json()["error"]["type"] == "model_context_limit"
        assert response.headers["X-Request-ID"].startswith("gen-")
        record = next(iter(ledger.records.values()))
        assert record["billing"]["billing_status"] == "rejected"
        assert asyncio.run(capacity.status())["active"] == 0


def test_unreachable_server_is_rejected_and_marked_unavailable(local_settings):
    def refused(request):
        raise httpx.ConnectError("tunnel down", request=request)
    ledger, capacity = MemoryLedger(), MemoryCapacity()
    with app(local_settings, refused, capacity, ledger) as api:
        response = api.post("/v1/chat/completions", headers=HEADERS, json=BODY)
        assert response.status_code == 502
        assert next(iter(ledger.records.values()))["billing"]["billing_status"] == "rejected"
        assert asyncio.run(capacity.status())["active"] == 0
        model = local_settings.models[LOCAL]
        assert api.app.state.gateway.status.catalog_status(model, NOW)["status"] == "provider_temporarily_unavailable"


def test_full_server_turns_requests_away_without_dispatch(local_settings):
    local_settings.local = replace(local_settings.local, max_concurrent=1, queue=0)
    capacity = MemoryCapacity()
    asyncio.run(capacity.acquire("other", "b" * 32, limits(local_settings.local)))
    ledger = MemoryLedger()
    with app(local_settings, lambda request: pytest.fail("A full server receives nothing"), capacity, ledger) as api:
        response = api.post("/v1/chat/completions", headers=HEADERS, json=BODY)
        assert response.status_code == 503 and response.json()["error"]["type"] == "local_capacity_full"
        assert response.headers["Retry-After"] == "10" and response.headers["X-Request-ID"].startswith("gen-")
        record = next(iter(ledger.records.values()))
        assert record["billing"]["billing_status"] == "rejected" and not record["upstream_dispatched"]


def test_quota_is_configurable_and_off_by_default(local_settings):
    assert local_settings.local.daily_requests is None and local_settings.local.daily_tokens is None
    local_settings.local = replace(local_settings.local, daily_requests=1)
    capacity = MemoryCapacity()
    with app(local_settings, healthy_server([]), capacity) as api:
        assert api.post("/v1/chat/completions", headers=HEADERS, json=BODY).status_code == 200
        again = api.post("/v1/chat/completions", headers={**HEADERS, "Idempotency-Key": "7a1f6a52-0d6e-4f5e-9d1c-3b1a2f0c9e11"}, json=BODY)
        assert again.status_code == 429 and again.json()["error"]["type"] == "local_quota_exceeded"


# Slot leases

class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


ARGS = {"global": 2, "per_subject": 1, "queue": 2, "lease_seconds": 100, "queue_seconds": 6,
        "daily_requests": None, "daily_tokens": None}


def run(coroutine):
    return asyncio.run(coroutine)


def test_leases_enforce_global_and_per_member_limits_with_a_bounded_queue():
    capacity = MemoryCapacity(Clock())
    a, b, c, d = "a" * 32, "b" * 32, "c" * 32, "d" * 32
    assert run(capacity.acquire("1", a, ARGS))["outcome"] == "acquired"
    assert run(capacity.acquire("2", a, ARGS))["outcome"] == "queued"      # member a is at their limit
    assert run(capacity.acquire("3", a, ARGS))["outcome"] == "full"        # and may not queue twice
    assert run(capacity.acquire("4", b, ARGS))["outcome"] == "acquired"    # a's waiter never blocks b
    assert run(capacity.acquire("5", c, ARGS))["outcome"] == "queued"      # every slot is busy
    assert run(capacity.acquire("6", d, ARGS))["outcome"] == "full"        # the queue is full
    assert run(capacity.acquire("1", a, ARGS))["outcome"] == "acquired"    # re-checking an active lease is idempotent
    assert run(capacity.status()) == {"active": 2, "queued": 2}


def test_queue_is_first_come_first_served_unless_the_waiter_is_at_its_own_limit():
    capacity = MemoryCapacity(Clock())
    a, b, c = "a" * 32, "b" * 32, "c" * 32
    run(capacity.acquire("a1", a, ARGS))
    run(capacity.acquire("b1", b, ARGS))
    assert run(capacity.acquire("a2", a, ARGS))["outcome"] == "queued"
    assert run(capacity.acquire("c1", c, ARGS))["outcome"] == "queued"
    run(capacity.release("b1", 0))
    # a2 waited first but member a still runs a1, so c1 takes the free slot.
    assert run(capacity.acquire("c1", c, ARGS))["outcome"] == "acquired"
    assert run(capacity.acquire("a2", a, ARGS))["outcome"] == "queued"
    run(capacity.release("a1", 0))
    assert run(capacity.acquire("a2", a, ARGS))["outcome"] == "acquired"


def test_abandoned_leases_expire_so_no_slot_is_lost():
    clock = Clock()
    capacity = MemoryCapacity(clock)
    run(capacity.acquire("crashed", "a" * 32, ARGS))
    run(capacity.acquire("alive", "b" * 32, ARGS))
    run(capacity.acquire("gone", "c" * 32, ARGS))            # queued, then its instance stops checking in
    clock.now = 7
    assert run(capacity.status()) == {"active": 2, "queued": 0}
    clock.now = 101
    assert run(capacity.status()) == {"active": 0, "queued": 0}
    assert run(capacity.acquire("next", "d" * 32, ARGS))["outcome"] == "acquired"


def test_daily_quotas_count_served_requests_and_their_tokens():
    capacity = MemoryCapacity(Clock())
    args = {**ARGS, "daily_tokens": 100}
    run(capacity.acquire("1", "a" * 32, args))
    run(capacity.release("1", 150))
    assert run(capacity.acquire("2", "a" * 32, args))["outcome"] == "quota"
    assert run(capacity.acquire("3", "b" * 32, args))["outcome"] == "acquired"


def test_waiting_gives_up_after_the_queue_time_and_leaves_no_entry(local_settings, monkeypatch):
    monkeypatch.setattr(local_capacity, "POLL_SECONDS", 0.01)
    local = replace(local_settings.local, max_concurrent=1, queue_seconds=1)
    capacity = MemoryCapacity()
    run(capacity.acquire("busy", "b" * 32, limits(local)))
    with pytest.raises(Exception) as failure:
        run(local_capacity.acquire(capacity, local, "mine", "a" * 32))
    assert failure.value.code == "local_capacity_full" and failure.value.safe_release
    assert run(capacity.status()) == {"active": 1, "queued": 0}


# Auto

def local_ranked(settings, requirements, usable=None, **changes):
    return rank(settings.models, profile(settings, **changes), requirements, POLICY, NOW, settings,
                usable or (lambda model: model.enabled))


@pytest.mark.parametrize("task, difficulty, prompt", [
    ("conversation", 1, "What day is it today?"), ("writing", 1, "Fix this sentence: me and him goes there"),
    ("transform", 1, "Translate 'good morning' to French"), ("support", 1, "Reply: your order ships tomorrow"),
    ("conversation", 2, "Hi there! What can you help me with?"), ("conversation", 2, "Hola, ¿qué tal?"),
    ("writing", 2, "Write a short email to my team saying the meeting moves to Friday"),
    ("writing", 2, "Escríbeme un correo para pedir el día libre el viernes"),
])
def test_auto_keeps_the_free_model_for_simple_things(settings, task, difficulty, prompt):
    decision = local_ranked(settings, needs(task=task, difficulty=difficulty), prompt=prompt)
    assert decision["status"] == "routed" and decision["candidates"][0]["model"] == LOCAL
    assert decision["reason"]["code"] == "free_model" and decision["candidates"][0]["expected_cost_usd"] == "0.0000000"
    # Paid fallbacks come after it, on other processors.
    assert all(candidate["model"] != LOCAL for candidate in decision["candidates"][1:])


@pytest.mark.parametrize("task, difficulty, prompt", [
    ("writing", 2, "Write a one-page proposal for a client onboarding process"),
    ("transform", 2, "Summarize this article in five bullet points: ..."),
    ("conversation", 2, "Explain how compound interest works with an example"),
    ("support", 2, "Draft a reply to a customer who was charged twice and is angry"),
    ("coding", 1, "Write a Python function that reverses a string"),
    ("document_analysis", 1, "What does this paragraph say about payment terms? ..."),
    ("writing", 2, "Write an email " + "with every detail of the project plan, " * 12),  # not a short email
])
def test_auto_sends_everything_else_to_a_paid_model_when_one_is_affordable(settings, task, difficulty, prompt):
    decision = local_ranked(settings, needs(task=task, difficulty=difficulty), prompt=prompt)
    assert decision["status"] == "routed" and decision["candidates"][0]["model"] != LOCAL
    assert LOCAL not in {candidate["model"] for candidate in decision["candidates"]}
    assert decision["excluded"].get("free_model_scope") == 1


def test_the_free_model_still_answers_when_no_paid_model_fits_the_budget_or_the_ceiling(settings):
    prompt = "Write a one-page proposal for a client onboarding process"
    broke = local_ranked(settings, needs(task="writing", difficulty=2), prompt=prompt, budget_usd=Decimal(0))
    assert [c["model"] for c in broke["candidates"]] == [LOCAL]
    capped = local_ranked(settings, needs(task="writing", difficulty=2), prompt=prompt, cost_ceiling_usd=Decimal(0))
    assert [c["model"] for c in capped["candidates"]] == [LOCAL]


def test_without_a_free_model_policy_every_level_it_meets_is_open_to_it(settings):
    policy = {key: value for key, value in POLICY.items() if key != "free_model"}
    decision = rank(settings.models, profile(settings, prompt="Write a one-page proposal"), needs(task="writing", difficulty=2),
                    policy, NOW, settings, lambda model: model.enabled)
    assert decision["candidates"][0]["model"] == LOCAL


@pytest.mark.parametrize("requirements, changes", [
    (needs(task="coding", difficulty=3), {}),                            # beyond its level
    (needs(task="math_reasoning", difficulty=2), {}),
    (needs(task="research", difficulty=1, search="required"), {}),      # needs web search
    (needs(task="writing", difficulty=2, output="file"), {}),           # needs a file
    (needs(task="writing", difficulty=2), {"attachments": ["pdf"]}),    # needs to read a PDF
    (needs(task="writing", difficulty=2), {"history": {"tokens": 13000}}),  # does not fit its 16K window
    (needs(task="writing", difficulty=2, language="ca"), {}),           # weaker in Catalan
])
def test_auto_uses_premium_models_when_the_free_model_is_not_suitable(settings, requirements, changes):
    decision = local_ranked(settings, requirements, **changes)
    assert decision["status"] == "routed"
    assert LOCAL not in {candidate["model"] for candidate in decision["candidates"]}


def test_auto_with_no_budget_routes_free_or_explains_without_charging(settings):
    simple = local_ranked(settings, needs(task="writing", difficulty=2), budget_usd=Decimal(0))
    assert simple["status"] == "routed" and [c["model"] for c in simple["candidates"]] == [LOCAL]
    hard = local_ranked(settings, needs(task="coding", difficulty=3), budget_usd=Decimal(0))
    assert hard["status"] == "insufficient_budget" and hard["candidates"] == []
    assert hard["alternatives"][0]["model"] == LOCAL and hard["alternatives"][0]["requires_confirmation"]


def test_auto_respects_the_ceiling_and_workspace_restrictions(settings):
    capped = local_ranked(settings, needs(task="writing", difficulty=2), cost_ceiling_usd=Decimal(0))
    assert [c["model"] for c in capped["candidates"]] == [LOCAL]
    allowed = [model for model in profile(settings)["eligible"] if model != LOCAL]
    restricted = local_ranked(settings, needs(task="writing", difficulty=2), eligible=allowed)
    assert LOCAL not in {c["model"] for c in restricted["candidates"]}
    excluded = local_ranked(settings, needs(task="writing", difficulty=2), excluded_models=[LOCAL])
    assert LOCAL not in {c["model"] for c in excluded["candidates"]}


def test_auto_leaves_out_an_unhealthy_server(settings):
    decision = local_ranked(settings, needs(task="writing", difficulty=2), usable=lambda model: model.enabled and not model.local)
    assert LOCAL not in {c["model"] for c in decision["candidates"]}


def route_body(settings, **changes):
    data = {"prompt": "Rewrite this sentence so it sounds more polite: send me the file", "eligible": profile(settings)["eligible"],
            "profile_mode": "provisional", "budget_usd": "5"}
    data.update(changes)
    return data


def test_route_skips_the_paid_classifier_when_only_free_models_are_affordable(local_settings, monkeypatch):
    original = CpuClassifier.decide

    def unsure(self, data, language):
        requirements, probabilities = original(self, data, language)
        requirements.escalation = ["task"]
        return requirements, probabilities
    monkeypatch.setattr(CpuClassifier, "decide", unsure)
    calls = []
    with app(local_settings, healthy_server(calls)) as api:
        response = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY},
                            json=route_body(local_settings, budget_usd="0", classifier_processors=["anthropic", "openai"]))
        decision = response.json()
        assert decision["classifier"]["used"] == "fallback" and decision["classifier"]["fallback"] == "free_only"
        assert decision["candidates"][0]["model"] == LOCAL
        assert all(call.url.host == "llm.example.test" and call.url.path in {"/v1/models", "/props"} for call in calls)


def test_route_steers_paying_members_away_from_a_saturated_server_but_lets_free_members_queue(local_settings):
    local_settings.local = replace(local_settings.local, max_concurrent=1)
    capacity = MemoryCapacity()
    run(capacity.acquire("running", "b" * 32, limits(local_settings.local)))
    run(capacity.acquire("waiting", "c" * 32, limits(local_settings.local)))
    with app(local_settings, healthy_server([]), capacity) as api:
        paying = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings)).json()
        assert paying["status"] == "routed" and LOCAL not in {c["model"] for c in paying["candidates"]}
        free = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": "8a1f6a52-0d6e-4f5e-9d1c-3b1a2f0c9e11"},
                        json=route_body(local_settings, budget_usd="0")).json()
        assert [c["model"] for c in free["candidates"]] == [LOCAL]


def test_route_leaves_out_the_free_model_when_its_health_check_fails(local_settings):
    with app(local_settings, lambda request: httpx.Response(503, json={"error": {"message": "Loading model"}})) as api:
        decision = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings)).json()
        assert decision["status"] == "routed" and LOCAL not in {c["model"] for c in decision["candidates"]}


@pytest.mark.parametrize("value, expected", [(None, 4096), ("2048", 2048), ("512", 512), ("8000", 8000), ("20000", 16384 - 512)])
def test_reply_reservation_is_configurable_and_always_leaves_room_for_input(monkeypatch, value, expected):
    from config import Settings
    if value is None:
        monkeypatch.delenv("LOCAL_LLM_MAX_OUTPUT_TOKENS", raising=False)
    else:
        monkeypatch.setenv("LOCAL_LLM_MAX_OUTPUT_TOKENS", value)
    settings = Settings()
    assert settings.models[LOCAL].max_output == expected
    # Paid models keep their own limits.
    assert settings.models["openai/gpt-6.2-sol"].max_output > 4096
    for bad in ("100", "200000", "lots"):
        monkeypatch.setenv("LOCAL_LLM_MAX_OUTPUT_TOKENS", bad)
        with pytest.raises(ValueError):
            Settings()


def test_route_survives_a_slow_or_failing_free_model_check(local_settings, monkeypatch):
    import auto.route as route_module
    monkeypatch.setattr(route_module, "LOCAL_STATE_SECONDS", 0.2)

    class Slow(MemoryCapacity):
        async def status(self):
            await asyncio.sleep(5)

    class Broken(MemoryCapacity):
        async def status(self):
            raise RuntimeError("unexpected")

    for capacity in (Slow(), Broken()):
        with app(local_settings, healthy_server([]), capacity) as api:
            response = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings))
            decision = response.json()
            assert response.status_code == 200 and decision["status"] == "routed", decision
            assert LOCAL not in {c["model"] for c in decision["candidates"]}, "an uncertain free model is left out"


def test_route_uses_the_last_health_result_and_refreshes_it_without_waiting(local_settings):
    # Every result expires at once, so each decision after the first finds an expired one.
    local_settings.local = replace(local_settings.local, health_seconds=0)
    answers = iter([httpx.Response(200, json={"data": [{"id": "qwen3.5-9b"}]})])
    calls = []

    def server(request):
        calls.append(request)
        return next(answers, httpx.Response(503, json={"error": {"message": "Loading model"}}))

    keys = iter(f"8a1f6a52-0d6e-4f5e-9d1c-3b1a2f0c9e{index:02d}" for index in range(10, 99))
    with app(local_settings, server) as api:
        decide = lambda: api.post("/v1/route", headers={**AUTH, "Idempotency-Key": next(keys)}, json=route_body(local_settings, budget_usd="0")).json()
        assert [c["model"] for c in decide()["candidates"]] == [LOCAL], "the first check on an instance is awaited"
        # The result has expired: it is still used, and a new check starts in the background.
        assert [c["model"] for c in decide()["candidates"]] == [LOCAL]
        for _ in range(50):
            decision = decide()
            if LOCAL not in {c["model"] for c in decision["candidates"]}:
                break
            time.sleep(0.02)
        assert LOCAL not in {c["model"] for c in decision["candidates"]}, "the failed refresh counts from then on"
        assert len(calls) >= 2


def test_an_unfinished_first_check_keeps_the_free_model_only_for_members_without_another_option(local_settings, monkeypatch):
    import auto.route as route_module
    import monitoring

    async def slow(self, model):
        await asyncio.sleep(1)
    monkeypatch.setattr(route_module, "LOCAL_HEALTH_WAIT", 0.05)
    monkeypatch.setattr(monitoring.ProviderStatus, "probe_local", slow)
    with app(local_settings, healthy_server([])) as api:
        paying = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings)).json()
        assert paying["status"] == "routed" and LOCAL not in {c["model"] for c in paying["candidates"]}
    with app(local_settings, healthy_server([])) as api:
        free = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings, budget_usd="0")).json()
        assert [c["model"] for c in free["candidates"]] == [LOCAL]


def test_a_failing_free_model_check_never_strands_a_member_without_budget(local_settings, monkeypatch):
    import auto.route as route_module

    async def broken(self, profile, now, free_only):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(route_module.Router, "_local_state", broken)
    with app(local_settings, healthy_server([])) as api:
        free = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings, budget_usd="0")).json()
        assert [c["model"] for c in free["candidates"]] == [LOCAL]


def test_diagnostics_check_the_free_server_instead_of_reporting_unverified(local_settings):
    calls = []
    local_settings.ops_token = "o" * 40
    with app(local_settings, healthy_server(calls)) as api:
        data = api.get("/internal/availability", headers={"Authorization": "Bearer " + "o" * 40}).json()["data"]
        assert data[LOCAL]["status"] == "operational"
        assert [call.url.path for call in calls] == ["/v1/models", "/props"]


# Regression: a paying member's greeting went to a paid model while the free one could answer it. Availability, not
# the task, decided it: on a cold instance the first check needed two round trips through the tunnel, an old failed
# check kept the free model out until some later request, and the capacity read waited behind the health check.

GREETING = "Hi there! What can you help me with?"


def first(decision):
    return decision["candidates"][0]["model"] if decision.get("candidates") else None


def test_a_cold_instance_routes_a_simple_request_to_the_free_model_without_waiting_for_the_slot_window(local_settings):
    calls = []
    healthy = healthy_server(calls, slot_context=16_384, slots=4)

    async def slow_window(request):
        if request.url.path == "/props":
            await asyncio.sleep(3)  # longer than routing would ever wait
        return healthy(request)

    with app(local_settings, slow_window) as api:
        started = time.monotonic()
        decision = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings, prompt=GREETING)).json()
        assert time.monotonic() - started < 2.5, "routing waits for health, not for the window read"
        assert decision["status"] == "routed" and first(decision) == LOCAL, decision
        assert decision["requirements"]["task"] == "conversation"
        # Paid models stay as fallbacks if the free model fails while answering.
        assert len(decision["candidates"]) > 1


def test_an_expired_failed_check_is_rechecked_before_the_free_model_is_left_out(local_settings):
    local_settings.local = replace(local_settings.local, health_seconds=0)
    down = {"value": True}
    healthy = healthy_server([], slot_context=16_384, slots=4)

    def server(request):
        if down["value"] and request.url.path == "/v1/models":
            return httpx.Response(502)
        return healthy(request)

    keys = iter(f"8a1f6a52-0d6e-4f5e-9d1c-3b1a2f0c9f{index:02d}" for index in range(10, 30))
    with app(local_settings, server) as api:
        decide = lambda: api.post("/v1/route", headers={**AUTH, "Idempotency-Key": next(keys)},
                                  json=route_body(local_settings, prompt=GREETING)).json()
        assert first(decide()) != LOCAL, "a server that is down is left out"
        down["value"] = False
        # The very next request sees the server back, instead of the failure recorded while it was down.
        assert first(decide()) == LOCAL


def test_the_capacity_read_overlaps_the_health_check(local_settings, monkeypatch):
    import auto.route as route_module
    monkeypatch.setattr(route_module, "LOCAL_STATE_SECONDS", 1.0)
    healthy = healthy_server([], slot_context=16_384, slots=4)

    async def slow_health(request):
        if request.url.path == "/v1/models":
            await asyncio.sleep(0.6)
        return healthy(request)

    class SlowCapacity(MemoryCapacity):
        async def status(self):
            await asyncio.sleep(0.6)
            return await super().status()

    # 0.6 s + 0.6 s one after the other would pass the 1 s limit and leave the free model out.
    with app(local_settings, slow_health, SlowCapacity()) as api:
        decision = api.post("/v1/route", headers={**AUTH, "Idempotency-Key": KEY}, json=route_body(local_settings, prompt=GREETING)).json()
        assert first(decision) == LOCAL, decision
