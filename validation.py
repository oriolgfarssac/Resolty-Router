import base64
import binascii
import re
from decimal import Decimal, InvalidOperation

from config import MODEL_ID, money
from artifact_tools import TOOLS
from protocol import GatewayError, read_json
from research import MAX_SEARCH_CALLS, PUBLIC_QUERY_BYTES, SEARCH_ARTIFACTS, SEARCH_MAX_OUTPUT

IMAGE = re.compile(r"^data:image/(?:jpeg|png|gif|webp);base64,([A-Za-z0-9+/=]+)$")
PDF = re.compile(r"^data:application/pdf;base64,([A-Za-z0-9+/=]+)$")
IDEMPOTENCY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
ROLE = {"system", "developer", "assistant", "user"}
FIELDS = {"model", "messages", "stream", "max_tokens", "max_completion_tokens", "temperature",
          "top_p", "usage", "stream_options", "n", "transforms", "plugins", "artifact_tool", "web_search", "max_search_calls", "research_mode"}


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
    if data.get("transforms", []) != []:
        raise invalid("This gateway accepts an empty transforms list only.")
    plugins = data.get("plugins", [])
    if not isinstance(plugins, list) or any(
        plugin not in [{"id": "web", "enabled": False}, {"id": "context-compression", "enabled": False}]
        for plugin in plugins
    ):
        raise invalid("The gateway supports explicitly disabled web and context-compression plugins only.")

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
    if "artifact_tool" in data:
        tool = data["artifact_tool"]
        if not isinstance(tool, str) or tool not in TOOLS or not stream:
            raise invalid("Select one supported artifact tool with streaming enabled.")
        body["artifact_tool"] = tool
    if "web_search" in data:
        if (data["web_search"] is not True or not stream or len(messages) != 1 or messages[0]["role"] != "user"
                or not isinstance(messages[0]["content"], str)
                or len(messages[0]["content"].encode("utf-8")) > PUBLIC_QUERY_BYTES
                or not 16 <= output <= SEARCH_MAX_OUTPUT or set(data) & {"temperature", "top_p"}):
            raise invalid("Web research needs streaming, one public text request, default sampling, and a bounded output limit.")
        if "artifact_tool" in body and body["artifact_tool"] not in SEARCH_ARTIFACTS:
            raise GatewayError(422, "search_artifact_unsupported", "Research artifacts support PDF, Word, PowerPoint and Excel.")
        body["web_search"] = True
    if "research_mode" in data:
        if data["research_mode"] != "shared" or not body.get("web_search") or "artifact_tool" in body:
            raise invalid("Shared web research supports public text replies only.")
        body["research_mode"] = "shared"
    if "max_search_calls" in data:
        calls = data["max_search_calls"]
        if not body.get("web_search") or body.get("research_mode") == "shared" or type(calls) is not int or not 1 <= calls <= MAX_SEARCH_CALLS:
            raise invalid("Max search calls must be within the Router web research limit.")
        if "artifact_tool" in body and calls != 1:
            raise invalid("Research artifacts support one search call.")
        body["max_search_calls"] = calls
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
            if not isinstance(file, dict) or set(file) != {"filename", "file_data"}:
                raise invalid("Invalid document part.")
            name, data = file["filename"], file["file_data"]
            validate_text(name)
            if not name.strip() or name in {".", ".."} or len(name) > 180 or re.search(r"[\x00-\x1f\x7f/\\]", name):
                raise invalid("Provide a PDF filename without a path.")
            if not decode_attachment(data, PDF, "PDF document").startswith(b"%PDF-"):
                raise invalid("Invalid PDF document.")
            media.add("pdf")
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
