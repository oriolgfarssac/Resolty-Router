"""Auto checks every model's context against the App's measure of the reply before ranking anything."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from auto.classifier import Requirements
from auto.cost import context_need
from auto.rank import rank
from auto.route import load_policy, read_profile
from monitoring import ProviderStatus
from protocol import GatewayError
from test_gateway import settings  # noqa: F401

POLICY = load_policy()
LOCAL = "qwen/qwen3.5-9b:free"
HAIKU = "anthropic/claude-haiku-5.5"
LUNA = "openai/gpt-6-luna"


def needs(task="writing", difficulty=1):
    return Requirements(task=task, difficulty=difficulty, search="none", output="text", language="en", source="test")


def models_with_local(settings):
    return {**settings.models, LOCAL: replace(settings.models[LOCAL], enabled=True)}


def profile(eligible, context=None, budget="5", **changes):
    data = {"prompt": "hello", "language": "en", "attachments": [], "explicit": {"image": False, "file": False, "search": "default"},
            "history": {}, "eligible": eligible, "excluded_models": [], "excluded_creators": [],
            "budget_usd": Decimal(budget), "cost_ceiling_usd": None, "classifier_processors": [],
            "profile_mode": "provisional", "model_stats": {}, "requested": None, "context": context}
    data.update(changes)
    return data


def measure(fixed=200, optional=0, history=0, window=120_000, output=16_384, files=()):
    return {"fixed_tokens": fixed, "optional_tokens": optional, "history_tokens": history, "window_tokens": window,
            "output_tokens": output, "files": list(files)}


def decide(models, data, task="writing", difficulty=1):
    return rank(models, data, needs(task, difficulty), POLICY, NOW, SETTINGS["value"], lambda model: True)


SETTINGS = {}
NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def bound(settings):
    SETTINGS["value"] = settings
    yield


def left(decision, model):
    return next(entry for entry in decision["left_out"] if entry["model"] == model)


# Integrations

def test_the_route_request_accepts_known_integrations_only(settings):
    base = {"prompt": "hi", "eligible": [HAIKU]}
    data = read_profile({**base, "data_origin": "google",
                         "explicit": {"search": "off", "integrations": ["calendar", "notion", "gmail", "github", "drive"]}}, settings)
    assert data["explicit"]["integrations"] == ["calendar", "drive", "github", "gmail", "notion"]
    for bad in (["slack"], "notion", [{"notion": True}], [["notion"]]):
        with pytest.raises(GatewayError):
            read_profile({**base, "explicit": {"integrations": bad}}, settings)


# The measure itself

def test_the_route_request_accepts_counts_only(settings):
    base = {"prompt": "hi", "eligible": [HAIKU]}
    data = read_profile({**base, "context": measure(files=[{"kind": "pdf", "bytes": 10}])}, settings)
    assert data["context"]["fixed_tokens"] == 200 and data["context"]["files"] == [{"kind": "pdf", "bytes": 10}]
    assert read_profile(base, settings)["context"] is None
    for bad in ({"fixed_tokens": 0}, {"fixed_tokens": 5, "text": "secret"}, {"fixed_tokens": "5"},
                {"fixed_tokens": 5, "files": [{"kind": "exe", "bytes": 1}]}):
        with pytest.raises(GatewayError):
            read_profile({**base, "context": bad}, settings)


def test_the_need_mirrors_the_apps_budget(settings):
    local = settings.models[LOCAL]
    need = context_need(local, profile([LOCAL], measure(fixed=1_000, optional=500, history=700)), POLICY)
    # The free model reserves its whole reply: 16,384 - 4,096 = 12,288 tokens for input.
    assert need == {"complete": 2_200, "required": 1_000, "limit": local.context - local.max_output}
    haiku = settings.models[HAIKU]
    need = context_need(haiku, profile([HAIKU], measure(fixed=1_000, files=[{"kind": "text_file", "bytes": 30_000},
                                                                            {"kind": "pdf", "bytes": 5}, {"kind": "pdf", "bytes": 5}])), POLICY)
    # Each attachment counts: a text file by its size, every PDF on its own.
    assert need["required"] == 1_000 + 10_001 + 2 * POLICY["tokens"]["attachment"]["pdf"]
    assert need["limit"] == min(120_000, haiku.max_input or haiku.context, haiku.context - min(16_384, haiku.max_output))


# Selection

def test_project_instructions_and_memory_keep_a_long_request_off_the_free_model(settings):
    models = models_with_local(settings)
    small = decide(models, profile([LOCAL, HAIKU], measure(fixed=400)))
    assert small["candidates"][0]["model"] == LOCAL
    # The same short message in a project with long instructions and saved memory no longer fits the free window.
    big = decide(models, profile([LOCAL, HAIKU], measure(fixed=11_900, optional=600)))
    assert big["status"] == "routed" and LOCAL not in {c["model"] for c in big["candidates"]}
    entry = left(big, LOCAL)
    assert entry["reason"] == "context:local_window" and entry["need_tokens"] == 12_500 and entry["limit_tokens"] == 12_288


def test_a_long_conversation_never_goes_to_the_free_model_with_its_history_cut(settings):
    models = models_with_local(settings)
    decision = decide(models, profile([LOCAL, HAIKU], measure(fixed=300, history=13_000)))
    assert decision["candidates"][0]["model"] == HAIKU and left(decision, LOCAL)["reason"] == "context:local_window"


def test_the_free_model_is_never_a_fallback_that_cannot_fit(settings):
    models = models_with_local(settings)
    decision = decide(models, profile([LOCAL, HAIKU, LUNA], measure(fixed=12_500)))
    assert LOCAL not in {c["model"] for c in decision["candidates"]}
    assert len(decision["candidates"]) >= 2  # every fallback listed fits too


def test_a_conversation_longer_than_any_window_keeps_routing_with_its_oldest_turns_out(settings):
    models = models_with_local(settings)
    decision = decide(models, profile([LOCAL, HAIKU, LUNA], measure(fixed=2_000, history=400_000)))
    assert decision["status"] == "routed" and decision["candidates"]
    assert left(decision, LOCAL)["reason"] == "context:local_window"


def test_a_model_holding_the_whole_conversation_ranks_before_one_that_would_cut_it(settings):
    models = dict(settings.models)
    small = replace(models[LUNA], context=40_000, max_input=None, max_output=8_000)
    models[LUNA] = small
    decision = decide(models, profile([LUNA, HAIKU], measure(fixed=1_000, history=60_000)))
    assert decision["candidates"][0]["model"] == HAIKU


def test_a_request_no_model_can_hold_is_a_context_limit_with_numbers(settings):
    models = models_with_local(settings)
    decision = decide(models, profile([LOCAL], measure(fixed=12_500), budget="0"))
    assert decision["status"] == "context_limit" and decision["candidates"] == []
    assert decision["context"] == {"need_tokens": 12_500, "largest_limit_tokens": 12_288}
    every = decide(models, profile([LOCAL, HAIKU], measure(fixed=130_000)))
    assert every["status"] == "context_limit"


def test_unavailable_models_are_left_out_before_context_and_the_rest_still_route(settings):
    models = models_with_local(settings)
    decision = rank(models, profile([LOCAL, HAIKU, LUNA], measure(fixed=12_500)), needs(), POLICY, NOW, settings,
                    lambda model: model.id != HAIKU)
    assert left(decision, HAIKU)["reason"] == "unavailable"
    assert decision["candidates"][0]["model"] == LUNA


def test_attachments_keep_the_text_only_free_model_out(settings):
    models = models_with_local(settings)
    decision = decide(models, profile([LOCAL, HAIKU], measure(fixed=100, files=[{"kind": "text_file", "bytes": 100}]),
                                      attachments=["text_file"]))
    assert left(decision, LOCAL)["reason"] == "capability:reads_text_file"


def test_a_large_attachment_rules_out_models_it_overflows(settings):
    models = dict(settings.models)
    models[LUNA] = replace(models[LUNA], context=40_000, max_input=None, max_output=8_000)
    data = profile([LUNA, HAIKU], measure(fixed=500, files=[{"kind": "text_file", "bytes": 150_000}]), attachments=["text_file"])
    decision = decide(models, data)
    assert decision["candidates"][0]["model"] == HAIKU and left(decision, LUNA)["reason"] == "context"


# The window the server really has

def run(coroutine):
    return asyncio.run(coroutine)


def test_the_local_window_follows_the_servers_slots(settings):
    settings.local = replace(settings.local, url="https://llm.example.test")
    model = settings.models[LOCAL]

    def server(slot, slots):
        def handler(request):
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": model.native}]})
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": slot}, "total_slots": slots})
        return handler

    async def probe(handler, status=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            status = status or ProviderStatus(client, settings)
            status.client = client
            await status.probe_local(model)
            return status

    # --ctx-size 16384 with --parallel 8 leaves 2,048 tokens a request, not the catalog's window.
    status = run(probe(server(2_048, 8)))
    assert status.local_windows[LOCAL] == {"slot_context": 2_048, "slots": 8}
    effective = status.effective(model)
    # The reply keeps its quarter of the real window, not of the catalog's.
    assert effective.context == 2_048 and effective.max_output == 512
    # A 4K slot (the earlier sizing) gives today's 1,024-token replies.
    assert run(probe(server(4_096, 10))).effective(model).max_output == 1_024
    # 1,600 tokens fit the catalog's 16K window but not the 2K slot the server really gives a request.
    assert decide(models_with_local(settings), profile([LOCAL, HAIKU], measure(fixed=1_600)))["candidates"][0]["model"] == LOCAL
    decision = decide(status.effective_models(models_with_local(settings)), profile([LOCAL, HAIKU], measure(fixed=1_600)))
    assert left(decision, LOCAL)["limit_tokens"] == 2_048 - effective.max_output
    # A correctly sized server keeps the catalog window; a failed read keeps the last verified one.
    assert run(probe(server(16_384, 4))).effective(model) is model
    failing = lambda request: (httpx.Response(200, json={"data": [{"id": model.native}]}) if request.url.path == "/v1/models"
                               else httpx.Response(404))
    assert run(probe(failing, status)).local_windows[LOCAL]["slot_context"] == 2_048
