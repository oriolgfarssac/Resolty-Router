from decimal import Decimal

from artifact_tools import MAX_ARGUMENTS, tool_schema
from config import PROVIDERS
from pricing import Usage, bound_rates, count, reported_money
from protocol import read_json, sse_data
from providers.base import Event, mapping

ERROR_FINISH = {"error", "insufficient_system_resource", "aborted"}


def request_for(model, body, output, settings):
    spec = PROVIDERS[model.provider]
    headers = {"Authorization": f"Bearer {settings.keys[model.provider]}"}
    url = spec.url
    if model.provider == "cloudflare":
        url = url.format(account=settings.cloudflare_account)
    if model.provider == "alibaba":
        url = url.format(workspace=settings.dashscope_workspace)
    payload = {key: value for key, value in body.items() if key != "artifact_tool"}
    payload.update({"model": model.native, spec.cap_field: output})
    if body["stream"] and spec.stream_usage:
        payload["stream_options"] = {"include_usage": True}
    if model.provider == "openai":
        payload.update(store=False, service_tier="default")
        if not model.native.startswith("gpt-4o"):
            payload["prompt_cache_options"] = {"ttl": "30m", "mode": "explicit"}
    if model.provider == "mistral":
        payload["service_tier"] = "standard_only"
    if name := body.get("artifact_tool"):
        payload.update(tools=[{"type": "function", "function": tool_schema(name)}],
                       tool_choice={"type": "function", "function": {"name": name}})
        if model.provider == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["parallel_tool_calls"] = False
    if model.provider == "xai":
        payload["service_tier"] = "default"
    if model.provider == "alibaba":
        payload["enable_thinking"] = False
    if model.provider == "openrouter":
        rates = bound_rates(model)
        payload.update(
            usage={"include": True},
            provider={
                "allow_fallbacks": False,
                "require_parameters": True,
                "data_collection": "deny",
                "zdr": True,
                "max_price": {
                    "prompt": wire_price(rates["input"]),
                    "completion": wire_price(rates["output"]),
                    "request": wire_price(rates["request"]),
                },
            },
            transforms=[],
            plugins=[{"id": "web", "enabled": False}, {"id": "context-compression", "enabled": False}],
        )
        if model.endpoint:
            payload["provider"]["only"] = [model.endpoint]
    return url, headers, payload


def wire_price(rate):
    # OpenRouter's max_price uses numeric USD per million tokens on the wire.
    value = float(rate)
    if Decimal(str(value)) != rate:
        raise ValueError("OpenRouter price ceiling cannot be represented exactly")
    return value


def usage_from(data, provider):
    raw = mapping(data.get("usage"))
    if not raw and provider == "groq":
        raw = mapping(mapping(data.get("x_groq")).get("usage"))
    if not raw:
        return None
    prompt = mapping(raw.get("prompt_tokens_details") or raw.get("input_tokens_details"))
    completion = mapping(raw.get("completion_tokens_details") or raw.get("output_tokens_details"))
    cached = count(prompt.get("cached_tokens"))
    if cached is None:
        cached = count(raw.get("prompt_cache_hit_tokens"))
    ticks = raw.get("cost_in_usd_ticks")
    reported = None
    if provider == "xai" and type(ticks) is int and ticks >= 0:
        reported = reported_money(Decimal(ticks) / Decimal(10_000_000_000))
    if provider == "openrouter":
        reported = reported_money(raw.get("cost"))
    writes = {}
    if provider == "openai" and (write_count := count(prompt.get("cache_write_tokens"))):
        writes["cache_write_30m"] = write_count
    inputs = count(raw.get("prompt_tokens", raw.get("input_tokens")))
    misses = count(raw.get("prompt_cache_miss_tokens"))
    missing = provider == "deepseek" and (
        cached is None or (misses is not None and cached + misses != inputs)
    )
    return Usage(
        input=inputs,
        output=count(raw.get("completion_tokens", raw.get("output_tokens"))),
        cached=cached, reasoning=count(completion.get("reasoning_tokens")),
        total=count(raw.get("total_tokens")), writes=writes, reported_cost=reported, missing_dimensions=missing,
    )


def normalize_content(message):
    result = dict(message)
    if "reasoning_content" in result and "reasoning" not in result:
        result["reasoning"] = result.pop("reasoning_content")
    parts = result.get("content")
    if isinstance(parts, list):
        result["content"] = "".join(
            part["text"] for part in parts
            if mapping(part).get("type") == "text" and isinstance(part.get("text"), str)
        ) or None
        reasoning = "".join(
            block if isinstance(block, str) else mapping(block).get("text", "")
            for part in parts if mapping(part).get("type") == "thinking"
            for block in part.get("thinking", [])
        )
        if reasoning:
            result["reasoning"] = reasoning
    return result


def complete(data, provider):
    if data.get("error"):
        raise ValueError("Provider error")
    choices = []
    for item in data["choices"]:
        if item.get("error") or item.get("finish_reason") in ERROR_FINISH:
            raise ValueError("Provider completion failed")
        message = normalize_content(item["message"])
        choices.append({**item, "message": message})
    return Event({"id": data.get("id"), "model": data.get("model"), "choices": choices},
                 usage_from(data, provider), True)


async def stream(response, provider):
    tool_calls = {}
    async for raw in sse_data(response):
        if raw.strip() == "[DONE]":
            yield Event(terminal=True, tool_calls=list(tool_calls.values()))
            return
        data = read_json(raw)
        if data.get("error"):
            raise ValueError("Provider stream error")
        choices = []
        for item in data.get("choices") or []:
            if item.get("error") or item.get("finish_reason") in ERROR_FINISH:
                raise ValueError("Provider stream error")
            delta = normalize_content(item.get("delta") or {})
            for part in delta.pop("tool_calls", []) or []:
                index = part.get("index")
                if type(index) is not int or index not in (0, 1):
                    raise ValueError("Invalid streamed tool call index")
                function = mapping(part.get("function"))
                name, arguments = tool_calls.get(index, ("", ""))
                if len(arguments) <= MAX_ARGUMENTS:
                    tool_calls[index] = (name + function.get("name", "")[:101],
                                         arguments + function.get("arguments", "")[:MAX_ARGUMENTS + 1])
            choices.append({**item, "delta": delta})
        yield Event({"id": data.get("id"), "model": data.get("model"), "choices": choices},
                    usage_from(data, provider))
