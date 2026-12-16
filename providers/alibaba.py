"""Alibaba Cloud Model Studio: Chat Completions, or the Responses API when a reply may search the web.

Without search a request uses the OpenAI-compatible Chat Completions adapter. With search it goes to the
workspace's Responses endpoint with Model Studio's native `web_search` and `web_extractor` tools, which
the model uses when it decides to; the OpenAI Responses parser reads the stream, and the search sources
come from `web_search_call.action.sources`. Model Studio offers no per-reply search limit, so a reply
that searches more often than its quote allows, or bills more input, is reconciled instead of charged.
"""

from providers import openai_compatible, openai_responses

bound_input = openai_compatible.bound_input

# Thinking depth for search replies. The Responses API has no documented thinking budget, so the depth
# keeps reasoning within the reserved thinking bound (Qwen 3.8 "medium" is a 16,384-token budget).
EFFORT = {"qwen3.8": "medium", "kimi": "high", "deepseek": "high"}


def effort(model):
    for prefix, value in EFFORT.items():
        if model.native.startswith(prefix):
            return value
    return None


def input_part(part):
    if part["type"] == "text":
        return {"type": "input_text", "text": part["text"]}
    image = part["image_url"]
    return {"type": "input_image", "image_url": image["url"]}


def responses_input(messages):
    converted = []
    for message in map(openai_compatible.inline_text_files, messages):
        content = message["content"]
        if isinstance(content, list):
            content = [input_part(part) for part in content]
        converted.append({"role": message["role"], "content": content})
    return converted


def request_for(model, body, output, settings, searches=0, files=False):
    url, headers, payload = openai_compatible.request_for(model, body, output, settings)
    if not searches:
        return url, headers, payload
    url = url.removesuffix("/chat/completions") + "/responses"
    payload = {
        "model": model.native,
        "input": responses_input(body["messages"]),
        "stream": body["stream"],
        # Stateless: Model Studio keeps no response to continue from.
        "store": False,
        # Reasoning plus the answer, like max_completion_tokens.
        "max_output_tokens": output + model.thinking_bound,
        # The web extractor reads pages the search found; Model Studio runs it only with thinking on.
        "enable_thinking": True,
        "tools": [{"type": "web_search"}, {"type": "web_extractor"}],
        "tool_choice": "auto",
    }
    if level := effort(model):
        payload["reasoning"] = {"effort": level}
    return url, headers, payload


def responses(data):
    return isinstance(data, dict) and (data.get("object") == "response" or "output" in data)


def complete(data, model):
    if responses(data):
        return openai_responses.complete(data, model)
    return openai_compatible.complete(data, model)


async def stream(response, model):
    parser = openai_responses if response.request.url.path.endswith("/responses") else openai_compatible
    async for event in parser.stream(response, model):
        yield event
