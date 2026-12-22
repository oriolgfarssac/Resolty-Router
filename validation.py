import base64
import binascii
import re
from decimal import Decimal, InvalidOperation

import attachments
from config import MODEL_ID, money
from protocol import GatewayError, read_json

IMAGE = re.compile(r"^data:image/(?:jpeg|png|gif|webp);base64,([A-Za-z0-9+/=]+)$")
# PDF, Office and text documents; attachments.KINDS decides which types are accepted.
DOCUMENT = re.compile(r"^data:([a-z0-9.+/-]+);base64,([A-Za-z0-9+/=]+)$")
IDEMPOTENCY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
ROLE = {"system", "developer", "assistant", "user"}
FIELDS = {"model", "messages", "stream", "max_tokens", "max_completion_tokens", "temperature",
          "top_p", "usage", "stream_options", "n", "image_generation", "prompt_cache", "reasoning_effort"}
# Resolty's thinking scale (auto/taxonomy.py EFFORTS). Each model maps it to its provider's documented values.
EFFORTS = {"minimal", "low", "medium", "high"}


def invalid(message):
    return GatewayError(400, "invalid_request", message)


async def body_from(request, limit, fields=FIELDS):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise GatewayError(413, "body_too_large", "Request body exceeds the gateway limit.")
        body.extend(chunk)
    try:
        data = read_json(body)
    except (ValueError, RecursionError):
        raise invalid("Expected a JSON object.") from None
    if not isinstance(data, dict) or data.keys() - fields:
        raise invalid("The request includes unsupported parameters.")
    return data


def parse_budget(value):
    if value is None:
        return None
    if len(value) > 64:
        raise invalid("X-Resolty-Budget-USD must be a decimal amount.")
    try:
        return money(value)
    except (InvalidOperation, ValueError):
        raise invalid("X-Resolty-Budget-USD must be a non-negative decimal amount.") from None


def validate(data):
    model_id = data.get("model")
    if not isinstance(model_id, str) or len(model_id) > 160 or not MODEL_ID.fullmatch(model_id):
        raise invalid("A valid model identifier is required.")
    stream = data.get("stream", False)
    if type(stream) is not bool or type(data.get("n", 1)) is not int or data.get("n", 1) != 1:
        raise invalid("stream must be a boolean and n must be 1.")
    if "max_tokens" in data and "max_completion_tokens" in data:
        raise invalid("Send one maximum output token field.")
    output = data.get("max_completion_tokens", data.get("max_tokens", 1024))
    if type(output) is not int or not 1 <= output <= 1_000_000:
        raise invalid("Maximum output tokens must be a positive integer.")
    for key, field in (("usage", "include"), ("stream_options", "include_usage")):
        if key in data and (
            not isinstance(data[key], dict) or data[key].keys() - {field}
            or type(data[key].get(field)) is not bool
        ):
            raise invalid("Invalid usage options.")
    if "stream_options" in data and not stream:
        raise invalid("stream_options requires streaming.")
    messages = data.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 256:
        raise invalid("Provide between 1 and 256 messages.")
    user_message = False
    conversation_started = False
    media = set()
    for message in messages:
        if not isinstance(message, dict) or set(message) != {"role", "content"}:
            raise invalid("Each message must contain role and content.")
        role, content = message["role"], message["content"]
        if not isinstance(role, str) or role not in ROLE:
            raise invalid("Unsupported message role.")
        if role in {"system", "developer"}:
            if conversation_started or not isinstance(content, str):
                raise invalid("System and developer messages must be text and precede the conversation.")
            validate_text(content)
            continue
        if not conversation_started and role != "user":
            raise invalid("The conversation must begin with a user message.")
        conversation_started = True
        user_message |= role == "user"
        media.update(validate_content(content, role))
    if not user_message:
        raise invalid("A user message is required.")

    body = {"messages": messages, "stream": stream}
    if "image_generation" in data:
        # The user turned on image creation for this message; the quote reserves the images.
        if data["image_generation"] is not True:
            raise invalid("image_generation must be true when sent.")
        body["image_generation"] = True
    if "prompt_cache" in data:
        # The App expects the conversation to continue soon: providers that cache on request keep the prefix.
        if data["prompt_cache"] is not True:
            raise invalid("prompt_cache must be true when sent.")
        body["prompt_cache"] = True
    if "reasoning_effort" in data:
        # How much the reply thinks (Auto sets it from the request's difficulty). A model without documented effort
        # control keeps its default; the quote's output ceiling never depends on it.
        if data["reasoning_effort"] not in EFFORTS:
            raise invalid("reasoning_effort must be minimal, low, medium or high.")
        body["effort"] = data["reasoning_effort"]
    for key, maximum in (("temperature", 2), ("top_p", 1)):
        if key in data:
            value = data[key]
            if type(value) not in {int, Decimal} or not 0 <= value <= maximum or (key == "top_p" and value == 0):
                raise invalid(f"Invalid {key}.")
            body[key] = float(value)
    return model_id, body, output, media


def validate_text(value):
    if not isinstance(value, str):
        raise invalid("Text content must be a string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid("Text content must contain valid Unicode.") from None


def validate_content(content, role):
    if isinstance(content, str):
        validate_text(content)
        return set()
    if not isinstance(content, list) or not 1 <= len(content) <= 32:
        raise invalid("Message content must be text or an array of supported parts.")
    media = set()
    for part in content:
        if not isinstance(part, dict):
            raise invalid("Invalid content part.")
        if part.get("type") == "text" and set(part) == {"type", "text"}:
            validate_text(part["text"])
            continue
        if role != "user":
            raise invalid("Unsupported content part.")
        if part.get("type") == "file" and set(part) == {"type", "file"}:
            file = part["file"]
            linked = isinstance(file, dict) and set(file) == {"filename", "file_url", "mime_type"}
            if not linked and (not isinstance(file, dict) or set(file) != {"filename", "file_data"}):
                raise invalid("Invalid document part.")
            name = file["filename"]
            validate_text(name)
            if not name.strip() or name in {".", ".."} or len(name) > 180 or re.search(r"[\x00-\x1f\x7f/\\]", name):
                raise invalid("Provide a filename without a path.")
            if linked:
                # A signed Storage link; attachments.materialize downloads and checks it before inference.
                if not isinstance(file["file_url"], str) or attachments.kind(file["mime_type"]) is None:
                    raise invalid("Unsupported attachment type.")
                media.add(attachments.kind(file["mime_type"]))
                continue
            match = DOCUMENT.fullmatch(file["file_data"]) if isinstance(file["file_data"], str) else None
            mime = match[1] if match else None
            if mime is None or attachments.kind(mime) in {None, "image"}:
                raise invalid("Use an inline base64 PDF, Office or text document.")
            try:
                data = base64.b64decode(match[2], validate=True)
            except (binascii.Error, ValueError):
                raise invalid("Use an inline base64 PDF, Office or text document.") from None
            if len(data) > attachments.MAX_FILE_BYTES or not attachments.matches(mime, data):
                raise invalid("Invalid document.")
            media.add(attachments.kind(mime))
            continue
        if part.get("type") != "image_url" or set(part) != {"type", "image_url"}:
            raise invalid("Unsupported content part.")
        image = part.get("image_url")
        if not isinstance(image, dict) or set(image) - {"url", "detail"} or image.get("detail", "auto") not in (
            "auto", "low", "high"
        ):
            raise invalid("Invalid image part.")
        decode_attachment(image.get("url"), IMAGE, "JPEG, PNG, GIF or WebP image")
        media.add("image")
    return media


def decode_attachment(value, pattern, description):
    match = pattern.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise invalid(f"Use an inline base64 {description}.")
    try:
        return base64.b64decode(match[1], validate=True)
    except binascii.Error:
        raise invalid(f"Invalid base64 {description}.") from None
