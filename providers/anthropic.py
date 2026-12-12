from artifact_tools import MAX_ARGUMENTS, tool_schema
from pricing import Usage, count
from protocol import encode, read_json, sse_data
from providers.base import Event, choice, mapping
from research import CITATION_POOL, MAX_CITATIONS, MAX_SEARCH_CALLS, citation, public_url, search_instructions, search_limit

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


def request_for(model, body, output, settings):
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
    if body.get("web_search"):
        payload["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": search_limit(body)},
                            *payload.get("tools", [])]
        system.append(search_instructions(search_limit(body)))
        if name:
            system.append(f"After successful research, give a short answer with native citations, then call {name} "
                          "once to create the file. The application adds its source list.")
    if system:
        payload["system"] = "\n\n".join(system)
    # Anthropic accepts either sampling control, with availability depending on the model.
    return "https://api.anthropic.com/v1/messages", headers, payload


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
        search_requests=count(mapping(raw.get("server_tool_use")).get("web_search_requests")),
    )


def complete(data, _):
    message = {"role": "assistant", "content": "".join(
        block.get("text", "") for block in data["content"] if block["type"] == "text"
    )}
    thinking = "".join(block.get("thinking", "") for block in data["content"] if block["type"] == "thinking")
    if thinking:
        message["reasoning"] = thinking
    return Event(
        {"id": data.get("id"), "model": data.get("model"),
         "choices": [choice("message", message, FINISH.get(data.get("stop_reason")))]},
        usage_from(mapping(data.get("usage"))), True,
    )


async def stream(response, _):
    raw_usage = {}
    tool_inputs = {}
    search_ids = set()
    sources = {}
    cited = []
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
            if delta.get("type") == "server_tool_use" and delta.get("name") == "web_search":
                if isinstance(delta.get("id"), str) and len(search_ids) < MAX_SEARCH_CALLS:
                    search_ids.add(delta["id"])
                    yield Event(search_progress="searching")
            elif delta.get("type") == "web_search_tool_result" and delta.get("tool_use_id") in search_ids:
                results = delta.get("content")
                if isinstance(results, list):
                    for item in results[:CITATION_POOL]:
                        item = mapping(item)
                        if item.get("type") == "web_search_result" and (url := public_url(item.get("url"))):
                            sources[url] = item
                    if sources:
                        yield Event(search_progress="preparing_answer")
            elif delta.get("type") == "citations_delta" and len(cited) < CITATION_POOL:
                item = mapping(delta.get("citation"))
                if item.get("type") == "web_search_result_location":
                    cited.append(item)
            if delta.get("type") == "tool_use" and len(tool_inputs) < 2:
                tool_inputs[data["index"]] = (delta.get("name"), "", delta.get("input", {}))
            if delta.get("type") == "input_json_delta" and data.get("index") in tool_inputs:
                name, arguments, initial = tool_inputs[data["index"]]
                if len(arguments) <= MAX_ARGUMENTS:
                    tool_inputs[data["index"]] = (name, arguments + delta["partial_json"][:MAX_ARGUMENTS + 1], initial)
            fields = {dst: delta[src] for src, dst in (("text", "content"), ("thinking", "reasoning"))
                      if isinstance(delta.get(src), str) and delta[src]}
            if fields:
                yield Event({"choices": [choice("delta", fields)]})
        elif kind == "message_delta":
            delta_usage = mapping(data.get("usage"))
            raw_usage.update(delta_usage)
            reason = FINISH.get(mapping(data.get("delta")).get("stop_reason"))
            citations = {}
            for item in cited:
                url = public_url(item.get("url"))
                if url in sources and url not in citations:
                    citations[url] = citation("anthropic", item, sources[url])
                    if len(citations) == MAX_CITATIONS:
                        break
            # The first snapshot precedes search. Do not reuse its input
            # counts when the final search input metering is unavailable.
            usage = usage_from(delta_usage if search_ids or "server_tool_use" in delta_usage else raw_usage)
            # Only terminal server metering can price a search. In particular,
            # a successful result cannot be reconciled with a missing or zero counter.
            if "server_tool_use" not in delta_usage or (sources and usage.search_requests == 0):
                usage.search_requests = None
            yield Event({"choices": [choice("delta", {}, reason)]}, usage,
                        citations=list(citations.values()),
                        usage_final=bool(reason and count(delta_usage.get("output_tokens")) is not None))
        elif kind == "message_stop":
            yield Event(terminal=True, tool_calls=[(name, arguments or encode(initial))
                                                   for name, arguments, initial in tool_inputs.values()])
            return
        elif kind == "error":
            raise ValueError("Anthropic stream error")
