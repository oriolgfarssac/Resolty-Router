"""Google user data (from the Calendar and Gmail integrations) reaches only providers cleared to process it."""
import json
from dataclasses import replace

import httpx
import pytest

from auto.route import read_profile
from config import GOOGLE_DATA_PROVIDERS, Settings
from protocol import GatewayError
from tests.test_context import BODY as SUMMARY_BODY, reply as summary_reply
from tests.test_gateway import AUTH, client, settings  # noqa: F401
from tests.test_memory import BODY as MEMORY_BODY

GOOGLE = {**AUTH, "X-Resolty-Data-Origin": "google"}
CLAUDE = "anthropic/claude-sonnet-5.5"
GPT = "openai/gpt-6.2-sol"
GEMINI = "google/gemini-3.8-flash"
MISTRAL = "mistralai/mistral-small-2603"
GEMINI_PREVIEW = "google/gemini-3.1-pro-preview"
LOCAL = "qwen/qwen3.5-9b:free"


def test_only_providers_whose_api_terms_exclude_training_are_cleared_by_default(settings):
    assert GOOGLE_DATA_PROVIDERS == {"openai", "anthropic", "resolty"}
    assert {model: settings.google_data_eligible(settings.models[model]) for model in (CLAUDE, GPT, LOCAL, GEMINI, MISTRAL)} == {
        CLAUDE: True, GPT: True, LOCAL: True, GEMINI: False, MISTRAL: False}


def test_the_list_is_configurable_but_a_preview_model_is_never_cleared(monkeypatch, settings):
    monkeypatch.setenv("GATEWAY_GOOGLE_DATA_PROVIDERS", json.dumps(["anthropic", "google"]))
    configured = Settings()
    assert configured.google_data_providers == {"anthropic", "google"}
    assert configured.google_data_eligible(configured.models[GEMINI])
    assert not configured.google_data_eligible(configured.models[GEMINI_PREVIEW])
    assert not configured.google_data_eligible(configured.models[GPT])
    monkeypatch.setenv("GATEWAY_GOOGLE_DATA_PROVIDERS", json.dumps(["unknown"]))
    with pytest.raises(ValueError):
        Settings()


def test_the_catalog_marks_which_models_may_process_google_data(settings):
    with client(settings, lambda request: httpx.Response(500)) as api:
        rows = {row["id"]: row for row in api.get("/v1/models", headers=AUTH).json()["data"]}
    assert rows[CLAUDE]["google_data"] is True and rows[GPT]["google_data"] is True
    assert rows[GEMINI]["google_data"] is False and rows[MISTRAL]["google_data"] is False


def test_google_data_is_never_turned_into_memories(settings):
    calls = []
    with client(settings, lambda request: calls.append(request) or httpx.Response(500)) as api:
        response = api.post("/v1/memory/extract", headers=GOOGLE, json=MEMORY_BODY)
    assert response.status_code == 403 and response.json()["error"]["type"] == "processor_not_eligible" and not calls


def test_a_cleared_provider_may_summarize_a_google_conversation_and_others_are_refused_before_any_call(settings):
    calls = []
    handler = lambda request: calls.append(request) or httpx.Response(200, json=summary_reply("- Meeting on Friday."))  # noqa: E731
    with client(settings, handler) as api:
        assert api.post("/v1/context/summarize", headers=GOOGLE, json=SUMMARY_BODY).status_code == 200
    assert len(calls) == 1
    calls.clear()
    settings.google_data_providers = frozenset({"openai"})
    with client(settings, handler) as api:
        response = api.post("/v1/context/summarize", headers=GOOGLE, json=SUMMARY_BODY)
    assert response.status_code == 403 and response.json()["error"]["type"] == "processor_not_eligible" and not calls


def test_an_unknown_data_origin_is_refused(settings):
    calls = []
    with client(settings, lambda request: calls.append(request) or httpx.Response(500)) as api:
        response = api.post("/v1/context/summarize", headers={**AUTH, "X-Resolty-Data-Origin": "gmail"}, json=SUMMARY_BODY)
    assert response.status_code == 400 and not calls


def route_body(**changes):
    return {"prompt": "@calendar what's on Friday?", "explicit": {"search": "off", "integrations": ["calendar"]},
            "eligible": [CLAUDE, GPT, GEMINI, MISTRAL], "classifier_processors": ["anthropic", "openai"], **changes}


def test_auto_ranks_and_classifies_google_data_only_with_cleared_providers(settings):
    profile = read_profile(route_body(data_origin="google"), settings)
    assert profile["eligible"] == [CLAUDE, GPT] and profile["data_origin"] == "google"
    settings.google_data_providers = frozenset({"openai", "resolty"})
    assert read_profile(route_body(data_origin="google"), settings)["classifier_processors"] == ["openai"]
    # Without Google data nothing is narrowed.
    assert read_profile(route_body(explicit={"search": "off", "integrations": []}), settings)["eligible"] == [CLAUDE, GPT, GEMINI, MISTRAL]
    with pytest.raises(GatewayError) as refused:
        read_profile(route_body(data_origin="google", eligible=[GEMINI, MISTRAL]), settings)
    assert refused.value.code == "processor_not_eligible"
    with pytest.raises(GatewayError):
        read_profile(route_body(data_origin="drive"), settings)


def test_a_chat_with_google_data_is_refused_for_an_uncleared_model_before_any_provider_call(settings):
    calls = []
    body = {"model": MISTRAL, "messages": [{"role": "user", "content": "Summarize my calendar"}], "stream": False, "max_tokens": 50}
    with client(settings, lambda request: calls.append(request) or httpx.Response(500)) as api:
        response = api.post("/v1/chat/completions", headers={**GOOGLE, "Idempotency-Key": "33333333-3333-4333-8333-333333333333"}, json=body)
    assert response.status_code == 403 and response.json()["error"]["type"] == "processor_not_eligible" and not calls


def test_a_route_request_naming_a_google_integration_is_google_data_even_without_the_origin(settings):
    for mention in ("calendar", "gmail", "drive"):
        untagged = read_profile(route_body(explicit={"search": "off", "integrations": [mention]}), settings)
        tagged = read_profile(route_body(explicit={"search": "off", "integrations": [mention]}, data_origin="google"), settings)
        assert untagged["data_origin"] == tagged["data_origin"] == "google"
        assert untagged["eligible"] == tagged["eligible"] == [CLAUDE, GPT]
        assert untagged["classifier_processors"] == tagged["classifier_processors"]
    # Notion and GitHub aren't Google data.
    assert read_profile(route_body(explicit={"search": "off", "integrations": ["notion"]}), settings)["data_origin"] is None


def test_a_single_model_can_be_kept_out_even_when_its_provider_is_cleared(monkeypatch, settings):
    monkeypatch.setenv("GATEWAY_GOOGLE_DATA_PROVIDERS", json.dumps(["anthropic", "mistral"]))
    monkeypatch.setenv("GATEWAY_GOOGLE_DATA_EXCLUDED_MODELS", json.dumps([MISTRAL]))
    configured = Settings()
    assert configured.google_data_eligible(configured.models["mistralai/mistral-large-4-0"])
    assert not configured.google_data_eligible(configured.models[MISTRAL])
    monkeypatch.setenv("GATEWAY_GOOGLE_DATA_EXCLUDED_MODELS", "{}")
    with pytest.raises(ValueError):
        Settings()
