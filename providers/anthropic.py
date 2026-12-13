import httpx

from artifact_tools import MAX_ARGUMENTS, tool_schema
from pricing import Usage, count
from protocol import GatewayError, encode, read_json, sse_data, upstream_error
from providers.base import Event, choice, mapping

COUNT_FIELDS = ("model", "messages", "system", "tools", "tool_choice")

FINISH = {
    "end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
    "tool_use": "tool_calls", "refusal": "content_filter", "model_context_window_exceeded": "length",
    "pause_turn": "provider_incomplete",
}


def input_part(part):
    if part["type"] == "text":
        return part
    document = part["type"] == "file"
    inline = part["file"]["file_data"] if document else part["image_url"]["url"]
    metadata, data = inline.split(",", 1)
    return {"type": "document" if document else "image", "source": {
        "type": "base64", "media_type": metadata[5:].split(";", 1)[0], "data": data,
    }}


def request_for(model, body, output, settings, searches=0):
    headers = {"x-api-key": settings.keys["anthropic"], "anthropic-version": "2023-06-01"}
    payload = {"model": model.native, "max_tokens": output, "stream": body["stream"], "messages": []}
    system = []
    for message in body["messages"]:
        role, content = message["role"], message["content"]
        if role in {"system", "developer"}:
            system.append(content)
            continue
        if isinstance(content, list):
            content = [input_part(part) for part in content]
        payload["messages"].append({"role": role, "content": content})
    if name := body.get("artifact_tool"):
        tool = tool_schema(name)
        payload["tools"] = [{"name": name, "description": tool["description"], "input_schema": tool["parameters"],
                             "strict": True}]
        # Sonnet 5.5 rejects forced tool choice even with adaptive thinking.
        payload["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        system.append(f"Use {name} exactly once to create the requested file. Put the complete file content in the tool arguments.")
    if searches:
        # The basic server tool runs searches directly, without code execution, on every listed Claude model.
        payload["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": searches}]
    if system:
        payload["system"] = "\n\n".join(system)
    # Anthropic accepts either sampling control, with availability depending on the model.
    return "https://api.anthropic.com/v1/messages", headers, payload


async def count_input(client, url, headers, payload):
    # Anthropic documents token counting as an estimate. Reserve a small margin above it so the
    # signed input bound still covers the billed prompt.
    try:
        response = await client.post(url + "/count_tokens", headers=headers,
                                     json={key: payload[key] for key in COUNT_FIELDS if key in payload}, timeout=10)
        if not response.is_success:
            error = await upstream_error(response)
            if error.code in {"provider_authentication_failed", "provider_model_access_denied",
                              "provider_billing_unavailable", "provider_rate_limited"}:
                raise error
        response.raise_for_status()
        tokens = count(read_json(response.content)["input_tokens"])
        if tokens:
            return tokens + max(64, tokens // 50)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    raise GatewayError(503, "quote_unavailable", "The provider could not count the request tokens.")


def usage_from(raw):
    ordinary = count(raw.get("input_tokens"))
    cached = count(raw.get("cache_read_input_tokens"))
    write = count(raw.get("cache_creation_input_tokens")) or 0
    detail = mapping(raw.get("cache_creation"))
    writes = {
        "cache_write_5m": count(detail.get("ephemeral_5m_input_tokens")) or 0,
        "cache_write_1h": count(detail.get("ephemeral_1h_input_tokens")) or 0,
    }
    # This adapter never supplies cache_control. A nonzero write with an unknown TTL needs reconciliation.
    return Usage(
        input=ordinary + (cached or 0) + write if ordinary is not None else None,
        output=count(raw.get("output_tokens")), cached=cached, writes=writes,
        missing_dimensions=sum(writes.values()) != write,
        searches=count(mapping(raw.get("server_tool_use")).get("web_search_requests")) or 0,
    )


def result_sources(block):
    content = block.get("content")
    return [(item.get("url"), item.get("title"), item.get("page_age")) for item in content
            if mapping(item).get("type") == "web_search_result"] if isinstance(content, list) else []


def located(citations, start, end):
    return [(item.get("url"), item.get("title"), start, end) for item in citations
            if mapping(item).get("type") == "web_search_result_location"]


def complete(data, _):
    text, sources, citations = "", [], []
    for block in data["content"]:
        if block["type"] == "text":
            start = len(text)
            text += block.get("text", "")
            citations += located(block.get("citations") or [], start, len(text))
        elif block["type"] == "web_search_tool_result":
            sources += result_sources(block)
    message = {"role": "assistant", "content": text}
    thinking = "".join(block.get("thinking", "") for block in data["content"] if block["type"] == "thinking")
    if thinking:
        message["reasoning"] = thinking
    return Event(
        {"id": data.get("id"), "model": data.get("model"),
         "choices": [choice("message", message, FINISH.get(data.get("stop_reason")))]},
        usage_from(mapping(data.get("usage"))), True,
        search={"sources": sources, "citations": citations} if sources or citations else None,
    )


async def stream(response, _):
    raw_usage = {}
    tool_inputs = {}
    emitted = 0
    blocks = {}
    async for raw in sse_data(response):
        data = read_json(raw)
        kind = data.get("type")
        if kind == "message_start":
            message = data["message"]
            raw_usage.update(mapping(message.get("usage")))
            yield Event({"id": message.get("id"), "model": message.get("model"),
                         "choices": [choice("delta", {"role": "assistant"})]}, usage_from(raw_usage))
        elif kind in {"content_block_delta", "content_block_start"}:
            delta = mapping(data.get("delta") or data.get("content_block"))
            if kind == "content_block_start" and delta.get("type") == "server_tool_use":
                yield Event(search={"searching": True})
            elif kind == "content_block_start" and delta.get("type") == "web_search_tool_result":
                yield Event(search={"sources": result_sources(delta)})
            elif kind == "content_block_start" and delta.get("type") == "text":
                blocks[data.get("index")] = (emitted, [])
            elif delta.get("type") == "citations_delta" and data.get("index") in blocks:
                blocks[data["index"]][1].append(mapping(delta.get("citation")))
            if delta.get("type") == "tool_use" and len(tool_inputs) < 2:
                tool_inputs[data["index"]] = (delta.get("name"), "", delta.get("input", {}))
            if delta.get("type") == "input_json_delta" and data.get("index") in tool_inputs:
                name, arguments, initial = tool_inputs[data["index"]]
                if len(arguments) <= MAX_ARGUMENTS:
                    tool_inputs[data["index"]] = (name, arguments + delta["partial_json"][:MAX_ARGUMENTS + 1], initial)
            fields = {dst: delta[src] for src, dst in (("text", "content"), ("thinking", "reasoning"))
                      if isinstance(delta.get(src), str) and delta[src]}
            if fields:
                emitted += len(fields.get("content", ""))
                yield Event({"choices": [choice("delta", fields)]})
        elif kind == "content_block_stop" and data.get("index") in blocks:
            start, citations = blocks.pop(data["index"])
            if citations:
                yield Event(search={"citations": located(citations, start, emitted)})
        elif kind == "message_delta":
            delta_usage = mapping(data.get("usage"))
            raw_usage.update(delta_usage)
            reason = FINISH.get(mapping(data.get("delta")).get("stop_reason"))
            yield Event({"choices": [choice("delta", {}, reason)]}, usage_from(raw_usage),
                        usage_final=bool(reason and count(delta_usage.get("output_tokens")) is not None))
        elif kind == "message_stop":
            yield Event(terminal=True, tool_calls=[(name, arguments or encode(initial))
                                                   for name, arguments, initial in tool_inputs.values()])
            return
        elif kind == "error":
            raise ValueError("Anthropic stream error")
