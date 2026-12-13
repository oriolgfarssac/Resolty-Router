from dataclasses import dataclass
from typing import Any

from pricing import Usage


@dataclass
class Event:
    payload: dict[str, Any] | None = None
    usage: Usage | None = None
    terminal: bool = False
    tool_calls: list[tuple[str, str]] | None = None
    usage_final: bool = False
    # Native web search: {"searching": bool, "sources": [(url, title, published)],
    # "citations": [(url, title, start, end)], "suggestions": html}, in reply-text code points.
    search: dict[str, Any] | None = None


def mapping(value):
    return value if isinstance(value, dict) else {}


def choice(content_key, content, finish=None):
    return {"index": 0, content_key: content, "finish_reason": finish}
