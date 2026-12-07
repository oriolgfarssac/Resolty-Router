import json

from artifact_tools import tool_schema
from pricing import Usage, count
from protocol import invalid_constant, sse_data
from providers.base import Event, choice, mapping

FINISH = {
    "STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter",
    "RECITATION": "content_filter", "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter", "SPII": "content_filter", "OTHER": "stop",
}


def request_for(model, body, output, settings):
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
    return url, headers, payload


def usage_from(raw, finished=False):
    if not raw:
        return None
    output = count(raw.get("candidatesTokenCount"))
    reasoning = count(raw.get("thoughtsTokenCount"))
    input_tokens = count(raw.get("promptTokenCount"))
    total = count(raw.get("totalTokenCount"))
    if output is None and finished and input_tokens is not None and total == input_tokens + (reasoning or 0):
        output = 0
    return Usage(input_tokens, output + (reasoning or 0) if output is not None else None,
                 count(raw.get("cachedContentTokenCount")), reasoning, total)


def translate(data, key):
    if data.get("error"):
        raise ValueError("Gemini provider error")
    choices = []
    calls = []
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
        choices.append(choice(key, message, FINISH.get(item.get("finishReason"))))
    if not choices and mapping(data.get("promptFeedback")).get("blockReason"):
        choices.append(choice(key, {"role": "assistant", "content": ""}, "content_filter"))
    finished = any(item["finish_reason"] for item in choices)
    return Event({"id": data.get("responseId"), "model": data.get("modelVersion"), "choices": choices},
                 usage_from(mapping(data.get("usageMetadata")), finished), key == "message", tool_calls=calls)


def complete(data, _):
    return translate(data, "message")


async def stream(response, _):
    finished = False
    async for raw in sse_data(response):
        if raw == "[DONE]":
            break
        event = translate(json.loads(raw, parse_constant=invalid_constant), "delta")
        finished |= any(item["finish_reason"] for item in event.payload["choices"])
        yield event
    if finished:
        yield Event(terminal=True)
