"""Which model, family or maker the user asks to answer, read from the opening of their own message.

Every name comes from the registry: display names ("Claude Sonnet 5.5"), registry IDs ("gpt-6.2-sol"), product
lines ("Sonnet"), families ("Gemini", "GPT") and makers ("Google", "Mistral"). A name is a request when the user
asks for it ("use Gemini", "ask Claude", "con Mistral", "amb GPT", "Claude: …", "@gemini") and a topic when they
talk about it ("Gemini vs Claude", "what is Mistral?", "the Gemini API", "Google Sheets"). A name with neither
reading, or two different requests, is left `unsure` so the LLM classifier can decide.

Only the first paragraph of the user's message is read, so a request inside pasted text, or inside an attached
file (which the Router never receives), can't steer routing.
"""
import re
from dataclasses import dataclass, field

from auto.features import fold

OPENING_CHARS = 240
MAX_NAME_TOKENS = 5
TOKEN = re.compile(r"@?[a-z0-9]+(?:\.[0-9]+)*")

# Words that ask for a model, as token sequences, in English, Spanish, Catalan and French.
REQUEST_CUES = [tuple(cue.split()) for cue in (
    "use", "using", "with", "ask", "try", "via", "through", "switch to", "change to", "answer with", "reply with",
    "respond with", "let", "want", "prefer", "run this on", "run it on", "send this to", "send it to",
    "usa", "use", "utiliza", "utilizando", "usando", "con", "pregunta a", "preguntale a", "que responda", "quiero",
    "prefiero", "cambia a", "pasa a", "manda a", "envia a",
    "amb", "fes servir", "utilitza", "fent servir", "respon amb", "pregunta-li a", "que respongui", "vull", "canvia a",
    "utilise", "avec", "demande a",
)]
# Words between a cue and the name that keep the request: "use a Gemini model", "usa el modelo de Mistral".
FILLERS = {"a", "an", "the", "some", "any", "one", "un", "una", "el", "la", "els", "les", "lo", "le", "l", "de", "del",
           "model", "modelo", "model", "modele", "of", "only", "just", "solo", "nomes", "please", "por", "favor", "your"}
# Words that make a name the subject of the message rather than the model asked to answer it.
TOPIC_BEFORE = {"vs", "versus", "compare", "comparing", "compared", "comparison", "compara", "comparar", "comparacion",
                "comparacio", "than", "about", "sobre", "between", "entre", "is", "es", "are", "son", "of",
                "difference", "diferencia", "better", "mejor", "millor", "worse", "peor", "pitjor", "made",
                "who", "quien", "qui", "whats", "what"}
TOPIC_AFTER = {"vs", "versus", "api", "apis", "sdk", "docs", "doc", "sheets", "slides", "drive", "maps", "cloud", "code",
               "app", "apps", "pricing", "prices", "price", "precio", "preu", "studio", "console", "account", "key",
               "keys", "billing", "card", "tokenizer", "plugin", "extension", "search", "workspace", "forms",
               "translate", "calendar", "analytics", "ads", "fonts", "news", "stock", "shares", "acciones",
               "than", "compared"}
GREETINGS = {"hey", "hi", "hello", "hola", "ok", "okay", "bon", "dia", "buenas", "please", "por", "favor"}
# Everyday names for a maker's models that its display names do not contain.
COLLOQUIAL = {"chatgpt": "openai", "openai": "openai", "bard": "google"}


@dataclass(frozen=True)
class Name:
    tokens: tuple
    models: frozenset
    model: str | None  # set when the name is one exact model
    label: str
    # A product line on its own ("Haiku", "Sonnet", "Opus") is often an ordinary word ("write a haiku"): it is
    # a request only when asked for, and otherwise ignored rather than unclear.
    word: bool = False


@dataclass
class Intent:
    requested: dict | None = None
    # A name was mentioned whose reading is unclear, or two different models were requested.
    unsure: bool = False
    asked: str | None = None  # the name as the user wrote it, for the reply's explanation
    mentions: list = field(default_factory=list)


def tokens(text):
    return [(match.group().lstrip("@"), match.start(), match.end(), match.group().startswith("@"))
            for match in TOKEN.finditer(text)]


def names(models):
    """Every registry name a user might write, as token sequences, each with the models it stands for."""
    table = {}

    def add(phrase, ids, model=None, label=None, word=False):
        key = tuple(token for token, *_ in tokens(fold(phrase).replace("-", " ")))
        if not key or (len(key) == 1 and len(key[0]) < 3):
            return
        current = table.get(key)
        if current is None:
            table[key] = Name(key, frozenset(ids), model, label or phrase, word)
        elif current.model != model or model is None:
            # Two models share this name: it stands for all of them, as a family.
            table[key] = Name(key, current.models | frozenset(ids), None, current.label, current.word and word)

    makers = {}
    for model in models:
        add(model.name, {model.id}, model.id, model.name)
        add(model.id.split("/", 1)[1], {model.id}, model.id, model.name)
        words = fold(model.name).replace("-", " ").split()
        family = words[0].rstrip("0123456789.")
        add(family, {model.id}, label=family.capitalize())
        # Product lines named without their maker: "Sonnet 5.5", "Sonnet", "Opus".
        if len(words) >= 2 and words[1].isalpha() and len(words[1]) >= 3:
            if len(words) > 2:
                add(" ".join(words[1:]), {model.id}, model.id, model.name)
            add(words[1], {model.id}, label=words[1].capitalize(), word=True)
        maker = fold(model.model_creator).replace("-", "")
        makers.setdefault(maker, set()).add(model.id)
        if maker.endswith("ai") and len(maker) > 5:
            makers.setdefault(maker[:-2], set()).add(model.id)
    for maker, ids in makers.items():
        add(maker, ids, label=maker.capitalize())
    for word, maker in COLLOQUIAL.items():
        if maker in makers:
            add(word, makers[maker], label=word.capitalize())
    return table


def opening(text):
    first = re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]
    return fold(first[:OPENING_CHARS]).replace("’", "'").replace("'", "")


def find(words, table):
    """Non-overlapping names in the token list, longest first at each position."""
    found, index = [], 0
    while index < len(words):
        for size in range(min(MAX_NAME_TOKENS, len(words) - index), 0, -1):
            key = tuple(word for word, *_ in words[index:index + size])
            if key in table:
                found.append((index, index + size, table[key]))
                index += size
                break
        else:
            index += 1
    return found


def reading(words, start, end, text):
    """'request', 'topic' or None for the name at words[start:end]."""
    # The next word counts only when nothing separates it: in "use Gemini, is it…" the comma ends the name.
    after = words[end][0] if end < len(words) and not text[words[end - 1][2]:words[end][1]].strip() else None
    before = [word for word, *_ in words[max(0, start - 4):start]]
    # Talking about a name: "Gemini vs Claude", "the Gemini API", "what is Mistral", "better than GPT".
    if after in TOPIC_AFTER or (before and before[-1] in TOPIC_BEFORE):
        return "topic"
    if words[start][3]:  # "@gemini"
        return "request"
    # Addressing a model at the start: "Claude: review this", "Gemini, what's…".
    lead = [word for word, *_ in words[:start]]
    if all(word in GREETINGS for word in lead) and re.match(r"\s*[:,]", text[words[end - 1][2]:]):
        return "request"
    # A cue just before the name, with only fillers between: "use a Gemini model", "con el modelo de Mistral".
    position = start
    while position > 0 and words[position - 1][0] in FILLERS:
        position -= 1
    preceding = tuple(word for word, *_ in words[max(0, position - 3):position])
    if any(preceding[-len(cue):] == cue for cue in REQUEST_CUES if len(cue) <= len(preceding)):
        return "request"
    return None


def read(text, models):
    """The user's explicit request, if any, from the opening of their message."""
    table = names(models)
    head = opening(text)
    words = tokens(head)
    requests, unclear, intent = [], [], Intent()
    for start, end, name in find(words, table):
        kind = reading(words, start, end, head)
        if kind is None and name.word:
            continue
        intent.mentions.append({"name": name.label, "reading": kind or "unclear"})
        if kind == "request":
            requests.append(name)
        elif kind is None:
            unclear.append(name)
    intent.unsure = bool(unclear)
    if not requests:
        return intent
    # One model and its own family or maker ("Use Claude Sonnet 5.5, Claude's best") are one request. Any other
    # model named beside it, as a second request or an unclear mention ("use Gemini or Claude"), leaves the
    # choice to the LLM classifier.
    exact = [name for name in requests if name.model]
    chosen = exact[0] if exact else requests[0]
    related = lambda name: name.models >= chosen.models or chosen.models >= name.models
    if not all(related(name) for name in requests + unclear):
        intent.unsure = True
        return intent
    intent.unsure = False
    intent.asked = chosen.label
    intent.requested = ({"model": chosen.model} if chosen.model else
                        {"family": fold(chosen.label), "models": sorted(chosen.models)})
    return intent


def resolve(name, models):
    """A name the LLM classifier copied from the message, as a request, or None when it names no known model."""
    if not isinstance(name, str) or not name.strip():
        return None
    table = names(models)
    words = tokens(fold(name).replace("-", " "))
    found = find(words, table)
    if len(found) != 1:
        return None
    chosen = found[0][2]
    return ({"model": chosen.model} if chosen.model else
            {"family": fold(chosen.label), "models": sorted(chosen.models)}), chosen.label
