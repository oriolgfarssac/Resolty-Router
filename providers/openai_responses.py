import httpx

import attachments
import generated_files
import generated_images
from pricing import Usage, count
from protocol import GatewayError, read_json, sse_data, upstream_error
from providers.base import Event, choice, mapping

URL = "https://api.openai.com/v1/responses"
CACHE_PREFIX_BYTES = 4096
MAX_CACHE_BREAKPOINTS = 4


def explicit_cache(model):
    # Only models with published cache-write prices accept and bill explicit cache breakpoints.
    return "cache_write_30m" in model.pricing.get("base", {})


def input_part(part):
    if part["type"] == "text":
        return {"type": "input_text", "text": part["text"]}
    if part["type"] == "file":
        file = part["file"]
        # The Responses API reads PDF, Office and text files and recognizes them by their extension.
        mime = file["file_data"][5:].split(";", 1)[0]
        return {"type": "input_file", "filename": attachments.filename_for(file["filename"], mime), "file_data": file["file_data"]}
    image = part["image_url"]
    return {"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")}


def input_payload(model, body):
    messages = []
    prefix_bytes = 0
    cache_breakpoints = 0
    last_index = len(body["messages"]) - 1
    if not explicit_cache(model):
        cache_breakpoints = MAX_CACHE_BREAKPOINTS
    for index, message in enumerate(body["messages"]):
        role, content = message["role"], message["content"]
        if isinstance(content, list):
            messages.append({"role": role, "content": [input_part(part) for part in content]})
            # Leave any later multimodal prefix uncached as well.
            cache_breakpoints = MAX_CACHE_BREAKPOINTS
            continue
        if index < last_index and cache_breakpoints < MAX_CACHE_BREAKPOINTS:
            prefix_bytes += len(content.encode("utf-8"))
            if role == "user" and prefix_bytes >= CACHE_PREFIX_BYTES:
                content = [{"type": "input_text", "text": content,
                            "prompt_cache_breakpoint": {"mode": "explicit"}}]
                cache_breakpoints += 1
                prefix_bytes = 0
        messages.append({"role": role, "content": content})
    return {"model": model.native, "input": messages, "truncation": "disabled"}


def request_for(model, body, output, settings, searches=0, files=False, images=0):
    headers = {"Authorization": f"Bearer {settings.keys[model.provider]}"}
    payload = {
        **input_payload(model, body),
        "max_output_tokens": output,
        "stream": body["stream"],
        "store": False,
        "service_tier": "default",
    }
    if explicit_cache(model):
        payload["prompt_cache_options"] = {"mode": "explicit", "ttl": "30m"}
    effort = None if images else effort_for(model, body)
    if effort:
        # A configuration_update before the newest user message sets this reply's thinking. The request-level effort
        # stays at the model's default, so the cached prefix (and its hidden instructions) still match.
        payload["input"].insert(len(payload["input"]) - 1, {"type": "configuration_update", "reasoning": {"effort": effort}})
    if images:
        # Image mode: only the image tool, limited to the quoted number of images. The model decides whether to use it.
        payload.update(tools=[generated_images.tool()], tool_choice="auto",
                       max_tool_calls=images, instructions=generated_images.INSTRUCTIONS)
        return URL, headers, payload
    tools = []
    if searches:
        tools.append({"type": "web_search"})
        payload["include"] = ["web_search_call.action.sources"]
    if files:
        # The model builds files in an OpenAI-managed container and cites them in its reply.
        tools.append({"type": "code_interpreter", "container": {"type": "auto", "memory_limit": "1g"}})
        payload["instructions"] = generated_files.instructions("openai")
    if tools:
        # All built-in tools share one call limit per response.
        payload.update(tools=tools, tool_choice="auto",
                       max_tool_calls=searches + (generated_files.CODE_STEPS if files else 0))
    return URL, headers, payload


def effort_for(model, body):
    control = model.effort_control or {}
    return model.native_effort(body.get("effort")) if control.get("via") == "openai_update" else None


async def count_input(client, url, headers, payload):
    # Count the identical input used by Responses, including its message boundaries.
    counting_payload = {key: payload[key] for key in ("model", "input", "truncation")}
    # A configuration_update holds no tokens to count.
    counting_payload["input"] = [item for item in payload["input"] if item.get("type") != "configuration_update"]
    if "tools" in payload:
        counting_payload.update({key: payload[key] for key in ("tools", "tool_choice", "parallel_tool_calls") if key in payload})
    try:
        response = await client.post(url + "/input_tokens", headers=headers, json=counting_payload, timeout=12)
        if response.status_code in {400, 401, 402, 403, 404, 429}:
            error = await upstream_error(response)
            if error.code != "provider_rejected":
                raise error
        response.raise_for_status()
        tokens = count(response.json()["input_tokens"])
        if not tokens:
            raise ValueError("Invalid provider input token count")
        return tokens
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise GatewayError(503, "quote_unavailable", "The provider could not count the request tokens.") from None


def image_usage(response):
    """Finished image calls and the image tool's reported tokens. None when an image has no reported usage."""
    calls = [item for item in response.get("output") or [] if mapping(item).get("type") == "image_generation_call"]
    if not calls:
        return 0, 0, 0, 0
    usage = mapping(mapping(response.get("tool_usage")).get("image_gen"))
    prompt, output = mapping(usage.get("input_tokens_details")), mapping(usage.get("output_tokens_details"))
    counts = (count(prompt.get("text_tokens")), count(prompt.get("image_tokens")), count(output.get("image_tokens")))
    # Text input and image input make up the reported input; the image model writes only image tokens.
    if None in counts or counts[0] + counts[1] != count(usage.get("input_tokens")) or counts[2] != count(usage.get("output_tokens")):
        return None
    return len([item for item in calls if item.get("status") == "completed"]), *counts


def images_from(response):
    return [(item.get("id"), item.get("result"), item.get("output_format")) for item in response.get("output") or []
            if mapping(item).get("type") == "image_generation_call" and item.get("status") == "completed"]


def usage_from(response, model):
    raw = mapping(response.get("usage"))
    images = image_usage(response)
    prompt = mapping(raw.get("input_tokens_details"))
    output = mapping(raw.get("output_tokens_details"))
    cached = count(prompt.get("cached_tokens"))
    write = count(prompt.get("cache_write_tokens"))
    details = mapping(prompt.get("cache_write_tokens_details"))
    writes = {key: quantity for key, field in (
        ("cache_write_30m", "ttl_30m_tokens"), ("cache_write_12h", "ttl_12h_tokens"),
    ) if (quantity := count(details.get(field)))}
    # A total without a lifetime breakdown is 30m for our explicit request.
    if write and not details:
        writes["cache_write_30m"] = write
    # Without explicit breakpoints there are no billed writes, so an absent count is zero.
    if write is None and not details and not explicit_cache(model):
        write = 0
    return Usage(
        input=count(raw.get("input_tokens")), output=count(raw.get("output_tokens")),
        cached=cached, reasoning=count(output.get("reasoning_tokens")),
        total=count(raw.get("total_tokens")), writes=writes,
        missing_dimensions=cached is None or write is None or write != sum(writes.values())
        or response.get("service_tier") not in (None, "default") or images is None,
        searches=searches_from(response, model),
        # Code Interpreter is billed per container session.
        containers=len(containers(response)),
        **(dict(zip(("images", "image_text_input", "image_input", "image_output"), images)) if images else {}),
    )


def searches_from(response, model):
    if model.provider == "alibaba":
        # Model Studio bills the searches its service completed, reported as tool_usage.web_search.num_requests.
        reported = count(mapping(mapping(response.get("tool_usage")).get("web_search")).get("num_requests"))
        if reported is not None:
            return reported
    # Each web search tool call is billed; failed calls are not.
    return sum(1 for item in response.get("output") or [] if mapping(item).get("type") == "web_search_call"
               and item.get("status") != "failed")


def containers(response):
    return {item["container_id"] for item in response.get("output") or []
            if mapping(item).get("type") == "code_interpreter_call" and isinstance(item.get("container_id"), str)}


def created_files(response):
    """Container files the reply cites with container_file_citation annotations."""
    return [{"container_id": note["container_id"], "file_id": note["file_id"], "filename": note.get("filename")}
            for item in response.get("output") or [] if mapping(item).get("type") == "message"
            for part in item.get("content") or [] if mapping(part).get("type") == "output_text"
            for note in part.get("annotations") or [] if mapping(note).get("type") == "container_file_citation"
            and isinstance(note.get("container_id"), str) and isinstance(note.get("file_id"), str)]


def search_evidence(response):
    sources, citations, offset = [], [], 0
    for item in response.get("output") or []:
        item = mapping(item)
        if item.get("type") == "web_search_call":
            action = mapping(item.get("action"))
            sources += [(source.get("url"), source.get("title"), None) for source in action.get("sources") or []
                        if mapping(source).get("type") == "url"]
            if action.get("type") == "open_page":
                sources.append((action.get("url"), None, None))
        elif item.get("type") == "message":
            for part in item.get("content") or []:
                if mapping(part).get("type") != "output_text":
                    continue
                citations += [(note.get("url"), note.get("title"), offset + note["start_index"], offset + note["end_index"])
                              for note in part.get("annotations") or [] if mapping(note).get("type") == "url_citation"
                              and type(note.get("start_index")) is int and type(note.get("end_index")) is int]
                offset += len(part.get("text", ""))
    return {"sources": sources, "citations": citations} if sources or citations else None


def finish_reason(response):
    if response.get("status") == "completed":
        return "stop"
    if response.get("status") == "incomplete":
        reason = mapping(response.get("incomplete_details")).get("reason")
        if reason == "max_output_tokens":
            return "length"
        if reason == "content_filter":
            return "content_filter"
        return "provider_incomplete"
    raise ValueError("OpenAI response did not complete")


def identity(response):
    return {"id": response.get("id"), "model": response.get("model")}


def complete(response, model):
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
                 usage_from(response, model), True, search=search_evidence(response),
                 files=created_files(response), containers=sorted(containers(response)), images=images_from(response))


async def stream(response, model):
    # Code the model is running, by output item, to tell which file format it is writing.
    code, written = {}, None
    async for raw in sse_data(response):
        if raw == "[DONE]":
            return
        data = read_json(raw)
        kind = data.get("type")
        if kind == "response.created":
            yield Event({**identity(data["response"]), "choices": [choice("delta", {"role": "assistant"})]})
        elif kind == "response.output_item.added" and mapping(data.get("item")).get("type") == "web_search_call":
            yield Event(search={"searching": True})
        elif kind == "response.output_item.added" and mapping(data.get("item")).get("type") == "reasoning":
            yield Event(activity={"state": "thinking"})
        elif kind == "response.output_item.added" and mapping(data.get("item")).get("type") == "image_generation_call":
            yield Event(activity={"state": "creating_image"})
        elif kind == "response.output_item.done" and mapping(data.get("item")).get("type") == "image_generation_call":
            item = data["item"]
            # Sent as soon as it is finished, so an image survives a reply that is cut short afterwards.
            if item.get("status") == "completed":
                yield Event(images=[(item.get("id"), item.get("result"), item.get("output_format"))])
        elif kind == "response.output_item.done" and mapping(data.get("item")).get("type") == "code_interpreter_call":
            finished = data["item"].get("code")
            if isinstance(finished, str) and finished:
                yield Event(code=[finished])
        elif kind == "response.output_item.added" and mapping(data.get("item")).get("type") == "code_interpreter_call":
            code[data.get("output_index")] = ""
            container = mapping(data.get("item")).get("container_id")
            # Known before the reply ends, so files survive an interrupted reply and the container is removed.
            yield Event(activity={"state": "creating_file", "format": written},
                        containers=[container] if isinstance(container, str) and container else None)
        elif kind == "response.code_interpreter_call_code.delta" and data.get("output_index") in code:
            code[data["output_index"]] += data.get("delta") or ""
            found = generated_files.code_format(code[data["output_index"]])
            if found and found != written:
                written = found
                yield Event(activity={"state": "creating_file", "format": written})
        elif kind in {"response.output_text.delta", "response.refusal.delta"}:
            field = "content" if kind == "response.output_text.delta" else "refusal"
            yield Event({"choices": [choice("delta", {field: data["delta"]})]})
        elif kind in {"response.completed", "response.incomplete"}:
            result = data["response"]
            yield Event({**identity(result), "choices": [choice("delta", {}, finish_reason(result))]},
                        usage_from(result, model), usage_final=True, search=search_evidence(result))
            yield Event(terminal=True, files=created_files(result), containers=sorted(containers(result)),
                        code=[item["code"] for item in result.get("output") or [] if mapping(item).get("type") == "code_interpreter_call"
                              and isinstance(item.get("code"), str) and item["code"]])
            return
        elif kind == "response.failed":
            result = mapping(data.get("response"))
            yield Event(identity(result), usage_from(result, model), usage_final=True, containers=sorted(containers(result)))
            raise ValueError("OpenAI response failed")
        elif kind == "error":
            raise ValueError("OpenAI response failed")
