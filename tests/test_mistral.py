"""Mistral La Plateforme: the request each model gets, thinking chunks in the stream, and exact settlement."""

import base64
from decimal import Decimal

from providers import openai_compatible

from test_gateway import settings  # noqa: F401
from test_search import ANSWER, run

LARGE, SMALL, MINISTRAL = "mistralai/mistral-large-4-0", "mistralai/mistral-small-2603", "mistralai/ministral-14b-2512"


def reply(native, usage, thinking=True):
    """Mistral's stream: thinking as a list of chunks, then the answer as plain strings; usage in the final chunk."""
    frames = []
    if thinking:
        frames.append({"id": "m", "model": native, "choices": [{"index": 0, "delta": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": [{"type": "text", "text": "The user asks about rain."}]}]}}]})
    frames.append({"id": "m", "model": native, "choices": [{"index": 0, "delta": {"content": ANSWER}}]})
    frames.append({"id": "m", "model": native, "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "stop"}],
                   "usage": usage})
    return frames


def sent(settings, model_id, output=100, messages=None):
    body = {"messages": messages or [{"role": "user", "content": "Hi"}], "stream": True}
    return openai_compatible.request_for(settings.models[model_id], body, output, settings)


def test_each_model_gets_standard_capacity_and_its_own_thinking_depth(settings):
    url, headers, large = sent(settings, LARGE)
    assert url == "https://api.mistral.ai/v1/chat/completions" and headers["Authorization"] == "Bearer mistral-server-key"
    assert large["model"] == "mistral-large-4-0" and large["service_tier"] == "standard_only"
    # Large 4 always reasons; low is its shortest documented depth. Small 4 switches it off; Ministral has none.
    assert large["reasoning_effort"] == "low"
    assert sent(settings, SMALL)[2]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in sent(settings, MINISTRAL)[2]
    for model_id in (LARGE, SMALL, MINISTRAL):
        payload = sent(settings, model_id)[2]
        assert payload["max_tokens"] == 100 and "max_completion_tokens" not in payload and "stream_options" not in payload


def test_replies_are_not_capped_below_the_context_but_always_fit_beside_the_prompt(settings):
    for model_id in (LARGE, SMALL, MINISTRAL):
        model = settings.models[model_id]
        assert model.max_output == model.context
        payload = sent(settings, model_id, output=model.max_output)[2]
        prompt = openai_compatible.bound_input(model, payload)
        assert prompt is not None and payload["max_tokens"] == model.context - prompt
    # An image has no byte bound: the reply keeps at most half the window.
    image = [{"role": "user", "content": [{"type": "text", "text": "What is this?"},
                                          {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]
    model = settings.models[SMALL]
    assert sent(settings, SMALL, output=model.max_output, messages=image)[2]["max_tokens"] == model.context // 2
    assert sent(settings, SMALL, output=500, messages=image)[2]["max_tokens"] == 500


def test_text_files_reach_mistral_as_their_full_text(settings):
    data = "data:text/csv;base64," + base64.b64encode(b"a,b\n1,2\n3,4").decode()
    message = {"role": "user", "content": [{"type": "text", "text": "Sum column b."},
                                           {"type": "file", "file": {"filename": "data.csv", "file_data": data}}]}
    text = sent(settings, SMALL, messages=[message])[2]["messages"][0]["content"][1]["text"]
    assert text.startswith("Attached file data.csv:") and text.endswith("3,4")


def test_large_streams_its_thinking_apart_and_settles_cached_tokens_exactly(settings, monkeypatch):
    usage = {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300, "prompt_tokens_details": {"cached_tokens": 64}}
    quote, wire, frames, receipt = run(settings, monkeypatch, LARGE, reply("mistral-large-4-0", usage), count=0, sse_done=True)
    assert quote["input_token_basis"] == "byte_bound"
    assert wire[0]["model"] == "mistral-large-4-0" and wire[0]["reasoning_effort"] == "low"
    text = "".join(choice["delta"].get("content") or "" for part in frames for choice in part.get("choices", []))
    assert text == ANSWER, "the thinking trace never reaches the reply text"
    # 36 uncached at $0.70, 64 cached at $0.07 and 200 output (thinking included) at $2.10 per 1M.
    assert receipt["billing_status"] == "actual", receipt
    assert Decimal(receipt["total_cost"]) == (36 * Decimal("0.70") + 64 * Decimal("0.07") + 200 * Decimal("2.10")) / 1_000_000
    assert Decimal(receipt["total_cost"]) <= Decimal(quote["max_cost_usd"])


def test_small_and_ministral_settle_without_thinking(settings, monkeypatch):
    for model_id, native, rates in ((SMALL, "mistral-small-2603", ("0.15", "0.60")), (MINISTRAL, "ministral-14b-2512", ("0.20", "0.20"))):
        usage = {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}
        _, _, frames, receipt = run(settings, monkeypatch, model_id, reply(native, usage, thinking=False), count=0, sse_done=True)
        assert receipt["billing_status"] == "actual", receipt
        assert Decimal(receipt["total_cost"]) == (50 * Decimal(rates[0]) + 20 * Decimal(rates[1])) / 1_000_000


def test_mistral_models_have_auto_ratings_and_are_chosen_when_they_are_the_best_offer(settings):
    """Large 4 is rated from Epoch AI and LMArena like every other model; Small 4 and Ministral 14B, which neither
    source lists yet, carry cautious founder ratings. A member whose Auto excludes the cheaper makers gets Mistral."""
    from auto import profiles
    from test_auto import NOW, POLICY, needs, profile
    from auto.rank import rank
    large, small, ministral = (settings.models[model] for model in
                               ("mistralai/mistral-large-4-0", "mistralai/mistral-small-2603", "mistralai/ministral-14b-2512"))
    assert large.auto["status"] == "benchmark_prior" and profiles.level(large, "writing", "en") == 2
    assert {small.auto["status"], ministral.auto["status"]} == {"founder_provisional"}
    assert all(profiles.in_pool(model, "provisional") and not profiles.in_pool(model, "evaluated") for model in (large, small, ministral))
    others = sorted({model.model_creator for model in settings.models.values()} - {"mistralai"})
    # The smaller Ministral 3 models are cheaper, so they win where their levels qualify. The Mistral 5 previews
    # never do: previews are for manual selection only.
    cheap = {"mistralai/ministral-3b-2512", "mistralai/ministral-8b-2512"}
    for level, expected in ((1, {small.id, ministral.id, large.id} | cheap), (2, {large.id})):
        found = rank(settings.models, profile(settings, excluded_creators=others), needs(task="writing", difficulty=level),
                     POLICY, NOW, settings, lambda model: model.enabled)
        assert found["status"] == "routed" and found["candidates"][0]["model"] in expected, found


def test_preview_models_stay_out_of_auto_but_remain_selectable(settings):
    """Provider previews can change or be withdrawn at short notice, so Auto never picks one, even where a preview
    is the cheapest model that meets the level. They keep their profiles and stay in the catalog for manual use."""
    from auto import profiles
    from test_auto import NOW, POLICY, needs, profile
    from auto.rank import rank
    previews = [model for model in settings.models.values() if model.preview]
    assert {model.id for model in previews} >= {"google/gemini-3.1-pro-preview", "google/gemini-3-flash-preview",
                                                "mistralai/mistral-5-flash", "mistralai/mistral-5-nano"}
    for model in previews:
        assert model.enabled and model.auto and "levels" in model.auto
        assert not profiles.in_pool(model, "provisional") and not profiles.in_pool(model, "evaluated")
    preview_ids = {model.id for model in previews}
    for task in ("conversation", "writing", "coding", "math_reasoning", "research", "data_analysis"):
        for difficulty in (1, 2, 3, 4):
            found = rank(settings.models, profile(settings), needs(task=task, difficulty=difficulty),
                         POLICY, NOW, settings, lambda model: model.enabled)
            chosen = {candidate["model"] for candidate in found["candidates"]}
            assert not chosen & preview_ids, (task, difficulty, found["candidates"])
    # Only Mistral allowed: the previews are still excluded rather than chosen as the cheapest Mistral option.
    others = sorted({model.model_creator for model in settings.models.values()} - {"mistralai"})
    found = rank(settings.models, profile(settings, excluded_creators=others), needs(task="coding", difficulty=3),
                 POLICY, NOW, settings, lambda model: model.enabled)
    assert not {candidate["model"] for candidate in found["candidates"]} & preview_ids
