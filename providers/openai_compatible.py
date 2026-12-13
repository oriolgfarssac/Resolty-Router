from decimal import Decimal

from artifact_tools import MAX_ARGUMENTS, tool_schema
from config import PROVIDERS
from pricing import Usage, count, reported_money
from protocol import GatewayError, read_json, sse_data
from providers.base import Event, mapping

ERROR_FINISH = {"error", "insufficient_system_resource", "aborted"}


def request_for(model, body, output, settings, searches=0):
    spec = PROVIDERS[model.provider]
    headers = {"Authorization": f"Bearer {settings.keys[model.provider]}"}
    url = spec.url
    if model.provider == "alibaba":
        url = url.format(workspace=settings.dashscope_workspace)
    payload = {key: value for key, value in body.items() if key != "artifact_tool"}
    payload.update({"model": model.native, spec.cap_field: output})
    if body["stream"] and spec.stream_usage:
        payload["stream_options"] = {"include_usage": True}
    if name := body.get("artifact_tool"):
        payload.update(tools=[{"type": "function", "function": tool_schema(name)}],
                       tool_choice={"type": "function", "function": {"name": name}})
        if model.provider == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["parallel_tool_calls"] = False
    if searches and model.provider == "deepseek":
        # DeepSeek runs its own search steps; the step count has no request parameter.
        payload["tools"] = [{"type": "deepseek_web_search"}]
    if model.provider == "xai":
        payload["service_tier"] = "default"
    if model.provider == "alibaba":
        payload["enable_thinking"] = False
    return url, headers, payload


def usage_from(data, provider):
    raw = mapping(data.get("usage"))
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
    inputs = count(raw.get("prompt_tokens", raw.get("input_tokens")))
    misses = count(raw.get("prompt_cache_miss_tokens"))
    missing = provider == "deepseek" and (
        cached is None or (misses is not None and cached + misses != inputs)
    )
    # None of these providers publish cache-write prices, so a reported write cannot be priced.
    if count(prompt.get("cache_write_tokens")) or count(raw.get("cache_write_tokens")):
        missing = True
    return Usage(
        input=inputs,
        output=count(raw.get("completion_tokens", raw.get("output_tokens"))),
        cached=cached, reasoning=count(completion.get("reasoning_tokens")),
        total=count(raw.get("total_tokens")), reported_cost=reported, missing_dimensions=missing,
        searches=count(mapping(raw.get("server_tool_use")).get("tool_search")) or 0,
    )


def search_evidence(message):
    """DeepSeek web tool steps and url_citation annotations, in reply code points."""
    steps = message.pop("server_tool_calls", None)
    notes = message.pop("annotations", None)
    event = message.pop("server_tool_event", None)
    sources = [(source.get("url"), source.get("title"), source.get("published_at"))
               for step in steps or [] if isinstance(step, dict)
               for call in step.get("calls") or [] if isinstance(call, dict)
               for source in call.get("sources") or [] if isinstance(source, dict)]
    citations = [(note.get("url"), note.get("title"), note.get("start_index"), note.get("end_index"))
                 for note in notes or [] if mapping(note).get("type") == "url_citation"]
    if sources or citations:
        return {"searching": True, "sources": sources, "citations": citations}
    return {"searching": True} if event or steps else None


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


def complete(data, model):
    if data.get("error"):
        raise ValueError("Provider error")
    choices = []
    for item in data["choices"]:
        if item.get("error") or item.get("finish_reason") in ERROR_FINISH:
            raise ValueError("Provider completion failed")
        message = normalize_content(item["message"])
        search = search_evidence(message)
        choices.append({**item, "message": message})
    return Event({"id": data.get("id"), "model": data.get("model"), "choices": choices},
                 usage_from(data, model.provider), True, search=search if data["choices"] else None)


async def stream(response, model):
    tool_calls = {}
    async for raw in sse_data(response):
        if raw.strip() == "[DONE]":
            yield Event(terminal=True, tool_calls=list(tool_calls.values()))
            return
        data = read_json(raw)
        if data.get("error"):
            raise ValueError("Provider stream error")
        choices = []
        search = None
        for item in data.get("choices") or []:
            if item.get("error") or item.get("finish_reason") in ERROR_FINISH:
                raise ValueError("Provider stream error")
            delta = normalize_content(item.get("delta") or {})
            search = search_evidence(delta) or search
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
        usage = usage_from(data, model.provider)
        final_usage = usage and data.get("choices") == [] and usage.reported_cost is not None
        yield Event({"id": data.get("id"), "model": data.get("model"), "choices": choices},
                    usage, usage_final=bool(final_usage), search=search)
