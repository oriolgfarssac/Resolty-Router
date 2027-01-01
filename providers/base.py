from dataclasses import dataclass
from typing import Any

from pricing import Usage


@dataclass
class Event:
    payload: dict[str, Any] | None = None
    usage: Usage | None = None
    terminal: bool = False
    usage_final: bool = False
    # Native web search: {"searching": bool, "sources": [(url, title, published)],
    # "citations": [(url, title, start, end)], "suggestions": html}, in reply-text code points.
    search: dict[str, Any] | None = None
    # Files the model created in the provider sandbox: [{"file_id", "container_id"?, "filename"?}].
    files: list[dict[str, Any]] | None = None
    # Provider sandbox sessions used in this reply, discarded after the files are copied.
    containers: list[str] | None = None
    # A turn the provider paused mid tool loop (Anthropic pause_turn): {"content": [blocks], "container": id | None}.
    # Sending the content back as the assistant message resumes the same turn.
    paused: dict[str, Any] | None = None
    # What the model is doing before or between text: {"state": "thinking"}, {"state": "creating_image"} or
    # {"state": "creating_file", "format": "pptx" | None}, from the provider's own stream events.
    activity: dict[str, Any] | None = None
    # Finished images from the provider's image tool: [(call id, base64 data, format)].
    images: list[tuple[Any, Any, Any]] | None = None
    # Finished sandbox code cells, in order: kept with the 3D models they write (generated_files.model_source).
    code: list[str] | None = None


def mapping(value):
    return value if isinstance(value, dict) else {}


def choice(content_key, content, finish=None):
    return {"index": 0, content_key: content, "finish_reason": finish}
