import httpx

from artifact_tools import tool_schema
from pricing import Usage, count
from protocol import GatewayError, read_json, sse_data, upstream_error
from providers.base import Event, choice, mapping
from research import CITATION_POOL, MAX_CITATIONS, citation, public_url, search_instructions, search_limit

SOL_MODEL = "openai/gpt-6.2-sol"
RESPONSES_MODELS = {SOL_MODEL: "gpt-6.2-sol", "openai/gpt-6.2-astra": "gpt-6.2-astra"}
URL = "https://api.openai.com/v1/responses"
CACHE_PREFIX_BYTES = 4096
MAX_CACHE_BREAKPOINTS = 4


def supports_quotes(model):
    return model.provider == "openai" and RESPONSES_MODELS.get(model.id) == model.native


def input_part(part):
    if part["type"] == "text":
        return {"type": "input_text", "text": part["text"]}
    if part["type"] == "file":
        file = part["file"]
        filename = file["filename"]
        if not filename.lower().endswith(".pdf"):
            filename += ".pdf"
        return {"type": "input_file", "filename": filename, "file_data": file["file_data"]}
    image = part["image_url"]
    return {"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")}


def input_payload(model, body):
    messages = []
    prefix_bytes = 0
    cache_breakpoints = 0
    last_index = len(body["messages"]) - 1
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
    if name := body.get("artifact_tool"):
        payload.update(tools=[{"type": "function", "strict": True, **tool_schema(name)}],
                       tool_choice={"type": "function", "name": name}, parallel_tool_calls=False)
    if body.get("web_search"):
        payload["tools"] = [{"type": "web_search", "search_context_size": "medium" if output >= 4096 else "low",
                             "external_web_access": True,
                             "return_token_budget": "default"}, *payload.get("tools", [])]
        payload.update(max_tool_calls=search_limit(body), include=["web_search_call.action.sources"],
                       tool_choice="auto" if name else {"type": "web_search"}, parallel_tool_calls=False,
                       instructions=search_instructions(search_limit(body)))
        if name:
            payload["instructions"] += (f" After successful research, give a short answer with native citations, then use {name} "
                                        "once to create the file. The application adds its source list.")
    return URL, headers, payload


async def count_input(client, url, headers, payload):
    # Count the identical input used by Responses, including its message boundaries.
    counting_payload = {key: payload[key] for key in ("model", "input", "truncation")}
    if "tools" in payload:
        counting_payload.update({key: payload[key] for key in ("tools", "tool_choice", "parallel_tool_calls")})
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


def usage_from(response):
    raw = mapping(response.get("usage"))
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
    return Usage(
        input=count(raw.get("input_tokens")), output=count(raw.get("output_tokens")),
        cached=cached, reasoning=count(output.get("reasoning_tokens")),
        total=count(raw.get("total_tokens")), writes=writes,
        missing_dimensions=cached is None or write is None or write != sum(writes.values())
        or response.get("service_tier") not in (None, "default"),
        search_requests=count(mapping(mapping(response.get("tool_usage")).get("web_search")).get("num_requests")),
    )


def search_citations(response):
    output = response.get("output") or []
    sources = {}
    for item in output:
        if item.get("type") == "web_search_call" and item.get("status") == "completed":
            for source in (mapping(item.get("action")).get("sources") or [])[:CITATION_POOL]:
                source = mapping(source)
                if url := public_url(source.get("url")):
                    sources[url] = source

    citations = {}
    offset = 0
    for item in output:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if part.get("type") != "output_text":
                continue
            length = len(part.get("text") or "")
            for annotation in (part.get("annotations") or [])[:CITATION_POOL]:
                if annotation.get("type") != "url_citation":
                    continue
                url = public_url(annotation.get("url"))
                if url not in sources or url in citations:
                    continue
                start, end = annotation.get("start_index"), annotation.get("end_index")
                location = {"start": offset + start, "end": offset + end} if (
                    type(start) is int and type(end) is int and 0 <= start <= end <= length
                ) else None
                citations[url] = citation("openai", annotation, sources[url], location)
                if len(citations) == MAX_CITATIONS:
                    return list(citations.values())
            offset += length
    return list(citations.values())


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
        elif kind == "response.web_search_call.searching":
            yield Event(search_progress="searching")
        elif kind == "response.web_search_call.completed":
            yield Event(search_progress="preparing_answer")
        elif kind in {"response.output_text.delta", "response.refusal.delta"}:
            field = "content" if kind == "response.output_text.delta" else "refusal"
            yield Event({"choices": [choice("delta", {field: data["delta"]})]})
        elif kind in {"response.completed", "response.incomplete"}:
            result = data["response"]
            calls = [(item.get("name"), item.get("arguments")) for item in result.get("output", [])
                     if item.get("type") == "function_call"]
            yield Event({**identity(result), "choices": [choice("delta", {}, finish_reason(result))]},
                        usage_from(result), tool_calls=calls, usage_final=True, citations=search_citations(result))
            yield Event(terminal=True)
            return
        elif kind == "response.failed":
            result = mapping(data.get("response"))
            yield Event(identity(result), usage_from(result), usage_final=True, citations=search_citations(result))
            raise ValueError("OpenAI response failed")
        elif kind == "error":
            raise ValueError("OpenAI response failed")
