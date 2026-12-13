import json

import httpx

from artifact_tools import tool_schema
from pricing import Usage, count
from protocol import GatewayError, invalid_constant, read_json, sse_data, upstream_error
from providers.base import Event, choice, mapping
from search import byte_to_point

FINISH = {
    "STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter",
    "RECITATION": "content_filter", "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter", "SPII": "content_filter", "IMAGE_SAFETY": "content_filter",
    "MALFORMED_FUNCTION_CALL": "invalid_tool_call", "UNEXPECTED_TOOL_CALL": "invalid_tool_call",
    "MISSING_THOUGHT_SIGNATURE": "invalid_tool_call", "OTHER": "provider_incomplete",
}


def request_for(model, body, output, settings, searches=0):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model.native}"
    url += ":streamGenerateContent?alt=sse" if body["stream"] else ":generateContent"
    headers = {"x-goog-api-key": settings.keys["google"]}
    payload = {"contents": [], "generationConfig": {"maxOutputTokens": output, "candidateCount": 1}}
    system = []
    for message in body["messages"]:
        role, content = message["role"], message["content"]
        if role in {"system", "developer"}:
            system.append({"text": content})
            continue
        if isinstance(content, str):
            parts = [{"text": content}]
        else:
            parts = []
            for part in content:
                if part["type"] == "text":
                    parts.append({"text": part["text"]})
                else:
                    inline = part["file"]["file_data"] if part["type"] == "file" else part["image_url"]["url"]
                    media, data = inline.split(",", 1)
                    parts.append({"inlineData": {"mimeType": media[5:].split(";")[0], "data": data}})
        payload["contents"].append({"role": "model" if role == "assistant" else "user", "parts": parts})
    if system:
        payload["systemInstruction"] = {"parts": system}
    payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "low", "includeThoughts": True}
    if name := body.get("artifact_tool"):
        tool = tool_schema(name)
        payload["tools"] = [{"functionDeclarations": [{"name": name, "description": tool["description"],
                                                        "parametersJsonSchema": tool["parameters"]}]}]
        payload["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}
    if searches:
        # Grounding with Google Search: the model decides whether and what to search.
        payload["tools"] = [{"google_search": {}}]
    return url, headers, payload


async def count_input(client, url, headers, payload):
    model_url = url.rsplit(":", 1)[0]
    model = "models/" + model_url.rsplit("/", 1)[-1]
    try:
        # Count native messages, instructions, tools and inline media in the same request shape.
        response = await client.post(model_url + ":countTokens", headers=headers,
                                     json={"generateContentRequest": {"model": model, **payload}}, timeout=10)
        if not response.is_success:
            error = await upstream_error(response)
            if error.code in {"provider_authentication_failed", "provider_model_access_denied",
                              "provider_billing_unavailable", "provider_rate_limited"}:
                raise error
        response.raise_for_status()
        tokens = count(read_json(response.content)["totalTokens"])
        if tokens:
            return tokens
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    raise GatewayError(503, "quote_unavailable", "The provider could not count the request tokens.")


def usage_from(raw, finished=False):
    if not raw:
        return None
    output = count(raw.get("candidatesTokenCount"))
    reasoning = count(raw.get("thoughtsTokenCount"))
    prompt = count(raw.get("promptTokenCount"))
    # Grounding results arrive as tool-use prompt tokens, billed as input.
    tool = count(raw.get("toolUsePromptTokenCount")) or 0
    input_tokens = prompt + tool if prompt is not None else None
    total = count(raw.get("totalTokenCount"))
    if output is None and finished and input_tokens is not None and total == input_tokens + (reasoning or 0):
        output = 0
    return Usage(input_tokens, output + (reasoning or 0) if output is not None else None,
                 count(raw.get("cachedContentTokenCount")), reasoning, total)


class Grounding:
    """Collects groundingMetadata across a reply. Streaming sends each grounding chunk once."""

    def __init__(self):
        self.queries, self.chunks, self.supports, self.suggestions, self.text = set(), [], [], None, ""

    def add(self, candidate, text):
        self.text += text
        metadata = mapping(candidate.get("groundingMetadata"))
        if not metadata:
            return None
        self.queries.update(query for query in metadata.get("webSearchQueries") or []
                            if isinstance(query, str) and query.strip())
        self.chunks += [mapping(mapping(item).get("web")) for item in metadata.get("groundingChunks") or []]
        self.supports += [mapping(item) for item in metadata.get("groundingSupports") or []]
        rendered = mapping(metadata.get("searchEntryPoint")).get("renderedContent")
        self.suggestions = rendered if isinstance(rendered, str) else self.suggestions
        return {"searching": True}

    def evidence(self):
        if not self.queries and not self.chunks:
            return None
        citations = []
        for support in self.supports:
            segment = mapping(support.get("segment"))
            start, end = byte_to_point(self.text, segment.get("startIndex", 0)), byte_to_point(self.text, segment.get("endIndex"))
            for index in support.get("groundingChunkIndices") or []:
                if type(index) is int and 0 <= index < len(self.chunks):
                    citations.append((self.chunks[index].get("uri"), self.chunks[index].get("title"), start, end))
        return {"searching": True, "sources": [(chunk.get("uri"), chunk.get("title"), None) for chunk in self.chunks],
                "citations": citations, "suggestions": self.suggestions}


def translate(data, key, grounding=None):
    if data.get("error"):
        raise ValueError("Gemini provider error")
    choices = []
    calls = []
    search = None
    for item in data.get("candidates", []):
        parts = mapping(item.get("content")).get("parts", [])
        if key == "delta":
            calls.extend((part["functionCall"].get("name"), json.dumps(part["functionCall"].get("args", {})))
                         for part in parts if isinstance(part.get("functionCall"), dict))
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        thinking = "".join(p.get("text", "") for p in parts if p.get("thought"))
        message = {"role": "assistant"}
        if text or key == "message":
            message["content"] = text
        if thinking:
            message["reasoning"] = thinking
        if grounding is not None and (progress := grounding.add(item, text)):
            search = progress
        reason = item.get("finishReason")
        finish = FINISH.get(reason, "provider_incomplete") if reason and reason != "FINISH_REASON_UNSPECIFIED" else None
        choices.append(choice(key, message, finish))
    if not choices and mapping(data.get("promptFeedback")).get("blockReason"):
        choices.append(choice(key, {"role": "assistant", "content": ""}, "content_filter"))
    finished = any(item["finish_reason"] for item in choices)
    usage = usage_from(mapping(data.get("usageMetadata")), finished)
    if usage and grounding is not None:
        # Google bills each search query the model runs; the response reports its queries.
        usage.searches = len(grounding.queries)
    return Event({"id": data.get("responseId"), "model": data.get("modelVersion"), "choices": choices},
                 usage, key == "message", tool_calls=calls, usage_final=finished, search=search)


def complete(data, _):
    grounding = Grounding()
    event = translate(data, "message", grounding)
    event.search = grounding.evidence()
    return event


async def stream(response, _):
    finished = False
    grounding = Grounding()
    async for raw in sse_data(response):
        if raw == "[DONE]":
            break
        event = translate(json.loads(raw, parse_constant=invalid_constant), "delta", grounding)
        finished |= any(item["finish_reason"] for item in event.payload["choices"])
        yield event
    if finished:
        yield Event(terminal=True, search=grounding.evidence())
