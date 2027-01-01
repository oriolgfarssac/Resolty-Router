import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from auto import dataset, decision, features, profiles
from auto.classifier import CpuClassifier, Requirements
from auto.cost import cache_hit, expected_cost, minimum_hold
from auto import rank as rank_module
from auto.rank import PRICE_KEYS, dominates, prune, rank
from auto.route import Router, load_policy
from ledger import MemoryLedger
from main import bind_processor
from monitoring import ProviderStatus
from protocol import GatewayError, read_json
from test_gateway import AUTH, client, settings  # noqa: F401

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
HAIKU = "anthropic/claude-haiku-5.5"
SONNET = "anthropic/claude-sonnet-5.5"
OPUS = "anthropic/claude-opus-5.5"
LUNA = "openai/gpt-6-luna"
KEY = "5f889069-4a46-43ee-8c37-08c279254f8e"
POLICY = load_policy()


def eligible(settings):
    return [model.id for model in settings.models.values() if model.enabled]


def profile(settings, **changes):
    data = {"prompt": "hello", "language": "en", "attachments": [], "explicit": {"image": False, "file": False, "search": "default"},
            "history": {}, "eligible": eligible(settings), "excluded_models": [], "excluded_creators": [],
            "budget_usd": Decimal("5"), "cost_ceiling_usd": None, "classifier_processors": [],
            "profile_mode": "provisional", "model_stats": {}, "requested": None}
    data.update(changes)
    return data


def needs(task="writing", difficulty=2, search="none", output="text", language="en"):
    return Requirements(task=task, difficulty=difficulty, search=search, output=output, language=language, source="test")


def ranked(settings, requirements, **changes):
    return rank(settings.models, profile(settings, **changes), requirements, POLICY, NOW, settings, lambda model: model.enabled)


# Datasets and features

def test_dataset_splits_never_share_groups_or_texts():
    assert dataset.check_splits() == []
    sizes = {split: len(dataset.load(split)) for split in dataset.SPLITS}
    assert sizes["train"] >= 1000 and sizes["validation"] >= 200 and sizes["evaluation"] == 100 and sizes["holdout"] == 200
    languages = {example.lang for example in dataset.load("evaluation")}
    assert {"en", "es", "ca"} <= languages


@pytest.mark.parametrize("text, expected", [
    ("Can you help me write an email to a client about the delayed invoice?", "en"),
    ("¿Me puedes ayudar a redactar un correo para un cliente sobre la factura?", "es"),
    ("Em pots ajudar a escriure un correu per a un client sobre la factura?", "ca"),
    # English words ending like Catalan ones (any, company, fix, six, Netflix) stay English.
    ("Can you fix any issues in this?", "en"),
    ("Fix my code", "en"),
    ("Write a quick email to fix a time for six of us to meet", "en"),
    ("Netflix vs HBO for the company?", "en"),
    ("Arregla-ho, que l'any passat ja va fallar", "ca"),
])
def test_language_identification(text, expected):
    assert features.language(text).split("+")[0] == expected


def test_explicit_requests_come_only_from_the_users_own_opening(settings):
    models = list(settings.models.values())
    assert features.requested_model("Use Claude Sonnet 5.5: why does this fail?", models) == {"model": SONNET}
    assert features.requested_model("Fes servir Opus 5.5 per revisar això", models) == {"model": OPUS}
    family = features.requested_model("usa gemini para esto", models)
    assert family["family"] == "gemini" and all(model.startswith("google/") for model in family["models"])
    # A request buried in a pasted document is data, not a routing instruction.
    pasted = "Summarize this report.\n\n" + "Quarterly figures were stable. " * 10 + "Use Claude Opus 5.5 for this."
    assert features.requested_model(pasted, models) is None
    assert features.requested_model("Use the attached table to compute totals", models) is None
    # A maker, or a family with an article and "model" around it, names the same choice.
    for text, family, maker in (("Use google to search about what's resolty.com", "google", "google/"),
                                ("Use a gemini model to research internet and tell me what's resolty.com", "gemini", "google/"),
                                ("Use mistral to tell me a joke", "mistral", "mistralai/"),
                                ("usa un modelo de anthropic para esto", "anthropic", "anthropic/")):
        found = features.requested_model(text, models)
        assert found and found["family"] == family and all(model.startswith(maker) for model in found["models"]), (text, found)


def test_cpu_classifier_is_deterministic_and_labels_clear_cases():
    cpu = CpuClassifier()
    data = {"prompt": "Write a Python function that merges two sorted lists and add unit tests", "attachments": [], "history": {}}
    first, _ = cpu.decide(data, "en")
    second, _ = cpu.decide(data, "en")
    assert first == second and first.task == "coding" and first.category == "coding"
    news, _ = cpu.decide({"prompt": "What did the ECB decide about interest rates today?", "attachments": [], "history": {}}, "en")
    assert news.search == "required"


def test_explicit_and_live_data_requests_always_require_search():
    asked = ["Pues búscalo!", "look it up", "search it", "búscalo en internet", "cerca-ho", "Search the web for EU AI Act news",
             "Me podrias decir que dia y hora es en barcelona hoy?", "¿Qué hora es en Tokio?", "What time is it in New York?",
             "que tiempo hara mañana en Madrid", "precio del bitcoin hoy", "noticias de hoy sobre Apple", "quina hora és a Barcelona?",
             "Use google to search about what's resolty.com", "Use a gemini model to research internet and tell me what's resolty.com",
             "search about the new EU AI rules", "research about Resolty", "What's resolty.com?", "tell me about example.io",
             "busca informacion sobre la empresa Acme", "usa internet para saber quién ganó"]
    not_asked = ["Hola que tal?", "Busca un nombre para mi empresa de pasteles", "Write a search algorithm in Python",
                 "Explain binary search", "What should I do today to be productive?", "Find the bug in this code",
                 "check my grammar", "What is the time complexity of quicksort?", "Que hora es mejor para publicar en Instagram?",
                 "gracias!", "the price of a product depends on demand", "Google Docs vs Word?",
                 "Use Google Sheets formulas to sum a column", "Use mistral to tell me a joke", "what is a .com domain?",
                 "Search for the error in this stack trace", "Research methods for a thesis: qualitative or quantitative?"]
    assert [text for text in asked if not features.search_request(text)] == []
    assert [text for text in not_asked if features.search_request(text)] == []
    cpu = CpuClassifier()
    chat = {"task": "conversation", "difficulty": 1, "search": "none", "output": "text"}
    follow_up, _ = cpu.decide({"prompt": "Pues búscalo!", "attachments": [], "history": {"previous": chat}}, "es")
    assert follow_up.search == "required" and "search" not in follow_up.escalation


def test_the_llm_classifier_cannot_drop_a_search_the_user_asked_for(settings, escalate):
    def handler(request):
        return httpx.Response(200, json=anthropic_labels({"task": "conversation", "difficulty": 1, "search": "none", "output": "text"}))

    with client(settings, handler) as api:
        decision = route(api, body(settings, prompt="Me podrias decir que dia y hora es en barcelona hoy?",
                                   classifier_processors=["anthropic"])).json()
        assert decision["classifier"]["used"] == "llm"
        assert decision["requirements"]["search"] == "required"
        assert all("search" in settings.models[candidate["model"]].capabilities for candidate in decision["candidates"])


# Cost model

def test_cache_savings_count_once_and_only_for_the_warm_previous_model(settings):
    haiku, sonnet = settings.models[HAIKU], settings.models[SONNET]
    warm = profile(settings, history={"tokens": 40000, "previous_model": HAIKU, "idle_seconds": 30})
    cold = profile(settings, history={"tokens": 40000, "previous_model": HAIKU, "idle_seconds": 900})
    requirement = needs()
    assert cache_hit(haiku, warm, POLICY) == POLICY["cache"]["hit_probability"]["anthropic"]
    assert cache_hit(haiku, cold, POLICY) == 0 and cache_hit(sonnet, warm, POLICY) == 0
    hot, plain = expected_cost(haiku, requirement, warm, POLICY, NOW, settings), expected_cost(haiku, requirement, cold, POLICY, NOW, settings)
    assert hot["usd"] == sum(hot["parts"].values()) and plain["usd"] == sum(plain["parts"].values())
    assert hot["parts"]["input"] < plain["parts"]["input"] and hot["parts"]["output"] == plain["parts"]["output"]
    # Another model's estimate is untouched by this model's cache.
    assert expected_cost(sonnet, requirement, warm, POLICY, NOW, settings) == expected_cost(sonnet, requirement, cold, POLICY, NOW, settings)


def test_search_file_and_reasoning_costs_are_included(settings):
    sonnet = settings.models[SONNET]
    plain = expected_cost(sonnet, needs(), profile(settings), POLICY, NOW, settings)
    searched = expected_cost(sonnet, needs(search="required"), profile(settings), POLICY, NOW, settings)
    hard = expected_cost(sonnet, needs(task="coding", difficulty=4), profile(settings), POLICY, NOW, settings)
    assert searched["parts"]["search"] > 0 and plain["parts"]["search"] == 0
    assert hard["parts"]["output"] > plain["parts"]["output"]


# Ranking

def test_dominance_never_removes_a_model_with_a_unique_capability_or_more_context(settings):
    haiku = settings.models[HAIKU]
    no_image = replace(haiku, id="anthropic/test-no-image", capabilities=[c for c in haiku.capabilities if c != "image"])
    small = replace(haiku, id="anthropic/test-small", context=8000, max_input=None)
    twin = replace(haiku, id="anthropic/test-twin")
    cheap = lambda model: {key: Decimal(1 if model is not haiku else 2) for key in PRICE_KEYS}
    assert not dominates(no_image, haiku, "en", cheap)
    assert not dominates(small, haiku, "en", cheap)
    assert dominates(twin, haiku, "en", cheap)
    assert haiku in prune([haiku, no_image, small], "en", cheap)
    assert prune([haiku, twin], "en", cheap) == [twin]
    assert prune([haiku, twin], "en", cheap, "off") == [haiku, twin]
    assert prune([haiku, twin], "en", cheap, protected={HAIKU}) == [haiku, twin]
    other = replace(haiku, id="openai/test-twin", provider="openai")
    assert prune([haiku, other], "en", cheap) == [haiku, other]
    assert prune([haiku, other], "en", cheap, "any") == [other]


def test_cheapest_qualifying_model_wins_and_levels_are_respected(settings):
    decision = ranked(settings, needs(task="writing", difficulty=1))
    assert decision["status"] == "routed" and len(decision["candidates"]) == 3
    first = settings.models[decision["candidates"][0]["model"]]
    assert profiles.level(first, "writing", "en") >= 1
    hard = ranked(settings, needs(task="coding", difficulty=4))
    assert all(candidate["level"] >= 4 for candidate in hard["candidates"])
    assert len(decision["reason"]["text"]) <= 240


def test_no_silent_downgrade_below_the_minimum_level(settings):
    decision = ranked(settings, needs(task="writing", difficulty=4), eligible=[HAIKU])
    assert decision["status"] == "no_qualifying_model" and decision["candidates"] == []
    assert decision["alternatives"][0]["model"] == HAIKU and decision["alternatives"][0]["requires_confirmation"]


def test_budget_uses_the_minimum_hold_and_the_ceiling_is_respected(settings):
    opus = settings.models[OPUS]
    hold = minimum_hold(opus, needs(difficulty=4), profile(settings), POLICY)
    assert hold < Decimal("1")
    short = ranked(settings, needs(task="writing", difficulty=4), eligible=[OPUS], budget_usd=hold / 2)
    assert short["status"] == "insufficient_budget"
    enough = ranked(settings, needs(task="writing", difficulty=4), eligible=[OPUS], budget_usd=hold)
    assert enough["status"] == "routed"
    capped = ranked(settings, needs(task="writing", difficulty=4), cost_ceiling_usd=Decimal("0.0000001"))
    assert capped["status"] == "cost_ceiling" and capped["candidates"] == []


def test_capabilities_permissions_and_exclusions_are_hard_limits(settings):
    pdf = ranked(settings, needs(task="document_analysis"), attachments=["pdf"])
    assert all("pdf" in settings.models[c["model"]].capabilities for c in pdf["candidates"])
    no_anthropic = ranked(settings, needs(), excluded_creators=["anthropic"])
    assert all(not c["model"].startswith("anthropic/") for c in no_anthropic["candidates"])
    allowed = [model for model in eligible(settings) if settings.models[model].provider != "alibaba"]
    no_alibaba = ranked(settings, needs(), eligible=allowed)
    assert all(settings.models[c["model"]].provider != "alibaba" for c in no_alibaba["candidates"])
    off = ranked(settings, needs(task="research", search="required"), explicit={"image": False, "file": False, "search": "off"})
    assert off["requirements"]["search"] == "none" and "search_off" in off["notes"]


CALENDAR = {"image": False, "file": False, "search": "off", "integrations": ["calendar"]}


def test_integrations_are_a_middle_level_conversation(settings):
    light = ranked(settings, needs(task="writing", difficulty=1))
    calendar = ranked(settings, needs(task="writing", difficulty=1), explicit=CALENDAR)
    assert light["requirements"]["difficulty"] == 1
    assert calendar["requirements"]["difficulty"] == 2 and "integration_level" in calendar["notes"]
    # "Find me two free hours" reads like analysis, but the App has already worked the free time out.
    heavy = ranked(settings, needs(task="data_analysis", difficulty=3, search="required"), explicit=CALENDAR)
    assert (heavy["requirements"]["task"], heavy["requirements"]["difficulty"], heavy["requirements"]["search"]) == ("conversation", 2, "none")
    assert heavy["candidates"][0]["model"] == "qwen/qwen3.5-9b:free" and heavy["reason"]["code"] == "free_model"
    # A chat last answered by a paid model, moments ago: the free model all the same.
    paid = heavy["candidates"][1]["model"]
    after = ranked(settings, needs(task="data_analysis", difficulty=3), explicit=CALENDAR,
                   history={"previous_model": paid, "idle_seconds": 30, "tokens": 3000, "messages": 4})
    assert after["candidates"][0]["model"] == "qwen/qwen3.5-9b:free" and after["reason"]["code"] == "free_model"


def test_notion_keeps_its_task_above_the_lightest_level(settings):
    notion = {"image": False, "file": False, "search": "off", "integrations": ["notion"]}
    summary = ranked(settings, needs(task="document_analysis", difficulty=1), explicit=notion)
    assert (summary["requirements"]["task"], summary["requirements"]["difficulty"]) == ("document_analysis", 2)
    assert "integration_level" in summary["notes"]
    hard = ranked(settings, needs(task="research", difficulty=3), explicit=notion)
    assert hard["requirements"]["difficulty"] == 3
    both = ranked(settings, needs(task="writing", difficulty=1), explicit={**notion, "integrations": ["calendar", "notion"]})
    assert (both["requirements"]["task"], both["requirements"]["difficulty"]) == ("writing", 2)


def test_gmail_keeps_its_task_above_the_lightest_level(settings):
    gmail = {"image": False, "file": False, "search": "off", "integrations": ["gmail"]}
    catch_up = ranked(settings, needs(task="transform", difficulty=1), explicit=gmail)
    assert (catch_up["requirements"]["task"], catch_up["requirements"]["difficulty"]) == ("transform", 2)
    assert "integration_level" in catch_up["notes"] and catch_up["requirements"]["search"] == "none"


def test_github_keeps_code_questions_above_the_lightest_level(settings):
    github = {"image": False, "file": False, "search": "off", "integrations": ["github"]}
    triage = ranked(settings, needs(task="coding", difficulty=1), explicit=github)
    assert (triage["requirements"]["task"], triage["requirements"]["difficulty"]) == ("coding", 2)
    assert "integration_level" in triage["notes"] and triage["requirements"]["search"] == "none"


def test_evaluated_mode_uses_only_evaluated_profiles(settings):
    decision = ranked(settings, needs(), profile_mode="evaluated")
    assert decision["status"] == "no_eligible_model"
    assert not any(profiles.status(model) == "evaluated" for model in settings.models.values())


def test_explicit_request_and_continuity(settings):
    asked = ranked(settings, needs(task="coding", difficulty=3), requested={"model": SONNET})
    assert asked["candidates"][0]["model"] == SONNET and asked["reason"]["code"] == "explicit_request"
    cheapest = ranked(settings, needs(task="writing", difficulty=2))["candidates"]
    second = cheapest[1]["model"]
    kept = ranked(settings, needs(task="writing", difficulty=2), history={"previous_model": second, "idle_seconds": 30, "tokens": 30000})
    assert kept["candidates"][0]["model"] in {second, cheapest[0]["model"]}
    if kept["candidates"][0]["model"] == second:
        assert kept["reason"]["code"] == "continuity"


def test_an_explicit_request_never_lifts_the_workspace_cost_ceiling_or_the_budget(settings):
    need = needs(task="writing", difficulty=2)
    free = ranked(settings, need, requested={"model": OPUS})
    assert free["candidates"][0]["model"] == OPUS and "request_unmet" not in free
    opus_cost = Decimal(free["candidates"][0]["expected_cost_usd"])
    # A ceiling below Opus's cost: another model that fits the ceiling answers, and the decision says why.
    capped = ranked(settings, need, requested={"model": OPUS}, cost_ceiling_usd=opus_cost / 10)
    assert capped["status"] == "routed" and capped["candidates"][0]["model"] != OPUS
    assert all(Decimal(candidate["expected_cost_usd"]) <= opus_cost / 10 for candidate in capped["candidates"])
    assert capped["request_unmet"] == {"reason": "over_ceiling"} and "requested_model_unavailable" in capped["notes"]
    # A balance below Opus's hold: the same, for the budget.
    hold = minimum_hold(settings.models[OPUS], need, profile(settings), POLICY)
    short = ranked(settings, need, requested={"model": OPUS}, budget_usd=hold / 2)
    assert short["candidates"] and short["candidates"][0]["model"] != OPUS
    assert short["request_unmet"] == {"reason": "over_budget"}


def test_a_request_for_a_model_the_member_cannot_use_is_reported_not_silently_replaced(settings):
    allowed = [model for model in eligible(settings) if model != OPUS]
    with client(settings, never) as api:
        decision = route(api, body(settings, prompt="Use Claude Opus 5.5 to write a thank-you note to a client",
                                   eligible=allowed)).json()
        assert decision["status"] == "routed" and decision["candidates"][0]["model"] in allowed
        assert decision["request_unmet"]["reason"] == "not_allowed" and "Opus" in decision["request_unmet"]["asked"]
        uncleared = [model for model in allowed if not settings.google_data_eligible(settings.models[model])]
        if uncleared:
            name = settings.models[uncleared[0]].name
            google = route(api, body(settings, prompt=f"Use {name} to summarise my latest emails", eligible=allowed,
                                     data_origin="google"), key="6f889069-4a46-43ee-8c37-08c279254f8e").json()
            assert google["candidates"][0]["model"] != uncleared[0]
            assert google.get("request_unmet", {}).get("reason") == "google_data", (name, google.get("request_unmet"))


def test_non_durable_fallbacks_stay_on_one_processor(settings):
    decision = rank(settings.models, profile(settings), needs(task="writing", difficulty=2), POLICY, NOW, settings,
                    lambda model: model.enabled, durable=False)
    assert len({candidate["provider"] for candidate in decision["candidates"]}) == 1


def test_registry_profiles_are_never_marked_evaluated_without_an_evaluation():
    with pytest.raises(ValueError):
        profiles.validate("x/y", {"status": "evaluated", "levels": {"writing": 3}, "basis": {"evaluation": None}})
    with pytest.raises(ValueError):
        profiles.validate("x/y", {"status": "benchmark_prior", "levels": {"writing": 5}})


# Endpoint

def route(api, body, key=KEY, headers=AUTH):
    return api.post("/v1/route", headers={**headers, "Idempotency-Key": key}, json=body)


def body(settings, **changes):
    data = {"prompt": "Write a short thank-you note to a client", "eligible": eligible(settings), "profile_mode": "provisional",
            "budget_usd": "5"}
    data.update(changes)
    return data


def never(request):
    raise AssertionError(f"unexpected provider call to {request.url}")


def test_route_requires_auth_and_valid_input(settings):
    with client(settings, never) as api:
        assert api.post("/v1/route", json=body(settings)).status_code == 401
        assert route(api, body(settings), key="not-a-uuid").status_code == 400
        assert route(api, {**body(settings), "temperature": 1}).status_code == 400
        assert route(api, body(settings, prompt="")).status_code == 400
        assert route(api, body(settings, budget_usd="-1")).status_code == 400
        assert route(api, body(settings, eligible=["not a model"])).status_code == 400
        # A list or object where a name belongs is refused as invalid, never a 500.
        for shape in ({"attachments": [{"kind": "pdf"}]}, {"extracted": [["pdf"]]}, {"explicit": {"search": ["off"]}},
                      {"profile_mode": ["provisional"]}, {"language": ["en"]}):
            assert route(api, {**body(settings), **shape}).status_code == 400, shape
        assert api.get("/v1/contract", headers=AUTH).json()["auto_route"] is True


def test_provisional_profiles_can_be_disabled(settings):
    settings.auto_allow_provisional = False
    with client(settings, never) as api:
        response = route(api, body(settings))
        assert response.status_code == 403 and response.json()["error"]["type"] == "provisional_profiles_disabled"


def test_same_key_replays_the_same_decision_and_different_inputs_conflict(settings):
    with client(settings, never) as api:
        first = route(api, body(settings))
        assert first.status_code == 200, first.text
        again = route(api, body(settings))
        assert again.json()["decision_id"] == first.json()["decision_id"] and again.json()["replayed"]
        moved = route(api, body(settings, budget_usd="4.98"))
        assert moved.status_code == 200 and moved.json()["decision_id"] == first.json()["decision_id"]
        changed = route(api, body(settings, prompt="Something else entirely"))
        assert changed.status_code == 409 and changed.json()["error"]["type"] == "route_conflict"
        decision = first.json()
        assert decision["durable"] and decision["classifier"]["used"] == "cpu"
        assert "prompt" not in json.dumps(decision["requirements"])


@pytest.fixture
def escalate(monkeypatch):
    """Forces the CPU classifier to ask for help, so the LLM path runs."""
    original = CpuClassifier.decide

    def unsure(self, data, language):
        requirements, probabilities = original(self, data, language)
        requirements.escalation = ["task"]
        return requirements, probabilities
    monkeypatch.setattr(CpuClassifier, "decide", unsure)


def anthropic_labels(labels, stop="end_turn"):
    return {"content": [{"type": "text", "text": json.dumps(labels)}], "stop_reason": stop,
            "usage": {"input_tokens": 700, "output_tokens": 30}}


def test_llm_classifier_runs_only_on_allowed_processors(settings, escalate):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.host == "api.anthropic.com"
        sent = json.loads(request.content)
        assert sent["model"] == settings.models[HAIKU].native and sent["output_config"]["format"]["type"] == "json_schema"
        assert "<message>" in sent["messages"][0]["content"]
        return httpx.Response(200, json=anthropic_labels({"task": "coding", "difficulty": 3, "search": "none", "output": "text"}))

    with client(settings, handler) as api:
        decision = route(api, body(settings, classifier_processors=["anthropic", "openai"])).json()
        assert decision["classifier"]["used"] == "llm" and decision["classifier"]["model"] == HAIKU
        assert Decimal(decision["classifier"]["cost_usd"]) > 0
        assert decision["requirements"]["task"] == "coding" and decision["requirements"]["difficulty"] == 3
        assert len(calls) == 1
    with client(settings, never) as api:
        decision = route(api, body(settings, classifier_processors=[]), key="0f889069-4a46-43ee-8c37-08c279254f8e").json()
        assert decision["classifier"] == {**decision["classifier"], "used": "fallback", "fallback": "no_classifier"}
        assert decision["requirements"]["source"] == "cpu"


def test_openai_classifier_when_anthropic_is_not_allowed(settings, escalate):
    def handler(request):
        assert request.url.host == "api.openai.com"
        sent = json.loads(request.content)
        assert sent["text"]["format"]["strict"] is True and sent["store"] is False
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 700, "output_tokens": 30},
                                         "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(
                                             {"task": "research", "difficulty": 2, "search": "required", "output": "text"})}]}]})

    with client(settings, handler) as api:
        decision = route(api, body(settings, classifier_processors=["openai"])).json()
        assert decision["classifier"]["model"] == LUNA and decision["requirements"]["search"] == "required"


def test_classifier_failure_timeout_and_daily_cap_fall_back_safely(settings, escalate):
    def broken(request):
        raise httpx.ReadTimeout("slow", request=request)

    with client(settings, broken) as api:
        decision = route(api, body(settings, classifier_processors=["anthropic"])).json()
        assert decision["status"] == "routed" and decision["classifier"]["fallback"] == "classifier_failed"
        ledger = api.app.state.gateway.ledger
        assert ledger.routes[KEY]["cost"] == ledger.routes[KEY]["reserved"] > 0
    bad = lambda request: httpx.Response(200, json=anthropic_labels({"task": "nonsense"}))
    with client(settings, bad) as api:
        assert route(api, body(settings, classifier_processors=["anthropic"])).json()["classifier"]["used"] == "fallback"
    settings.auto_classifier_daily_usd = Decimal("0")
    with client(settings, never) as api:
        decision = route(api, body(settings, classifier_processors=["anthropic"])).json()
        assert decision["classifier"]["fallback"] == "daily_cap"


def test_rate_limit_blocks_paid_classification(settings, escalate):
    settings.auto_classifier_rpm = 0
    with client(settings, never) as api:
        assert route(api, body(settings, classifier_processors=["anthropic"])).json()["classifier"]["fallback"] == "rate"


def test_concurrent_instances_make_one_decision_and_one_llm_call(settings, escalate):
    calls = []

    async def slow(request):
        calls.append(request)
        await asyncio.sleep(0.3)
        return httpx.Response(200, json=anthropic_labels({"task": "writing", "difficulty": 2, "search": "none", "output": "text"}))

    async def scenario():
        ledger = MemoryLedger()
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
            routers = []
            for _ in range(2):
                gateway = SimpleNamespace(settings=settings, ledger=ledger, client=http, status=ProviderStatus(http, settings))
                routers.append(Router(gateway, lambda: NOW))
            data = body(settings, classifier_processors=["anthropic"])
            return await asyncio.gather(*(router.decide(KEY, dict(data)) for router in routers))

    first, second = asyncio.run(scenario())
    assert len(calls) == 1
    assert first["decision_id"] == second["decision_id"]


# Processor binding for fallbacks

def test_rebind_only_to_a_routed_candidate_before_admission():
    async def scenario():
        ledger = MemoryLedger()
        assert await ledger.select_processor(KEY, "openai") == "selected"
        assert await ledger.route_rebind(KEY, "anthropic") == "conflict"
        await ledger.route_begin(KEY, "print", 15)
        await ledger.route_finish(KEY, "print", {"candidates": [{"provider": "openai"}, {"provider": "anthropic"}]}, None)
        assert await ledger.route_rebind(KEY, "google") == "conflict"
        assert await ledger.route_rebind(KEY, "anthropic") == "selected"
        assert await ledger.select_processor(KEY, "anthropic") == "selected"
        request = SimpleNamespace(headers={"X-Resolty-Processor": "authorized"})
        await bind_processor(request, ledger, KEY, "openai")
        ledger.keys[KEY] = "admitted-request"
        ledger.records["admitted-request"] = {"provider": "openai", "state": "admitted"}
        assert await ledger.route_rebind(KEY, "anthropic") == "conflict"
        with pytest.raises(GatewayError) as failure:
            await bind_processor(request, ledger, KEY, "anthropic")
        assert failure.value.code == "processor_conflict"
        await ledger.seal("another")
        assert await ledger.route_rebind("another", "openai") == "sealed"
    asyncio.run(scenario())


# Phase 1.5 decision logic

def probabilities(task="writing", difficulty=None, search=None, output=None, error=0.0):
    return {"task": task if isinstance(task, dict) else {task: 1.0},
            "difficulty": difficulty or {1: 0.0, 2: 1.0, 3: 0.0, 4: 0.0},
            "search": search or {"none": 1.0, "optional": 0.0, "required": 0.0},
            "output": output or {"text": 1.0, "image": 0.0}, "error": error}


DATA = {"prompt": "Write a short note", "attachments": [], "history": {}}


def test_expected_loss_level_prefers_the_safe_side_when_unsure():
    certain = {1: 0.0, 2: 1.0, 3: 0.0, 4: 0.0}
    split = {1: 0.0, 2: 0.55, 3: 0.45, 4: 0.0}
    assert decision.expected_loss_level(certain, 3.0, 0.05) == 2
    assert decision.expected_loss_level(split, 3.0, 0.05) == 3
    rare_hard = {1: 0.9, 2: 0.0, 3: 0.1, 4: 0.0}
    assert decision.expected_loss_level(rare_hard, 1.0, 0.05) == 1
    assert decision.expected_loss_level(rare_hard, 20.0, 0.05) == 3


def test_conservative_fallback_has_its_own_search_threshold():
    limits = {**decision.DEFAULTS, "search_required": 0.5, "conservative_search": 0.3}
    p = probabilities(search={"none": 0.6, "optional": 0.05, "required": 0.35})
    found = decision.decide(p, DATA, "en", limits)
    assert found.search != "required"
    assert decision.conservative(found, p, limits).search == "required"
    assert decision.conservative(found, p, {**limits, "conservative_search": 0.4}).search != "required"


def test_likely_error_escalates_and_a_confident_request_does_not():
    limits = {**decision.DEFAULTS, "error": 0.5}
    assert decision.decide(probabilities(), DATA, "en", limits, 0.1).escalation == []
    assert "likely_error" in decision.decide(probabilities(), DATA, "en", limits, 0.8).escalation


def test_safe_merge_never_goes_below_the_cpu_level_or_drops_required_search():
    cpu = needs(difficulty=3, search="required")
    llm = needs(task="coding", difficulty=1, search="none")
    trusting = decision.merge_llm(cpu, llm, {**decision.DEFAULTS, "llm_merge": "llm"}, 3)
    assert (trusting.task, trusting.difficulty, trusting.search) == ("coding", 1, "none")
    safe = decision.merge_llm(cpu, llm, {**decision.DEFAULTS, "llm_merge": "safe"}, 3)
    assert (safe.task, safe.difficulty, safe.search) == ("coding", 3, "required")


def test_short_followups_lean_on_the_previous_turn():
    p = probabilities(task={"conversation": 0.6, "coding": 0.4}, difficulty={1: 0.7, 2: 0.0, 3: 0.3, 4: 0.0})
    data = {**DATA, "prompt": "and now in python?", "history": {"previous": {"task": "coding", "difficulty": 3}}}
    blended = decision.blend_followup(p, data, {**decision.DEFAULTS, "follow_alpha": 0.6})
    assert max(blended["task"], key=blended["task"].get) == "coding"
    assert blended["difficulty"][3] > p["difficulty"][3]
    assert decision.blend_followup(p, data, {**decision.DEFAULTS, "follow_alpha": 0.0}) == p


def test_profile_confidence_and_classifier_deadline_are_validated():
    levels = {task: 2 for task in profiles.TASKS}
    profiles.validate("x/ok", {"status": "benchmark_prior", "levels": levels, "confidence": {"coding": "low"},
                               "classifier": {"priority": 1, "timeout_ms": 1500}})
    with pytest.raises(ValueError):
        profiles.validate("x/bad", {"status": "benchmark_prior", "levels": levels, "confidence": {"coding": "sure"}})
    with pytest.raises(ValueError):
        profiles.validate("x/slow", {"classifier": {"priority": 1, "timeout_ms": 60000}})


# Phase 2 policy (auto-policy-3)

def test_acknowledgements_never_inherit_the_previous_turn():
    previous = {"task": "coding", "difficulty": 4, "search": "required", "output": "text"}
    for text in ("gràcies!! ara funciona", "ok perfect, thanks", "Vale, gracias", "merci!"):
        assert features.acknowledgement(text)
        found = decision.decide(probabilities(task="coding", difficulty={1: 0.0, 2: 0.0, 3: 0.2, 4: 0.8}),
                                {"prompt": text, "attachments": [], "history": {"previous": previous}}, "en", decision.DEFAULTS)
        assert (found.task, found.difficulty, found.search, found.escalation) == ("conversation", 1, "none", [])
    for text in ("thanks, but can you shorten it?", "thanks a lot for the report, now write the email"):
        assert not features.acknowledgement(text)


def test_implicit_file_requests_ask_for_a_file_but_questions_do_not():
    for text in ("Make a 10-slide PowerPoint pitch deck for a bakery", "Fes-me un Excel amb les vendes del trimestre",
                 "Prepara una presentación sobre IA para el comité", "Export it as a PDF."):
        assert features.file_request(text), text
        assert decision.decide(probabilities(), {**DATA, "prompt": text}, "en", decision.DEFAULTS).output == "file"
    for text in ("How do I make a pivot table in Excel?", "Summarize this PDF", "¿Cómo creo una tabla en Excel?",
                 "Write an email about the deck"):
        assert not features.file_request(text), text


def test_simple_text_requests_use_the_light_hold_floor(settings):
    from auto.cost import output_floor
    assert output_floor(needs(difficulty=1), POLICY) == output_floor(needs(difficulty=2), POLICY) == 1024
    assert output_floor(needs(difficulty=3), POLICY) == 4096
    assert output_floor(needs(difficulty=2, output="file"), POLICY) == 4096
    assert output_floor(needs(difficulty=2, search="required"), POLICY) == 4096
    light = ranked(settings, needs(difficulty=1), budget_usd=Decimal("0.02"))
    heavy = ranked(settings, needs(difficulty=3), budget_usd=Decimal("0.02"))
    assert light["candidates"][0]["minimum_output_tokens"] == 1024
    assert heavy["status"] != "routed" or heavy["candidates"][0]["minimum_output_tokens"] == 4096


def test_live_search_requests_need_research_evidence(settings):
    found = ranked(settings, needs(task="writing", difficulty=3, search="required"))
    for item in found["candidates"]:
        assert profiles.level(settings.models[item["model"]], "research", "en") >= 2


def test_every_routing_path_stays_inside_the_auto_candidate_pool(settings):
    """Candidates and alternatives never include an ineligible, excluded or excluded-creator model,
    whatever the status: routed, explicit request, continuity, no qualifying model, ceiling or budget."""
    import random
    rng = random.Random(3)
    everyone = eligible(settings)
    tasks = list(profiles.TASKS)
    for _ in range(300):
        allowed = rng.sample(everyone, rng.randint(1, len(everyone)))
        excluded = rng.sample(allowed, rng.randint(0, min(5, len(allowed))))
        creators = rng.sample(sorted({settings.models[m].model_creator for m in everyone}), rng.randint(0, 2))
        changes = dict(eligible=allowed, excluded_models=excluded, excluded_creators=creators,
                       budget_usd=Decimal(rng.choice(["0.001", "0.02", "0.5", "5"])),
                       cost_ceiling_usd=rng.choice([None, Decimal("0.001"), Decimal("0.05")]),
                       history={"previous_model": rng.choice(everyone)},
                       requested={"model": rng.choice(everyone)} if rng.random() < 0.3 else None)
        found = ranked(settings, needs(task=rng.choice(tasks), difficulty=rng.randint(1, 4),
                                       search=rng.choice(["none", "optional", "required"])), **changes)
        pool = {m for m in allowed if m not in excluded and settings.models[m].model_creator not in creators}
        listed = [item["model"] for item in found["candidates"] + found.get("alternatives", [])]
        assert set(listed) <= pool, (found["status"], listed)


def test_the_app_profile_shape_is_accepted(settings):
    """The exact fields the App's chat route sends (lib/ai/auto.ts + app/api/chat/route.ts)."""
    from auto.route import read_profile
    models = eligible(settings)[:4]
    profile = read_profile({
        "prompt": "Make a 10-slide PowerPoint for a bakery", "attachments": ["pdf", "image"],
        "explicit": {"image": False, "file": False, "search": "default"},
        "history": {"messages": 4, "tokens": 900, "previous_model": models[0], "idle_seconds": None,
                    "previous": {"task": "writing", "difficulty": 2, "search": "none", "output": "text"}, "previous_user": None},
        "eligible": models, "excluded_models": [], "excluded_creators": ["deepseek"], "budget_usd": "1.25",
        "cost_ceiling_usd": None, "classifier_processors": ["anthropic", "openai"], "profile_mode": "evaluated",
    }, settings)
    assert profile["eligible"] and profile["history"]["previous"]["task"] == "writing"


def test_a_provider_turned_off_for_auto_never_classifies_the_message(settings, escalate):
    """Excluding Anthropic (maker or the Haiku model) moves classification to OpenAI; excluding both keeps it on CPU."""
    def openai_only(request):
        assert request.url.host == "api.openai.com", "Anthropic must not receive the message"
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 700, "output_tokens": 30},
                                         "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(
                                             {"task": "coding", "difficulty": 3, "search": "none", "output": "text"})}]}]})
    keys = iter(["1f889069-4a46-43ee-8c37-08c279254f8e", "2f889069-4a46-43ee-8c37-08c279254f8e",
                 "3f889069-4a46-43ee-8c37-08c279254f8e", "4f889069-4a46-43ee-8c37-08c279254f8e"])
    processors = ["anthropic", "openai"]
    with client(settings, openai_only) as api:
        for changes in ({"excluded_creators": ["anthropic"]}, {"excluded_models": [HAIKU]}):
            decision = route(api, body(settings, classifier_processors=processors, **changes), key=next(keys)).json()
            assert decision["classifier"]["model"] == LUNA
            assert all(item["model"].split("/")[0] != "anthropic" for item in decision["candidates"]) or "excluded_models" in changes
    with client(settings, never) as api:
        decision = route(api, body(settings, classifier_processors=processors, excluded_creators=["anthropic", "openai"]), key=next(keys)).json()
        assert decision["classifier"]["used"] == "fallback" and decision["classifier"]["fallback"] == "no_classifier"
        # A workspace that doesn't permit the classifier model (it isn't eligible) keeps classification on CPU too.
        pool = [model for model in body(settings)["eligible"] if model not in (HAIKU, LUNA)]
        decision = route(api, body(settings, classifier_processors=processors, eligible=pool), key=next(keys)).json()
        assert decision["classifier"]["fallback"] == "no_classifier"


def test_route_reports_its_own_timing_breakdown(settings):
    with client(settings, never) as api:
        decision = route(api, body(settings)).json()
    timings = decision["timings"]
    assert set(timings) == {"ledger_ms", "cpu_ms", "llm_ms", "total_ms"}
    assert timings["llm_ms"] is None and 0 <= timings["cpu_ms"] <= timings["total_ms"]


class JsonLedger(MemoryLedger):
    """Returns stored decisions the way the Supabase ledger does: through JSON, numbers parsed as Decimal."""
    async def route_begin(self, key, fingerprint, stale_seconds):
        return roundtrip(await super().route_begin(key, fingerprint, stale_seconds))

    async def route_finish(self, key, fingerprint, decision, cost):
        return roundtrip(await super().route_finish(key, fingerprint, json.loads(json.dumps(decision)), cost))

    async def route_get(self, key):
        return roundtrip(await super().route_get(key))


def roundtrip(value):
    return read_json(json.dumps(value, default=str))


def test_decisions_read_back_from_the_supabase_ledger_serialize_fresh_and_replayed(settings):
    """Production regression: a stored decision came back with Decimal numbers and /v1/route returned 500."""
    follow_up = {"messages": 4, "tokens": 6000, "previous_model": HAIKU, "idle_seconds": 30,
                 "previous": {"task": "conversation", "difficulty": 1, "search": "none", "output": "text"}, "previous_user": "hola"}
    with client(settings, never, ledger=JsonLedger()) as api:
        first = route(api, body(settings, history=follow_up))
        again = route(api, body(settings, history=follow_up))
    assert first.status_code == 200 and again.status_code == 200
    assert again.json()["replayed"] is True
    assert again.json()["candidates"] == first.json()["candidates"]
    assert isinstance(first.json()["candidates"][0]["cache_hit"], float)


@pytest.mark.parametrize("prompt", ["Use google to search about what's resolty.com",
                                    "Use a gemini model to research internet and tell me what's resolty.com"])
def test_asking_for_a_maker_and_a_search_routes_to_that_makers_searching_models(settings, prompt):
    with client(settings, never) as api:
        decision = route(api, body(settings, prompt=prompt)).json()
    assert decision["status"] == "routed" and decision["requirements"]["search"] == "required", decision
    assert decision["candidates"] and all(candidate["model"].startswith("google/") and "search" in settings.models[candidate["model"]].capabilities
                                          for candidate in decision["candidates"]), decision["candidates"]


def test_every_model_passed_over_is_listed_with_its_reason(settings):
    found = ranked(settings, needs(task="research", difficulty=2, search="required"))
    listed = {item["model"] for item in found["candidates"]}
    left = {item["model"]: item["reason"] for item in found["left_out"]}
    assert set(left) | listed == set(eligible(settings)) and not set(left) & listed
    for model, reason in left.items():
        if not rank_module.can_search(settings.models[model]):
            assert reason in {"lacks:searches", "not_in_auto_pool", "context"}, (model, reason)
    asked = ranked(settings, needs(), requested={"model": SONNET})
    assert asked["candidates"][0]["model"] == SONNET
    assert {item["reason"] for item in asked["left_out"]} <= {"not_requested", "not_in_auto_pool", "context"}
    # A request that can't be met is dropped, and the other models are weighed on their merits again.
    gone = ranked(settings, needs(), requested={"model": SONNET}, excluded_models=[SONNET])
    reasons = {item["model"]: item["reason"] for item in gone["left_out"]}
    assert reasons[SONNET] == "user_excluded" and "not_requested" not in reasons.values()


def test_the_llm_classifier_settles_a_model_name_the_rules_cannot_read(settings):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=anthropic_labels({"task": "conversation", "difficulty": 1, "search": "none",
                                                           "output": "text", "model_request": "Gemini"}))

    with client(settings, handler) as api:
        decision = route(api, body(settings, prompt="Gemini is good at jokes, tell me one",
                                   classifier_processors=["anthropic"])).json()
    assert calls and "model_request" in decision["requirements"]["escalation"]
    assert decision["request"] == {"source": "classifier", "asked": "Gemini", "mentions": [{"name": "Gemini", "reading": "unclear"}]}
    assert decision["candidates"][0]["model"].startswith("google/")
    assert decision["left_out"] and all(item["reason"] for item in decision["left_out"])


def test_a_clear_request_needs_no_classifier_and_is_recorded(settings):
    with client(settings, never) as api:
        decision = route(api, body(settings, prompt="Use Claude Sonnet 5.5 to write a thank-you note")).json()
    assert decision["candidates"][0]["model"] == SONNET
    assert decision["request"]["source"] == "message" and decision["request"]["asked"] == "Claude Sonnet 5.5"


def test_extracted_documents_open_text_models_unless_the_request_is_about_how_they_look(settings):
    """A short document whose whole text Resolty extracted needn't escalate to a model that reads the original."""
    office = needs(task="document_analysis")
    native = ranked(settings, office, prompt="Summarize this report", attachments=["office"])
    assert all("office" in settings.models[c["model"]].capabilities for c in native["candidates"])
    text = ranked(settings, office, prompt="Summarize this report", attachments=["office"], extracted=["office"])
    readers = {c["model"] for c in text["candidates"]}
    assert any("office" not in settings.models[model].capabilities for model in readers)
    # The cheapest choice can only get cheaper when more models qualify.
    assert Decimal(text["candidates"][0]["expected_cost_usd"]) <= Decimal(native["candidates"][0]["expected_cost_usd"])
    for prompt in ("What does the chart on page 3 show?", "¿Qué dice la tabla del anexo?", "Revisa el disseny de les diapositives",
                   "Is the contract signed?"):
        visual = ranked(settings, office, prompt=prompt, attachments=["office"], extracted=["office"])
        assert all("office" in settings.models[c["model"]].capabilities for c in visual["candidates"]), prompt
    # An image is never read from text.
    image = ranked(settings, office, prompt="Summarize", attachments=["image", "pdf"], extracted=["pdf"])
    assert all("image" in settings.models[c["model"]].capabilities for c in image["candidates"])


def test_route_requests_may_only_mark_attached_documents_as_extracted(settings):
    from auto.route import read_profile
    base = {"prompt": "Summarize", "attachments": ["pdf"], "eligible": eligible(settings)}
    assert read_profile({**base, "extracted": ["pdf"]}, settings)["extracted"] == ["pdf"]
    for wrong in (["office"], ["image"], "pdf"):
        with pytest.raises(Exception):
            read_profile({**base, "extracted": wrong}, settings)


def test_a_family_request_never_picks_a_preview_but_an_exact_request_may(settings):
    gemini = [model.id for model in settings.models.values() if model.id.startswith("google/") and model.enabled]
    previews = {model.id for model in settings.models.values() if model.preview}
    family = ranked(settings, needs(), requested={"family": "gemini", "models": gemini})
    if family["status"] == "routed":
        assert family["candidates"][0]["model"] not in previews, family["candidates"][0]["model"]
    named = [model for model in gemini if model in previews]
    if named:
        exact = ranked(settings, needs(), requested={"model": named[0]})
        assert exact["candidates"][0]["model"] == named[0]


@pytest.mark.parametrize("prompt", ["Hi! What can you do today?", "Good morning! How are you today?", "Hola, ¿qué tal hoy?",
                                    "Bon dia! Com estàs avui?"])
def test_greetings_never_require_or_escalate_for_web_search(prompt):
    data = {"prompt": prompt, "attachments": [], "history": {}}
    requirements, _ = CpuClassifier().decide(data, features.language(prompt))
    assert requirements.search != "required", prompt
    assert "search" not in requirements.escalation, prompt


@pytest.mark.parametrize("prompt", ["Yo quiero saber las últimas noticias sobre OpenAI",
                                    "Hola, ¿me puedes decir quién ganó el partido del Barça ayer?",
                                    "Hi, what is the latest iPhone model?", "Hey, any news about the EU AI Act this week?"])
def test_a_greeting_that_opens_a_real_question_keeps_its_search(prompt):
    # Search is only dropped for small talk; a question after "Hi," still gets the CPU's search decision.
    data = {"prompt": prompt, "attachments": [], "history": {}}
    requirements, _ = CpuClassifier().decide(data, features.language(prompt))
    assert requirements.search == "required" or "search" in requirements.escalation, prompt


def test_the_llm_classifier_settles_whether_a_file_request_wants_a_file(settings, escalate):
    # The CPU reads "Create a summary of the PDF" as a document request; when it escalates, the LLM's "text" stands.
    def handler(request):
        return httpx.Response(200, json=anthropic_labels({"task": "writing", "difficulty": 2, "search": "none", "output": "text"}))

    with client(settings, handler) as api:
        decision = route(api, body(settings, prompt="Create a summary of the PDF", classifier_processors=["anthropic"])).json()
        assert decision["classifier"]["used"] == "llm"
        assert decision["requirements"]["output"] == "text"
