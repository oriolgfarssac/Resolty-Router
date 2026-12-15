import json
import re

import httpx

import generated_images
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
    "IMAGE_PROHIBITED_CONTENT": "content_filter", "IMAGE_RECITATION": "content_filter", "NO_IMAGE": "stop",
}


PROJECT = re.compile(r"<project_instructions>\n(.*?)\n</project_instructions>", re.S)


def project_instructions(system_texts):
    """The instructions of the project the conversation belongs to, from the App's system message."""
    for text in system_texts:
        found = PROJECT.search(text)
        if found and found.group(1).strip():
            return found.group(1).strip()[:8000]
    return None


def request_for(model, body, output, settings, searches=0, files=False, images=0):
    # Image mode: Google's image model writes the reply, with text and up to `images` images.
    native = generated_images.GOOGLE_MODEL if images else model.native
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{native}"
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
                    mime = media[5:].split(";")[0]
                    # generateContent documents text/plain and text/csv inline data; TSV is plain text to it.
                    parts.append({"inlineData": {"mimeType": "text/plain" if mime == "text/tab-separated-values" else mime,
                                                 "data": data}})
        payload["contents"].append({"role": "model" if role == "assistant" else "user", "parts": parts})
    if images:
        # The image model gets the documented minimum: the latest user message with its text and images, and
        # text plus image output. Earlier turns (other models' replies, PDFs) and system text are left out.
        latest = next((turn for turn in reversed(payload["contents"]) if turn["role"] == "user"), {"parts": []})
        parts = [part for part in latest["parts"]
                 if "text" in part or str(part["inlineData"]["mimeType"]).startswith("image/")]
        # Google does not list system instructions for its image model, so a project's instructions (and
        # only those) go first in the user's own message, as text, which the model documents as input.
        rules = project_instructions(part["text"] for part in system)
        if rules:
            parts = [{"text": "Project instructions:\n" + rules}, *parts]
        return url, headers, {"contents": [{"role": "user", "parts": parts}],
                              "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    if system:
        payload["systemInstruction"] = {"parts": system}
    payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "low", "includeThoughts": True}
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


def image_usage_from(raw, images):
    """Usage of a reply from Google's image model, billed only at its rates.

    Image tokens come from `candidatesTokensDetails` (modality IMAGE). When the reply has images but the
    details report no image tokens, or more tokens than the candidates, the usage is marked incomplete
    rather than priced by guess.
    """
    prompt = count(raw.get("promptTokenCount"))
    candidates = count(raw.get("candidatesTokenCount")) or 0
    thoughts = count(raw.get("thoughtsTokenCount")) or 0
    details = [mapping(item) for item in raw.get("candidatesTokensDetails") or []]
    counts = [count(item.get("tokenCount")) for item in details]
    image_tokens = sum(n for item, n in zip(details, counts) if item.get("modality") == "IMAGE" and n)
    # The details may list only the image tokens: the rest of candidatesTokenCount is text, at the text rate.
    consistent = None not in counts and sum(counts) <= candidates
    missing = not consistent or (images > 0 and not image_tokens)
    output = candidates + thoughts
    return Usage(prompt, output, None, thoughts or None, count(raw.get("totalTokenCount")), missing_dimensions=missing,
                 images=images, image_text_input=prompt or 0, image_output=image_tokens,
                 image_text_output=output - image_tokens, image_only=True)


class ImageParts:
    """Images in a Google image reply. Streaming sends each image whole, in one chunk."""

    def __init__(self):
        self.count = 0

    def take(self, parts):
        found = []
        for part in parts:
            inline = mapping(part.get("inlineData"))
            # Thought images are drafts the model does not return as output and Google does not bill.
            if part.get("thought") or not str(inline.get("mimeType", "")).startswith("image/"):
                continue
            self.count += 1
            found.append((f"google-image-{self.count}", inline.get("data"), inline.get("mimeType")))
        return found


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


def translate(data, key, grounding=None, images=None):
    if data.get("error"):
        raise ValueError("Gemini provider error")
    choices = []
    search = None
    found = []
    for item in data.get("candidates", []):
        parts = mapping(item.get("content")).get("parts", [])
        if images is not None:
            found += images.take(parts)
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
    raw = mapping(data.get("usageMetadata"))
    usage = (image_usage_from(raw, images.count) if raw else None) if images is not None else usage_from(raw, finished)
    if usage and grounding is not None:
        # Google bills each search query the model runs; the response reports its queries.
        usage.searches = len(grounding.queries)
    return Event({"id": data.get("responseId"), "model": data.get("modelVersion"), "choices": choices},
                 usage, key == "message", usage_final=finished, search=search, images=found or None)


def complete(data, _, images=False):
    grounding = Grounding()
    event = translate(data, "message", grounding, ImageParts() if images else None)
    event.search = grounding.evidence()
    return event


async def stream(response, _, images=False):
    finished = False
    grounding = Grounding()
    parts = ImageParts() if images else None
    if images:
        yield Event(activity={"state": "creating_image"})
    async for raw in sse_data(response):
        if raw == "[DONE]":
            break
        event = translate(json.loads(raw, parse_constant=invalid_constant), "delta", grounding, parts)
        finished |= any(item["finish_reason"] for item in event.payload["choices"])
        yield event
    if finished:
        yield Event(terminal=True, search=grounding.evidence())
