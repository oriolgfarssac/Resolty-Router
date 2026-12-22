import json
from decimal import Decimal

import attachments
from config import PROVIDERS
from pricing import Usage, count, reported_money
from protocol import GatewayError, read_json, sse_data
from providers.base import Event, mapping

ERROR_FINISH = {"error", "insufficient_system_resource", "aborted"}


def request_for(model, body, output, settings, searches=0, files=False):
    spec = PROVIDERS[model.provider]
    headers = {"Authorization": f"Bearer {settings.key_for(model)}"}
    url = spec.url
    if model.provider == "alibaba":
        url = url.format(workspace=settings.workspace_for(model))
    payload = dict(body)
    # Compatible providers cache prefixes automatically; the flag is Resolty's, not theirs.
    payload.pop("prompt_cache", None)
    # Resolty's thinking level is not a field these providers know; their effort comes from the registry.
    payload.pop("effort", None)
    if model.provider == "deepseek":
        payload["messages"] = [deepseek_message(message) for message in body["messages"]]
    if model.provider == "alibaba":
        payload["messages"] = [inline_text_files(message) for message in body["messages"]]
    payload.update({"model": model.native, spec.cap_field: output})
    if body["stream"] and spec.stream_usage:
        payload["stream_options"] = {"include_usage": True}
    if searches and model.provider == "deepseek":
        # DeepSeek runs its own search steps; the step count has no request parameter.
        payload["tools"] = [{"type": "deepseek_web_search"}]
    if model.provider == "xai":
        payload["service_tier"] = "default"
    if model.provider == "alibaba":
        alibaba_reasoning(model, payload, output)
    if model.provider == "mistral":
        mistral_options(model, payload)
    return url, headers, payload


def mistral_options(model, payload):
    """Standard capacity only, so a reply is never billed at a priority rate the quote did not use; text files go
    inline; and the model's thinking depth. Mistral counts its thinking trace in the completion, so max_tokens bounds
    thinking and answer together and the quote's output reservation covers both."""
    payload["messages"] = [inline_text_files(message) for message in payload["messages"]]
    payload["service_tier"] = "standard_only"
    if model.reasoning_effort:
        payload["reasoning_effort"] = model.reasoning_effort
    # Replies are not capped below the context window, so the prompt and the reply must share it: Mistral rejects a
    # request whose prompt plus max_tokens exceeds the context. A text prompt's byte bound is never below its real
    # size; with images there is no bound, so the reply keeps at most half the window. Sending less than the quoted
    # output is always safe: the quote reserves the larger amount.
    prompt = bound_input(model, payload)
    room = model.context - prompt if prompt is not None else model.context // 2
    payload["max_tokens"] = max(1, min(payload["max_tokens"], room))


def alibaba_reasoning(model, payload, output):
    """Bound Model Studio's reasoning, which is billed as output, to the thinking bound the quote reserves.

    For Qwen 3.7+ and Kimi, max_completion_tokens caps the chain of thought plus the answer, so the answer
    budget plus the thinking bound is a hard ceiling. Qwen also takes thinking_budget, which ends thinking
    early enough to leave the answer its room. Kimi and DeepSeek have no thinking budget, so they think at
    the model's reasoning_effort ("high" unless set; Kimi's own default is "max"). GLM documents neither for GLM-5.4: its thinking bound is its whole output limit.
    """
    family = model.native.split("-", 1)[0]
    thinking = "reasoning" in model.capabilities and model.thinking_bound > 0
    if family == "glm":
        return
    if family in {"kimi", "deepseek"}:
        payload.pop("max_tokens", None)
        payload["max_completion_tokens"] = output + model.thinking_bound
        payload["reasoning_effort"] = model.reasoning_effort or "high"
        return
    payload["enable_thinking"] = thinking
    if thinking:
        payload.pop("max_tokens", None)
        payload["max_completion_tokens"] = output + model.thinking_bound
        payload["thinking_budget"] = model.thinking_bound


# DeepSeek's chat template adds a few special tokens around the conversation and each message.
TEMPLATE_TOKENS = 256
MESSAGE_TOKENS = 16


def bound_input(model, payload):
    """A strict upper bound on DeepSeek's, Qwen's or Mistral's prompt tokens for a text-only request, or None.

    None has a token-counting endpoint. Their byte-level BPE tokenizers (Mistral's is Tekken) never make more tokens than the text
    has UTF-8 bytes, so the serialized messages (keys and quotes included, which only adds margin) bound the
    prompt. Images and files have no byte bound, so those requests keep the whole-context reservation. The bound
    matters: usage above the quoted input leaves a reply unsettled.
    """
    if model.provider not in {"deepseek", "alibaba", "mistral"}:
        return None
    total = TEMPLATE_TOKENS
    for message in payload.get("messages") or []:
        content = message.get("content")
        if isinstance(content, list) and any(not isinstance(part, dict) or part.get("type") != "text" for part in content):
            return None
        if not isinstance(content, (str, list)):
            return None
        total += MESSAGE_TOKENS + len(json.dumps(message, ensure_ascii=False).encode("utf-8"))
    return min(total, model.max_input or model.context)


def inline_text_files(message):
    """A text file (TXT, Markdown, CSV, TSV) goes as its full text. Images stay inline; nothing is stored."""
    if not isinstance(message["content"], list):
        return message
    parts = []
    for part in message["content"]:
        mime = part["file"]["file_data"][5:].split(";", 1)[0] if part["type"] == "file" and "file" in part else None
        if attachments.kind(mime) == "text_file":
            parts.append({"type": "text", "text": f"Attached file {part['file']['filename']}:\n\n"
                                                  + attachments.text_of(part["file"]["file_data"])})
        else:
            parts.append(part)
    return {**message, "content": parts}


def deepseek_message(message):
    """DeepSeek reads inline images, and a text file goes as its text, so neither is stored at DeepSeek.

    PDF, Office and Excel parts stay as they are: a quote only fingerprints them, and before dispatch
    providers/deepseek_files.py uploads them and replaces them with file IDs.
    """
    if not isinstance(message["content"], list):
        return message
    parts = []
    for part in message["content"]:
        mime = part["file"]["file_data"][5:].split(";", 1)[0] if part["type"] == "file" and "file" in part else None
        if attachments.kind(mime) == "text_file":
            parts.append({"type": "text", "text": f"Attached file {part['file']['filename']}:\n\n"
                                                  + attachments.text_of(part["file"]["file_data"])})
        else:
            parts.append(part)
    return {**message, "content": parts}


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
    async for raw in sse_data(response):
        if raw.strip() == "[DONE]":
            yield Event(terminal=True)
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
            delta.pop("tool_calls", None)
            choices.append({**item, "delta": delta})
        usage = usage_from(data, model.provider)
        final_usage = usage and data.get("choices") == [] and usage.reported_cost is not None
        yield Event({"id": data.get("id"), "model": data.get("model"), "choices": choices},
                    usage, usage_final=bool(final_usage), search=search)
