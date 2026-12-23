"""Resolty's own inference server: llama.cpp's OpenAI-compatible Chat Completions, text only.

The server sits behind a Cloudflare Tunnel that admits only requests carrying the Router's Access service token,
and llama.cpp checks its own API key as well. Only POST /v1/chat/completions, GET /v1/models and GET /props are used. The
model's thinking mode is turned off per request, so every output token is part of the visible answer.
"""
from protocol import GatewayError
from providers import openai_compatible

complete = openai_compatible.complete
stream = openai_compatible.stream


def text_only(message):
    content = message["content"]
    if isinstance(content, str):
        return message
    parts = [part.get("text") for part in content if isinstance(part, dict) and part.get("type") == "text"]
    if len(parts) != len(content):
        # The App never sends files to a text-only model; admission refuses them before this point.
        raise GatewayError(400, "capability_unsupported", "This model reads text only.", safe_release=True)
    return {"role": message["role"], "content": "\n\n".join(parts)}


def request_for(model, body, output, settings, searches=0, files=False):
    local = settings.local
    headers = {"Authorization": f"Bearer {settings.key_for(model)}", **local.access_headers}
    payload = {
        "model": model.native,
        "messages": [text_only(message) for message in body["messages"]],
        "stream": body["stream"],
        "max_tokens": output,
        # Qwen 3.5 thinks unless told not to; the deployment serves direct answers only.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    for key in ("temperature", "top_p"):
        if key in body:
            payload[key] = body[key]
    if body["stream"]:
        payload["stream_options"] = {"include_usage": True}
    return local.url + "/v1/chat/completions", headers, payload
