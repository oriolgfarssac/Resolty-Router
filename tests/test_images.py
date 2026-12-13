"""Images created with OpenAI's image generation tool, with recorded (mocked) provider responses.

The response shape and `tool_usage.image_gen` fields match a real gpt-5.4-mini + gpt-image-2 response
recorded on 2026-12-13 (one low-quality 1024x1024 image: 24 text input and 196 image output tokens).
"""

import base64
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx

import generated_images
from config import PRICE_FIELDS
from protocol import frame
from test_gateway import AUTH, PAID, client, events, get_quote, quote_headers, settings  # noqa: F401

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
MODEL = "openai/gpt-6.2-sol"
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 40
IMAGE_USAGE = {"input_tokens": 24, "input_tokens_details": {"image_tokens": 0, "text_tokens": 24},
               "output_tokens": 1056, "output_tokens_details": {"image_tokens": 1056, "text_tokens": 0}, "total_tokens": 1080}


def image_call(call_id="ig_1", data=WEBP, output_format="webp", status="completed"):
    return {"id": call_id, "type": "image_generation_call", "status": status, "action": "generate",
            "background": "opaque", "output_format": output_format, "quality": "medium", "size": "1024x1024",
            "revised_prompt": "A red circle on white.", "result": base64.b64encode(data).decode() if data else None}


def openai_images(calls, tool_usage=IMAGE_USAGE, text="Here is your image."):
    output = [*calls, {"type": "message", "content": [{"type": "output_text", "text": text, "annotations": []}]}]
    frames = [{"type": "response.created", "response": {"id": "resp", "model": "gpt-6.2-sol"}}]
    for index, call in enumerate(calls):
        frames += [{"type": "response.output_item.added", "output_index": index,
                    "item": {"id": call["id"], "type": "image_generation_call", "status": "in_progress"}},
                   {"type": "response.image_generation_call.generating", "item_id": call["id"], "output_index": index},
                   {"type": "response.output_item.done", "output_index": index, "item": call}]
    response = {"id": "resp", "model": "gpt-6.2-sol", "status": "completed", "output": output,
                "usage": {"input_tokens": 1600, "output_tokens": 40,
                          "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}}
    if tool_usage is not None:
        response["tool_usage"] = {"image_gen": tool_usage, "web_search": {"num_requests": 0}}
    return frames + [{"type": "response.output_text.delta", "delta": text},
                     {"type": "response.completed", "response": response}]


def run(settings, monkeypatch, provider_frames, budget="20", body=None, quote_body=None, model=MODEL):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    sent = []

    def endpoint(request):
        wire = json.loads(request.content)
        if request.url.path.endswith(("/input_tokens", "/count_tokens")):
            assert "tools" not in wire
            return httpx.Response(200, json={"input_tokens": 25})
        sent.append(wire)
        return httpx.Response(200, text="".join(map(frame, provider_frames)))

    headers = {**PAID, "X-Resolty-Budget-USD": budget}
    body = body or {"model": model, "messages": [{"role": "user", "content": "Draw a red circle."}],
                    "stream": True, "max_tokens": 256, "image_generation": True}
    with client(settings, endpoint) as api:
        quote = get_quote(api, quote_body or body, headers)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=body)
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": "one"}).json().get("data")
    return quote, sent, response, receipt


def test_image_mode_sends_only_the_image_tool_and_bills_the_reported_image_tokens(settings, monkeypatch):
    quote, sent, response, receipt = run(settings, monkeypatch, openai_images([image_call()]))
    assert response.status_code == 200, response.text
    assert quote["image_generation"] == {"max_images": 3}
    assert quote["file_creation"] is False and quote["web_search"] is None
    payload = sent[0]
    assert payload["tools"] == [{"type": "image_generation", "model": "gpt-image-2", "quality": "medium", "size": "auto",
                                 "output_format": "webp", "output_compression": 90, "partial_images": 0}]
    assert payload["tool_choice"] == {"type": "image_generation"} and payload["max_tool_calls"] == 3
    assert payload["instructions"] == generated_images.INSTRUCTIONS

    frames = events(response)
    assert {"state": "creating_image"} in [part.get("activity") for part in frames]
    artifacts = [part["artifact"] for part in frames if "artifact" in part]
    assert artifacts == [{"name": "generated-image.webp", "mime": "image/webp", "size": len(WEBP),
                          "base64": base64.b64encode(WEBP).decode()}]

    rates = settings.models[MODEL].pricing["base"]
    model_cost = (1600 * rates["input"] + 40 * rates["output"]) / 1_000_000
    image_cost = (24 * Decimal("5.00") + 1056 * Decimal("30.00")) / 1_000_000
    assert image_cost == Decimal("0.0318")
    assert receipt["billing_status"] == "actual" and receipt["artifact_count"] == 1
    assert Decimal(receipt["total_cost"]) == model_cost + image_cost
    assert receipt["images"] == 1 and Decimal(receipt["image_cost_usd"]) == image_cost
    assert Decimal(receipt["model_cost_usd"]) == model_cost
    assert Decimal(receipt["total_cost"]) <= Decimal(quote["max_cost_usd"])


def test_an_image_without_reported_image_usage_is_never_priced_by_guess(settings, monkeypatch):
    _, _, response, receipt = run(settings, monkeypatch, openai_images([image_call()], tool_usage=None))
    assert response.status_code == 200
    assert receipt["billing_status"] != "actual" and receipt["total_cost"] is None
    # The image is still delivered: it exists and the reply settles through reconciliation.
    assert [part["artifact"]["name"] for part in events(response) if "artifact" in part] == ["generated-image.webp"]


def test_inconsistent_image_usage_is_treated_as_missing(settings, monkeypatch):
    usage = {**IMAGE_USAGE, "input_tokens": 999}
    _, _, _, receipt = run(settings, monkeypatch, openai_images([image_call()], tool_usage=usage))
    assert receipt["billing_status"] != "actual" and receipt["total_cost"] is None


def test_the_budget_decides_how_many_images_a_reply_may_create(settings, monkeypatch):
    one = generated_images.cost_bound({"image_text_input": Decimal(5), "image_input": Decimal(8),
                                       "image_output": Decimal(30)}, 1, 0) / 1_000_000
    # Enough for about one and a half images: only one is allowed.
    quote, sent, _, _ = run(settings, monkeypatch, openai_images([image_call()]), budget=str(one * Decimal("1.5")))
    assert quote["image_generation"] == {"max_images": 1} and sent[0]["max_tool_calls"] == 1


def test_several_images_are_numbered_and_invalid_or_extra_ones_are_skipped(settings, monkeypatch):
    calls = [image_call("ig_1"), image_call("ig_2", data=b"<html>not an image"), image_call("ig_3"),
             image_call("ig_4", output_format="png"), image_call("ig_5"), image_call("ig_6"),
             image_call("ig_7", status="failed", data=None)]
    usage = {**IMAGE_USAGE, "output_tokens": 5280, "output_tokens_details": {"image_tokens": 5280, "text_tokens": 0}}
    _, _, response, receipt = run(settings, monkeypatch, openai_images(calls, tool_usage=usage))
    frames = events(response)
    assert [part["artifact"]["name"] for part in frames if "artifact" in part] == [
        "generated-image.webp", "generated-image-2.webp", "generated-image-3.webp"]
    # The forged image, the PNG and the image past the three-file limit are reported; the failed call made nothing.
    assert frames[-1]["files_skipped"] == 3
    assert receipt["artifact_count"] == 3 and receipt["files_skipped"] == 3


def test_models_without_image_generation_refuse_image_mode(settings, monkeypatch):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    body = {"model": "anthropic/claude-sonnet-5.5", "messages": [{"role": "user", "content": "Draw a cat."}],
            "stream": True, "max_tokens": 256, "image_generation": True}
    with client(settings, lambda request: httpx.Response(200, json={"input_tokens": 25})) as api:
        response = api.post("/v1/chat/quote", headers={**PAID, "X-Resolty-Budget-USD": "20"}, json=body)
    assert response.status_code == 400 and "cannot create images" in response.json()["error"]["message"]


def test_image_mode_must_match_the_quote(settings, monkeypatch):
    plain = {"model": MODEL, "messages": [{"role": "user", "content": "Draw a red circle."}], "stream": True, "max_tokens": 256}
    # A quote made without image mode cannot dispatch an image request, and the flag must be true.
    _, sent, response, _ = run(settings, monkeypatch, openai_images([image_call()]),
                               body={**plain, "image_generation": True}, quote_body=plain)
    assert response.status_code == 409 and not sent
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    with client(settings, lambda request: httpx.Response(200, json={"input_tokens": 25})) as api:
        response = api.post("/v1/chat/quote", headers={**PAID, "X-Resolty-Budget-USD": "20"},
                            json={**plain, "image_generation": False})
    assert response.status_code == 400


def test_editing_an_attached_image_reserves_its_input_tokens(settings, monkeypatch):
    png = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).decode()
    edit = {"model": MODEL, "stream": True, "max_tokens": 256, "image_generation": True, "messages": [
        {"role": "user", "content": [{"type": "text", "text": "Make the sky purple."},
                                     {"type": "image_url", "image_url": {"url": png}}]}]}
    plain = {**edit, "messages": [{"role": "user", "content": "Make the sky purple."}]}
    with_image, _, _, _ = run(settings, monkeypatch, openai_images([image_call()]), body=edit)
    without, _, _, _ = run(settings, monkeypatch, openai_images([image_call()]), body=plain)
    extra = Decimal(with_image["max_cost_usd"]) - Decimal(without["max_cost_usd"])
    # Three possible image calls, each reading the attached image at the image input bound and $8 per million.
    assert extra >= 3 * generated_images.IMAGE_INPUT_BOUND * Decimal(8) / 1_000_000


def test_catalog_lists_image_generation_only_for_models_with_verified_image_pricing(settings):
    full = lambda model: {key: model.pricing.get("base", {}).get(key, Decimal(0)) for key in PRICE_FIELDS}
    entries = {model.id: model.catalog_entry(full(model)) for model in settings.models.values()}
    creators = {model_id for model_id, entry in entries.items() if entry["capabilities"]["image_generation"]}
    assert creators and all(model_id.startswith("openai/") for model_id in creators)
    assert len(creators) == sum(1 for model_id in entries if model_id.startswith("openai/"))
    assert entries[MODEL]["pricing"]["image_output"] == str(Decimal("30.00") / 1_000_000)
    assert not entries["anthropic/claude-sonnet-5.5"]["capabilities"]["image_generation"]
