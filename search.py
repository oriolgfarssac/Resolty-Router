"""Provider-native web search: task-sized allowances and public citation evidence.

Each provider runs its own search tool. The Router decides how many searches a reply may run from what the
request needs (never from the wallet alone, and never because a model merely can search), bounds the fees and
the extra input they bill, and normalizes the sources the provider returns.
"""

import hashlib
import re
from urllib.parse import urlsplit

# A provider's server-side search loop pauses or stops after this many searches in one reply
# (Anthropic documents 10 sampling iterations before pause_turn).
MAX_SEARCHES = 10
# Searches a reply that needs the web may run; research that asks for breadth may run more when the budget covers it.
DEFAULT_SEARCHES = 3
DEEP_SEARCHES = 6
# Providers whose request caps the searches it runs (Anthropic max_uses, OpenAI max_tool_calls). The others
# (Gemini grounding, DeepSeek and Alibaba search) take no limit, so their exposure assumes MAX_SEARCHES.
CAPPED = {"openai", "anthropic"}
# How the caller describes the reply's need: Auto passes its requirement, manual chats ask the Router to detect it.
MODES = {"none", "detect", "optional", "required", "deep"}
# Search results are billed as input tokens. This is the reserved size of one result set,
# re-read by every later step of the provider's search loop.
RESULT_TOKENS = {"openai": 16_000, "anthropic": 32_000, "google": 8_000, "deepseek": 32_000, "alibaba": 32_000}
# Search tool definitions and provider instructions added to the counted prompt.
TOOL_TOKENS = 2_000
# Gemini grounds in one generation pass; the other providers loop model steps between searches.
SINGLE_PASS = {"google"}
MAX_CITATIONS = 40
MAX_SUGGESTIONS_BYTES = 65_536


def supported(model):
    return "search" in model.capabilities and model.tier == "paid"


def input_bound(model, tokens, output, searches, code_steps=0, code_tokens=0):
    """The most input the provider can bill for a reply using `searches` searches and `code_steps` code steps."""
    if not searches and not code_steps:
        return tokens
    prompt = tokens + TOOL_TOKENS
    if model.provider in SINGLE_PASS:
        return min(model.context, prompt + searches * RESULT_TOKENS[model.provider])
    # Each later step re-reads the prompt, earlier results and earlier output. Larger results come first.
    results = [RESULT_TOKENS[model.provider]] * searches + [code_tokens] * code_steps
    generated = output + model.thinking_bound
    bound, seen = min(model.context, prompt), 0
    for result in results:
        seen += result
        bound += min(model.context, prompt + seen + generated)
    return bound


RECENT = re.compile(
    r"\b(?:latest|recent(?:ly)?|current(?:ly)?|this\s+(?:week|month|year)|right\s+now|breaking|up[- ]to[- ]date|"
    r"(?:will\s+it|is\s+it\s+going\s+to)\s+(?:rain|snow)|ultim[oa]s?|recientes?|actual(?:es|ment|mente)?|esta\s+semana|"
    r"aquesta\s+setmana|darrer(?:s|es)?|novetats|novedades|202[5-9])\b")
DEEP = re.compile(
    r"\b(?:research|investiga(?:r|cion|cio)?|in[- ]depth|thorough(?:ly)?|comprehensive|exhaustiv[oae]|a\s+fondo|"
    r"a\s+fons|market\s+(?:research|analysis)|estudio\s+de\s+mercado|compare\s+(?:sources|prices|providers|options)|"
    r"compara(?:r)?\s+(?:fuentes|precios|proveedores|opciones)|with\s+sources|con\s+fuentes|amb\s+fonts|cite\s+sources)\b")


def prompt_text(body):
    """The latest user message's text, which the need detectors read."""
    for message in reversed(body.get("messages") or []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    return ""


def wanted(mode, text):
    """Searches the reply needs: none unless it asks for the web, live data or recent facts, or Auto requires search."""
    from auto import features  # Deterministic regular expressions only; no classifier weights.

    if mode == "none":
        return 0
    folded = features.fold(text[:features.REQUEST_WINDOW * 2])
    deep = mode == "deep" or bool(DEEP.search(folded))
    # Asking for research with sources is itself a request for the web.
    if mode == "detect" and not (deep or features.search_request(text) or RECENT.search(folded)):
        return 0
    return DEEP_SEARCHES if deep else DEFAULT_SEARCHES


def allowance(model, price, available, wanted):
    """The searches to quote: the wanted count (or fewer) whose exposure `price(searches)` fits the budget.

    A provider that cannot cap its searches gets its full possible exposure or none, so its bound always holds.
    """
    if not wanted or available is None or not supported(model):
        return 0
    if model.provider not in CAPPED:
        return MAX_SEARCHES if price(MAX_SEARCHES)[0] <= available else 0
    for count in range(min(wanted, MAX_SEARCHES), 0, -1):
        if price(count)[0] <= available:
            return count
    return 0


def public_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or re.search(r"[\\\s\x00-\x1f\x7f]", value):
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").rstrip(".")
        if (parts.scheme not in {"https", "http"} or parts.username is not None or parts.password is not None
                or not re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z][a-zA-Z0-9-]+", host)
                or host.endswith((".localhost", ".local", ".internal", ".invalid", ".test"))):
            return None
        parts.port  # Raises ValueError for an invalid port.
    except ValueError:
        return None
    return value


def clean_text(value, limit=300):
    return re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()[:limit] or None if isinstance(value, str) else None


class Evidence:
    """Accumulates one reply's search progress and sources in reply-text code points."""

    def __init__(self):
        self.searching = False
        self.sources = {}
        self.cited = {}
        self.suggestions = None

    def source(self, url, title=None, published=None):
        url = public_url(url)
        if not url or (url not in self.sources and len(self.sources) >= 200):
            return None
        published = published[:10] if isinstance(published, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", published[:10]) else None
        known_title, known_date = self.sources.get(url, (None, None))
        # A later mention may carry the title or date the first one lacked.
        self.sources[url] = (known_title or clean_text(title), known_date or published)
        return url

    def cite(self, url, title=None, start=None, end=None):
        url = self.source(url, title)
        if not url or url in self.cited or len(self.cited) >= MAX_CITATIONS:
            return
        location = ({"start": start, "end": end} if isinstance(start, int) and isinstance(end, int)
                    and 0 <= start < end else None)
        self.cited[url] = location

    def suggest(self, html):
        if isinstance(html, str) and 0 < len(html.encode()) <= MAX_SUGGESTIONS_BYTES:
            self.suggestions = html

    def public(self, finished=False):
        if not finished:
            return {"status": "searching", "citations": []} if self.searching else None
        if not self.searching and not self.sources:
            return None
        # Cited sources first in citation order, then retrieved sources the reply did not cite.
        urls = list(self.cited) or list(self.sources)[:MAX_CITATIONS]
        citations = []
        for url in urls:
            title, published = self.sources.get(url, (None, None))
            location = self.cited.get(url)
            citations.append({"id": hashlib.sha256(url.encode()).hexdigest()[:20], "url": url, "title": title,
                              "published_date": published, **({"location": location} if location else {})})
        evidence = {"status": "verified" if citations else "unverified", "citations": citations}
        if self.suggestions:
            evidence["search_suggestions"] = self.suggestions
        return evidence


def byte_to_point(text, offset):
    """Convert a UTF-8 byte offset in `text` to a code-point offset, or None when out of range."""
    encoded = text.encode()
    if not isinstance(offset, int) or not 0 <= offset <= len(encoded):
        return None
    return len(encoded[:offset].decode(errors="ignore"))
