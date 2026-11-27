from pricing import Usage, count
from protocol import read_json, sse_data
from providers.base import Event, choice, mapping

SOL_MODEL = "openai/gpt-6.2-sol"
URL = "https://api.openai.com/v1/responses"


def input_payload(model, body):
    return {"model": model.native, "input": body["messages"], "truncation": "disabled"}


def request_for(model, body, output, settings):
    headers = {"Authorization": f"Bearer {settings.keys[model.provider]}"}
    payload = {
        **input_payload(model, body),
        "max_output_tokens": output,
        "stream": body["stream"],
        "store": False,
        "service_tier": "default",
        "prompt_cache_options": {"mode": "explicit", "ttl": "30m"},
    }
    return URL, headers, payload


def usage_from(response):
    raw = mapping(response.get("usage"))
    prompt = mapping(raw.get("input_tokens_details"))
    output = mapping(raw.get("output_tokens_details"))
    write = count(prompt.get("cache_write_tokens"))
    details = mapping(prompt.get("cache_write_tokens_details"))
    writes = {key: quantity for key, field in (
        ("cache_write_30m", "ttl_30m_tokens"), ("cache_write_12h", "ttl_12h_tokens"),
    ) if (quantity := count(details.get(field)))}
    # A total without a lifetime breakdown is 30m for our explicit request.
    if write and not details:
        writes["cache_write_30m"] = write
    return Usage(
        input=count(raw.get("input_tokens")), output=count(raw.get("output_tokens")),
        cached=count(prompt.get("cached_tokens")), reasoning=count(output.get("reasoning_tokens")),
        total=count(raw.get("total_tokens")), writes=writes,
        missing_dimensions=(write is not None and write != sum(writes.values()))
        or response.get("service_tier") not in (None, "default"),
    )


def finish_reason(response):
    if response.get("status") == "completed":
        return "stop"
    if response.get("status") == "incomplete":
        reason = mapping(response.get("incomplete_details")).get("reason")
        if reason == "max_output_tokens":
            return "length"
        if reason == "content_filter":
            return "content_filter"
    raise ValueError("OpenAI response did not complete")


def identity(response):
    return {"id": response.get("id"), "model": response.get("model")}


def complete(response, _):
    message = {"role": "assistant", "content": ""}
    for item in response.get("output", []):
        if item.get("type") != "message":
            continue
        for part in item.get("content", []):
            if part.get("type") == "output_text":
                message["content"] += part["text"]
            elif part.get("type") == "refusal":
                message["refusal"] = message.get("refusal", "") + part["refusal"]
    return Event({**identity(response), "choices": [choice("message", message, finish_reason(response))]},
                 usage_from(response), True)


async def stream(response, _):
    async for raw in sse_data(response):
        if raw == "[DONE]":
            return
        data = read_json(raw)
        kind = data.get("type")
        if kind == "response.created":
            yield Event({**identity(data["response"]), "choices": [choice("delta", {"role": "assistant"})]})
        elif kind in {"response.output_text.delta", "response.refusal.delta"}:
            field = "content" if kind == "response.output_text.delta" else "refusal"
            yield Event({"choices": [choice("delta", {field: data["delta"]})]})
        elif kind in {"response.completed", "response.incomplete"}:
            result = data["response"]
            yield Event({**identity(result), "choices": [choice("delta", {}, finish_reason(result))]},
                        usage_from(result))
            yield Event(terminal=True)
            return
        elif kind in {"error", "response.failed"}:
            raise ValueError("OpenAI response failed")
