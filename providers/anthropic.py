import json
import httpx

import attachments
import generated_files
from pricing import Usage, count
from protocol import GatewayError, read_json, sse_data, upstream_error
from providers.base import Event, choice, mapping

COUNT_FIELDS = ("model", "messages", "system", "tools", "tool_choice")
# Server tools that run code in the sandbox (code_execution_20250825 and later).
CODE_TOOLS = {"bash_code_execution", "text_editor_code_execution", "code_execution"}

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
    media_type = metadata[5:].split(";", 1)[0]
    if attachments.kind(media_type) == "text_file":
        # Anthropic's documented route for CSV and text files outside the Files API: their text in the message.
        name = part["file"]["filename"]
        return {"type": "text", "text": f"Attached file {name}:\n\n{attachments.text_of(inline)}"}
    return {"type": "document" if document else "image", "source": {
        "type": "base64", "media_type": media_type, "data": data,
    }}


def request_for(model, body, output, settings, searches=0, files=False, paused=None):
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
    tools = []
    if searches:
        # The basic server tool runs searches directly, without code execution, on every listed Claude model.
        tools.append({"type": "web_search_20250305", "name": "web_search", "max_uses": searches})
    if files:
        # Claude builds files in Anthropic's sandbox with its built-in document skills.
        tools.append({"type": "code_execution_20250825", "name": "code_execution"})
        payload["container"] = {"skills": [{"type": "anthropic", "skill_id": skill, "version": "latest"}
                                           for skill in generated_files.ANTHROPIC_SKILLS]}
        system.append(generated_files.instructions("anthropic"))
    if tools:
        payload["tools"] = tools
    if system:
        payload["system"] = "\n\n".join(system)
    if body.get("prompt_cache"):
        cache_prefix(payload)
    if paused:
        # Resume a paused turn: the paused content goes back unchanged, in the same sandbox.
        payload["messages"].append({"role": "assistant", "content": paused["content"]})
        if paused.get("container") and "container" in payload:
            payload["container"] = {"id": paused["container"], **payload["container"]}
    effort = None if paused else effort_for(model, body)
    if effort:
        # Per-message effort: an empty system message after the newest user message sets this reply's thinking.
        # The top-level effort stays at the model's default and the cache marks stay where they were, so the
        # cached prefix still matches whatever level the previous reply used.
        payload["messages"].append({"role": "system", "content": [], "output_config": {"effort": effort}})
        headers["anthropic-beta"] = EFFORT_BETA
    # Anthropic accepts either sampling control, with availability depending on the model.
    return "https://api.anthropic.com/v1/messages", headers, payload


EFFORT_BETA = "mid-conversation-output-config-2026-07-01"


def effort_for(model, body):
    control = model.effort_control or {}
    return model.native_effort(body.get("effort")) if control.get("via") == "anthropic_message" else None


async def count_input(client, url, headers, payload):
    # Anthropic documents token counting as an estimate. Reserve a small margin above it so the
    # signed input bound still covers the billed prompt.
    try:
        response = await client.post(url + "/count_tokens", headers=headers,
                                     json=counted(payload), timeout=10)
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


CACHE = {"type": "ephemeral"}


def cache_prefix(payload):
    """Mark the stable prefix for Anthropic's 5-minute cache: the system prompt and the history before the newest message.

    The newest user message carries per-reply context, so the next reply's prefix ends just before it. Up to the
    marked history the next reply reads the cache (0.025x to 0.1x input); only what is new is written (1.25x).
    Prompts under the model's minimum (512 to 4,096 tokens) are simply not cached.
    """
    if isinstance(payload.get("system"), str):
        payload["system"] = [{"type": "text", "text": payload["system"], "cache_control": CACHE}]
    messages = payload["messages"]
    if len(messages) >= 2:
        message = messages[-2]
        content = message["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else [dict(part) for part in content]
        if blocks and blocks[-1].get("type") in {"text", "image", "document"}:
            blocks[-1]["cache_control"] = CACHE
            messages[-2] = {**message, "content": blocks}


def counted(payload):
    """The token-count request: no cache marks and no per-message effort, neither of which holds tokens to count."""
    data = {key: uncached(payload[key]) for key in COUNT_FIELDS if key in payload}
    if "messages" in data:
        data["messages"] = [message for message in data["messages"] if message.get("role") != "system"]
    return data


def uncached(value):
    """The same request without cache markers, which do not change the token count."""
    if isinstance(value, list):
        return [uncached(item) for item in value]
    if isinstance(value, dict):
        return {key: uncached(item) for key, item in value.items() if key != "cache_control"}
    return value


def usage_from(raw):
    ordinary = count(raw.get("input_tokens"))
    cached = count(raw.get("cache_read_input_tokens"))
    write = count(raw.get("cache_creation_input_tokens")) or 0
    detail = mapping(raw.get("cache_creation"))
    writes = {
        "cache_write_5m": count(detail.get("ephemeral_5m_input_tokens")) or 0,
        "cache_write_1h": count(detail.get("ephemeral_1h_input_tokens")) or 0,
    }
    # Only 5-minute writes are requested. A nonzero write with an unknown TTL needs reconciliation.
    return Usage(
        input=ordinary + (cached or 0) + write if ordinary is not None else None,
        output=count(raw.get("output_tokens")), cached=cached, writes=writes,
        missing_dimensions=sum(writes.values()) != write,
        searches=count(mapping(raw.get("server_tool_use")).get("web_search_requests")) or 0,
        # One sandbox session serves every code execution in a reply; its minimum billed time is charged.
        containers=1 if count(mapping(raw.get("server_tool_use")).get("code_execution_requests")) else 0,
    )


def code_cell(partial):
    """The code a finished code tool call ran: a bash command, a file the text editor wrote, or Python."""
    try:
        data = json.loads(partial or "{}")
    except ValueError:
        return None
    data = mapping(data)
    cell = data.get("file_text") or data.get("code") or data.get("command")
    return cell if isinstance(cell, str) and cell not in {"create", "str_replace", "view"} else None


def created_files(block):
    """File IDs captured from $OUTPUT_DIR by one bash code execution result."""
    result = mapping(block.get("content"))
    return [{"file_id": item["file_id"]} for item in result.get("content") or []
            if isinstance(mapping(item).get("file_id"), str)]


def result_sources(block):
    content = block.get("content")
    return [(item.get("url"), item.get("title"), item.get("page_age")) for item in content
            if mapping(item).get("type") == "web_search_result"] if isinstance(content, list) else []


def located(citations, start, end):
    return [(item.get("url"), item.get("title"), start, end) for item in citations
            if mapping(item).get("type") == "web_search_result_location"]


def complete(data, _):
    text, sources, citations, files = "", [], [], []
    for block in data["content"]:
        if block["type"] == "text":
            start = len(text)
            text += block.get("text", "")
            citations += located(block.get("citations") or [], start, len(text))
        elif block["type"] == "web_search_tool_result":
            sources += result_sources(block)
        elif block["type"] == "bash_code_execution_tool_result":
            files += created_files(block)
    message = {"role": "assistant", "content": text}
    thinking = "".join(block.get("thinking", "") for block in data["content"] if block["type"] == "thinking")
    if thinking:
        message["reasoning"] = thinking
    return Event(
        {"id": data.get("id"), "model": data.get("model"),
         "choices": [choice("message", message, FINISH.get(data.get("stop_reason")))]},
        usage_from(mapping(data.get("usage"))), True,
        search={"sources": sources, "citations": citations} if sources or citations else None, files=files,
    )


def keep(content, partial, index, kind, delta):
    if not isinstance(index, int):
        return
    if kind == "content_block_start":
        content[index] = dict(delta)
        if delta.get("type") in {"server_tool_use", "tool_use"}:
            partial[index] = ""
        return
    block = content.get(index)
    if block is None:
        return
    kind = delta.get("type")
    if kind == "text_delta":
        block["text"] = block.get("text", "") + delta.get("text", "")
    elif kind == "thinking_delta":
        block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
    elif kind == "signature_delta":
        block["signature"] = delta.get("signature")
    elif kind == "input_json_delta" and index in partial:
        partial[index] += delta.get("partial_json", "")
    elif kind == "citations_delta":
        block["citations"] = [*(block.get("citations") or []), delta.get("citation")]


def resumable(blocks, partial):
    """The streamed content blocks, rebuilt as the API returned them, to resume a paused turn."""
    content = []
    for index in sorted(blocks):
        block = dict(blocks[index])
        if index in partial:
            block["input"] = json.loads(partial[index] or "{}")
        content.append(block)
    return content


async def stream(response, _, offset=0):
    raw_usage = {}
    emitted = offset
    blocks = {}
    # Every content block, kept so a paused turn can be resumed.
    content, partial = {}, {}
    container = None
    stop = None
    # Code the model is running, by block, to tell which file format it is writing.
    code, written = {}, None
    async for raw in sse_data(response):
        data = read_json(raw)
        kind = data.get("type")
        if kind == "message_start":
            message = data["message"]
            raw_usage.update(mapping(message.get("usage")))
            container = mapping(message.get("container")).get("id") or container
            yield Event({"id": message.get("id"), "model": message.get("model"),
                         "choices": [choice("delta", {"role": "assistant"})]}, usage_from(raw_usage))
        elif kind in {"content_block_delta", "content_block_start"}:
            delta = mapping(data.get("delta") or data.get("content_block"))
            keep(content, partial, data.get("index"), kind, delta)
            if kind == "content_block_start" and delta.get("type") in {"thinking", "redacted_thinking"}:
                yield Event(activity={"state": "thinking"})
            elif kind == "content_block_start" and delta.get("type") == "server_tool_use" and delta.get("name") in CODE_TOOLS:
                code[data.get("index")] = ""
                yield Event(activity={"state": "creating_file", "format": written})
            elif delta.get("type") == "input_json_delta" and data.get("index") in code:
                code[data["index"]] += delta.get("partial_json", "")
                found = generated_files.code_format(code[data["index"]])
                if found and found != written:
                    written = found
                    yield Event(activity={"state": "creating_file", "format": written})
            if kind == "content_block_start" and delta.get("type") == "server_tool_use" and delta.get("name") == "web_search":
                yield Event(search={"searching": True})
            elif kind == "content_block_start" and delta.get("type") == "bash_code_execution_tool_result":
                # Reported at once, so a file survives a reply that is interrupted later.
                created = created_files(delta)
                if created:
                    yield Event(files=created)
            elif kind == "content_block_start" and delta.get("type") == "web_search_tool_result":
                yield Event(search={"sources": result_sources(delta)})
            elif kind == "content_block_start" and delta.get("type") == "text":
                blocks[data.get("index")] = (emitted, [])
            elif delta.get("type") == "citations_delta" and data.get("index") in blocks:
                blocks[data["index"]][1].append(mapping(delta.get("citation")))
            fields = {dst: delta[src] for src, dst in (("text", "content"), ("thinking", "reasoning"))
                      if isinstance(delta.get(src), str) and delta[src]}
            if fields:
                emitted += len(fields.get("content", ""))
                yield Event({"choices": [choice("delta", fields)]})
        elif kind == "content_block_stop" and data.get("index") in code:
            cell = code_cell(code.pop(data["index"]))
            if cell:
                yield Event(code=[cell])
        elif kind == "content_block_stop" and data.get("index") in blocks:
            start, citations = blocks.pop(data["index"])
            if citations:
                yield Event(search={"citations": located(citations, start, emitted)})
        elif kind == "message_delta":
            delta_usage = mapping(data.get("usage"))
            raw_usage.update(delta_usage)
            stop = mapping(data.get("delta")).get("stop_reason")
            container = mapping(mapping(data.get("delta")).get("container")).get("id") or container
            reason = FINISH.get(stop)
            yield Event({"choices": [choice("delta", {}, reason)]}, usage_from(raw_usage),
                        usage_final=bool(reason and count(delta_usage.get("output_tokens")) is not None))
        elif kind == "message_stop":
            paused = {"content": resumable(content, partial), "container": container} if stop == "pause_turn" else None
            yield Event(terminal=True, paused=paused)
            return
        elif kind == "error":
            raise ValueError("Anthropic stream error")
