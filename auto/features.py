"""Deterministic request features: language, structure and hashed text n-grams.

Nothing here decides a route. These are classifier inputs, and parsing an explicit model request
(limited to the start of the user's own message) is a separate, narrow function.
"""
import re
import unicodedata
import zlib

BUCKETS = 1 << 18
HEAD_CHARS = 1_500
TAIL_CHARS = 500
REQUEST_WINDOW = 160

# Language identification only: frequent function words and orthography, scored per language.
LANGUAGE_WORDS = {
    "ca": set("amb els les per perquè què és aquest aquesta aquests fer fes molt també mes més però puc vull "
              "tinc cal això aquí ara dona dóna escriu redacta tradueix resumeix quin quina quins quines "
              "nosaltres vosaltres seu seva meu meva gràcies bon dia setmana dimarts dijous divendres dissabte "
              "si us plau ajuda'm fes-me explica'm digues-me empresa clients treballadors".split()),
    "es": set("con los las para porque qué es este esta estos hacer haz muy también pero puedo quiero tengo "
              "hay eso aquí ahora dame escribe redacta traduce resume cuál cuáles nosotros vosotros su mi "
              "gracias buenos días semana martes jueves viernes sábado por favor ayúdame hazme explícame "
              "dime empresa clientes trabajadores".split()),
    "en": set("the and with for is this these make do very also but can want have there that here now give "
              "write draft translate summarize which what how our your my thanks please help explain tell "
              "company customers employees week".split()),
}
ORTHOGRAPHY = {"ca": re.compile(r"l·l|\b(?:l|d|s|m|t|n)'[a-zàèéíòóú]|[àèò]|ç"), "es": re.compile(r"[ñ¿¡]|ción\b")}
# Catalan endings that English shares (any, many, company, fix, six, Netflix): they count only when the message
# already reads more Catalan than English.
WEAK_ORTHOGRAPHY = {"ca": re.compile(r"ny\b|ix\b")}
WORD = re.compile(r"[a-z0-9]+(?:['·-][a-z0-9]+)*")
CODE = re.compile(r"```|[{};]\s*$|\b(?:def|function|const|let|var|import|class|return|select|from|where|async|await)\b"
                  r"|=>|\(\)|\w+\.\w+\(", re.M)
TRACE = re.compile(r"Traceback|Error:|Exception|at \S+:\d+|line \d+|\w+Error\b|panic:|segfault")
MATH = re.compile(r"[∫∑√π≤≥≠]|\\frac|\^\d|\b\d+\s*[x×*/+-]\s*\d+\b|\bprove\b|demuestr|demostr", re.I)
NUMBER = re.compile(r"\d[\d.,]*\s*(?:€|%|k\b|m\b|eur|usd|£|\$)?", re.I)
URL = re.compile(r"https?://|www\.", re.I)


def fold(text):
    """Lowercase without accents, so typos and missing accents look alike."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


# A message made only of thanks or confirmation words needs no capability, whatever the previous turn was.
ACKNOWLEDGEMENT_WORDS = frozenset("""
thanks thank you thx ty ok okay k perfect great cool nice awesome got it understood works it now all good fine
sounds good done yes yep sure brilliant lovely cheers much so many a lot
gracias muchas mil vale perfecto genial entendido ya funciona funciona todo bien de acuerdo si claro listo guay
super estupendo hecho
gracies moltes merci d'acord dacord perfecte entesos entes ara ja funciona tot be fet molt
""".split())
WORDS_ONLY = re.compile(r"[^\w' ]+")


def acknowledgement(text):
    """A short thank-you or confirmation ("gràcies!! ara funciona", "ok perfect"), never a question."""
    folded = fold(text).strip()
    if not folded or "?" in folded or len(folded) > 80:
        return False
    words = WORDS_ONLY.sub(" ", folded).split()
    return 0 < len(words) <= 8 and all(word in ACKNOWLEDGEMENT_WORDS for word in words)


FILE_NOUN = (r"(?:power ?points?|pptx|slides?|slide ?decks?|decks?|presentations?|presentacion(?:es)?|presentacions?|"
             r"diapositiv(?:as|es|a)|excel|xlsx|spreadsheets?|hojas? de calculo|fulls? de calcul|word|docx|"
             r"documento word|document word|pdf|csv)")
FILE_VERB = (r"(?:create|make|generate|build|prepare|produce|export|put together|give me|send me|"
             r"crea(?:r|me)?|haz(?:me)?|hacer|genera(?:r|me)?|prepara(?:r|me)?|elabora(?:r|me)?|exporta(?:r|me)?|dame|"
             r"fes(?:-me| me)?|fer|prepara'?m|exporta'?m|dona'?m|elabora'?m)")
FILE_REQUEST = [
    re.compile(rf"(?:^|[\s,.;:!])(?:{FILE_VERB})\b(?:\s+\S+){{0,6}}?\s+(?:an?\s+|una?\s+|el\s+|la\s+|un\s+)?(?:\d+[- ]?)?{FILE_NOUN}\b"),
    re.compile(rf"\b(?:as|in|into|en|com a|en formato|en format|a)\s+(?:an?\s+|una?\s+|un\s+)?(?:{FILE_NOUN})(?:\s+file|\s+archivo|\s+fitxer)?\s*(?:[.!]|$)"),
    re.compile(r"\b\d+[- ]?(?:slides?|diapositiv(?:as|es))\b"),
]
FILE_QUESTION = re.compile(r"^(?:how|what|why|which|when|where|is|are|does|do|can i|como|que|por que|cual|com|per que|quin|quina)\b")


# The original file matters, not only its words: layout, visuals, tables, handwriting or the scan itself.
VISUAL_REQUEST = re.compile(
    r"\b(?:charts?|graphs?|graphics?|figures?|diagrams?|images?|pictures?|photos?|logos?|layout|design|formatting|"
    r"fonts?|colou?rs?|tables?|signatures?|signed|handwrit\w*|scan\w*|stamps?|screenshots?|slides? look|looks? like|"
    r"graficos?|graficas?|grafics?|figuras?|diagramas?|imagen(?:es)?|imatges?|fotos?|disseny|diseno|maquetacion|maquetacio|"
    r"tipografia|tablas?|taules?|firmas?|firmat|signatura|escanead\w*|escanejat\w*|sellos?|segells?|captura)\b")


def needs_original(text):
    """The request is about how the file looks (its charts, tables, layout or a scan), so its extracted text is not enough."""
    return bool(VISUAL_REQUEST.search(fold(text)))


# Greetings and small talk about the assistant itself, in English, Spanish and Catalan.
SMALL_TALK = re.compile(
    r"^(?:hi|hey|hello|hiya|good (?:morning|afternoon|evening|night)|hola|buenas(?: tardes| noches)?|buenos dias|"
    r"bon dia|bona tarda|bona nit|bones|ei|salut)\b"
    r"|\b(?:how are you|how's it going|what can you (?:do|help)|who are you|what are you|"
    r"que tal|como estas|que puedes hacer|en que (?:me )?puedes ayudar|quien eres|"
    r"com estas|com va|que pots fer|en que (?:em )?pots ajudar|qui ets)\b")
SMALL_TALK_CHARS = 80


def small_talk(text):
    """A greeting, a thank-you or a question about the assistant itself ("hi! what can you do?").

    Not "yo": in Spanish it opens ordinary sentences ("Yo quiero saber..."). A greeting can still open a real question
    ("Hi, what's the latest iPhone?"): callers that drop search check `search_hint` too."""
    folded = fold(text).strip().lstrip("¡¿ ")
    return acknowledgement(text) or (0 < len(folded) <= SMALL_TALK_CHARS and bool(SMALL_TALK.search(folded)))


EMAIL = re.compile(r"\b(?:e-?mails?|mails?|correos?(?: electronicos?)?|correus?(?: electronics?)?|emilios?)\b")
SIMPLE_EMAIL_CHARS = 400


def simple_email(text):
    """A short request to write an email: what Resolty's free model is kept for, besides small talk."""
    return len(text) <= SIMPLE_EMAIL_CHARS and bool(EMAIL.search(fold(text)))


def file_request(text):
    """Asks for a downloadable document (deck, spreadsheet, Word, PDF, CSV), not a question about one."""
    opening = fold(text[:REQUEST_WINDOW * 2]).replace("’", "'")
    if FILE_QUESTION.match(opening.lstrip("¿ ")):
        return False
    return any(pattern.search(opening) for pattern in FILE_REQUEST)


# Asking to search, in the languages Resolty serves, and questions only live data can answer. Either one makes
# web search required, whatever the learned model scores: missing a search the user asked for is the worse error.
SEARCH_VERB = (r"(?:search|research|investigate|investiga|investigar|look\s+(?:it|this|that|them)?\s*up|google|find|check|busca|buscar|buscame|buscalo|buscala|"
               r"buscalos|buscalas|busqueda|comprueba|consulta|mira|cerca|cercar|cerca-ho|cercam|busca-ho|comprova|"
               r"recherche|cherche|verifie|such|suche|google|pesquisa|procura)")
WEB = (r"(?:online|internet|on\s+(?:the\s+)?(?:web|internet|google)|the\s+web|the\s+internet|en\s+(?:la\s+)?(?:web|internet|red|google)|"
       r"a\s+(?:la\s+)?(?:web|internet)|al\s+web|sur\s+(?:le\s+)?(?:web|internet)|im\s+(?:web|internet)|na\s+(?:web|internet))")
SEARCH_REQUEST = [
    # "search the web for…", "búscalo en internet", "cerca-ho a internet"
    re.compile(rf"\b{SEARCH_VERB}\b[^.?!\n]{{0,40}}?\b{WEB}\b"),
    re.compile(rf"\b(?:web\s+search|search\s+the\s+web|search\s+online|busqueda\s+(?:web|en\s+internet)|cerca\s+web)\b"),
    # "search about resolty.com", "research about the new EU rules", "busca informacion sobre…"
    re.compile(r"\b(?:search|research|look\s+up)\s+(?:about|on|into)\b|\b(?:search|look)\s+(?:up\s+)?(?:for\s+)?(?:information|info|news)\b"
               r"|\b(?:busca|buscar|cerca|cercar|investiga)\s+(?:informacion|informacio|info|noticias|noticies)\b"),
    # "use google to…", "with the internet", "usa internet": the web itself named as the tool (not Docs, Sheets…)
    re.compile(r"\b(?:use|using|with|usa|utiliza|amb|fes\s+servir)\s+(?:the\s+)?(?:google|internet|web)\b"
               r"(?!\s+(?:docs|sheets|slides|drive|maps|calendar|cloud|analytics|ads|fonts|forms|translate)\b)"),
    # "what's resolty.com?", "tell me about example.io", "que es acme.es": a site only the live web describes
    re.compile(r"\b(?:what\s+is|what's|whats|tell\s+me\s+(?:about|what)|que\s+es|que\s+son|quin\s+es|que\s+fa|info\s+(?:on|about|sobre))\b"
               r"[^?!\n]{0,40}?\b[a-z0-9][a-z0-9-]*\.(?:com|net|org|io|ai|app|dev|es|cat|eu|co|info|tech)\b"),
    # A short command on its own, usually a follow-up: "pues búscalo!", "look it up", "search it", "cerca-ho"
    re.compile(r"^(?:\W*(?:pues|vale|ok|okay|then|so|doncs|entonces|alors|please|por favor|si|yes|va)\W+)?"
               r"(?:buscalo|buscala|buscalos|buscalas|buscamelo|buscamela|busca(?:lo)?\s+(?:tu|tú)|busca-ho|cerca-ho|cercaho|"
               r"look\s+(?:it|this|that)\s+up|look\s+up|search\s+(?:it|for\s+it|that|this|for\s+that)|google\s+(?:it|that)|"
               r"cherche(?:-le|-la)?|recherche(?:-le|-la)?|such\s+(?:es|das)|pesquisa)\W*(?:por favor|please)?\W*$"),
]
LIVE = [
    # The time or date somewhere right now
    re.compile(r"\b(?:que|quina|what|which)\s+(?:dia\s+y\s+)?(?:hora|time|dia\s+i\s+hora)\s+(?:es|is\s+it|son|fa|it\s+is)\b"
               r"(?!\s+(?:mejor|best|better|millor|ideal|buena|good|bona|recomendable|optima|el\s+mejor|la\s+mejor))"),
    re.compile(r"\b(?:hora\s+actual|current\s+time|time\s+(?:is\s+it\s+)?(?:right\s+)?now|local\s+time|heure\s+(?:actuelle|est-il)|uhrzeit)\b"),
    # Weather, news, prices, scores and results that change from day to day
    re.compile(r"\b(?:weather|forecast|el\s+tiempo\s+(?:en|hoy|manana|que\s+hara)|que\s+tiempo\s+(?:hace|hara)|el\s+temps\s+(?:a|avui|dema)|"
               r"pronostico|previsio|clima\s+(?:en|hoy|de)|meteo)\b"),
    re.compile(r"\b(?:news|noticias|noticies|actualites|nachrichten)\b[^.?!\n]{0,30}\b(?:today|hoy|avui|now|ahora|ara|latest|ultimas|darreres)\b"),
    re.compile(r"\b(?:today|hoy|avui|right\s+now|ahora\s+mismo|ara\s+mateix|currently|actualmente|actualment)\b[^.?!\n]{0,40}"
               r"\b(?:price|precio|preu|cotizacion|cotitzacio|stock|bitcoin|exchange\s+rate|tipo\s+de\s+cambio|score|resultado|marcador)\b"),
    re.compile(r"\b(?:price|precio|preu|cotizacion|stock\s+price|exchange\s+rate|tipo\s+de\s+cambio|score|resultado|marcador)\b[^.?!\n]{0,40}"
               r"\b(?:today|hoy|avui|right\s+now|ahora|ara|currently|actual|latest)\b"),
]


# Words that may mean a web lookup without saying so in a way the patterns above are sure of: "find out who
# runs acme", "latest iPhone", "is this site legit?". They don't make search required on their own; they send
# the message to the LLM classifier, which reads it whole.
SEARCH_HINT = re.compile(
    # Asking for a lookup in other words, and Google as a verb rather than its products ("Google Sheets").
    r"\b(?:search|research|find\s+out|look\s+into|investigate|busca|buscar|averigua|investiga|investigar|cerca|cercar|"
    r"esbrina|recherche|google(?:a|ar)?(?!\s+(?:docs|sheets|slides|drive|maps|calendar|cloud|analytics|ads|fonts|forms|"
    r"translate|workspace|play|meet|chrome))"
    # Things that change: what is newest, happened lately or is true right now.
    r"|latest|newest|most\s+recent|nowadays|these\s+days|this\s+(?:week|month|year)|today|yesterday|right\s+now|news|"
    r"ultimo|ultima|ultimos|ultimas|ultim|ultima|darrer|darrera|hoy|ayer|avui|ahir|esta\s+semana|aquesta\s+setmana|"
    r"noticias|noticies|actualidad|actualitat|actualite)\b"
    # A website named by its address.
    r"|\b[a-z0-9][a-z0-9-]*\.(?:com|net|org|io|ai|app|dev|es|cat|eu|co)\b")


def search_hint(text):
    opening = fold(text[:REQUEST_WINDOW * 2])
    return bool(SEARCH_HINT.search(opening))


# "How are you today?" asks about the assistant, not about today.
GREETING_TODAY = re.compile(r"\b(?:how are you|how's it going|what can you (?:do|help with)|que tal|como estas|que puedes hacer|"
                            r"com estas|com va|que pots fer)(?:\s+(?:today|hoy|avui))\b")


def chit_chat(text):
    """Small talk with nothing in it that points at live data: search is never needed. "Hi, what's the latest iPhone?"
    opens with a greeting but is a real question."""
    return small_talk(text) and not search_hint(GREETING_TODAY.sub(" ", fold(text)))


def search_request(text):
    """The user asks for a web search, or asks something only live data answers (the time now, today's weather,
    news, prices or scores)."""
    opening = fold(text[:REQUEST_WINDOW * 2]).replace("’", "'").replace("¿", " ").replace("¡", " ").strip()
    return any(pattern.search(opening) for pattern in SEARCH_REQUEST + LIVE)


def language(text):
    lowered = text.lower()
    words = WORD.findall(lowered)
    scores = {lang: sum(word in vocabulary for word in words) for lang, vocabulary in LANGUAGE_WORDS.items()}
    for lang, pattern in ORTHOGRAPHY.items():
        scores[lang] += 1.5 * len(pattern.findall(lowered))
    for lang, pattern in WEAK_ORTHOGRAPHY.items():
        if scores[lang] > scores["en"]:
            scores[lang] += 1.5 * len(pattern.findall(lowered))
    best = max(scores, key=scores.get)
    if scores[best] == 0:
        return "other"
    ranked = sorted(scores.values(), reverse=True)
    # Two languages scoring close is a mixed message; it still gets its stronger language.
    return best if ranked[1] < 0.6 * ranked[0] or ranked[0] < 2 else best + "+mix"


def bucket(value, edges):
    for edge in edges:
        if value < edge:
            return f"<{edge}"
    return f">={edges[-1]}"


def structure(text):
    """Shape of the message, independent of language."""
    lines = text.count("\n") + 1
    words = len(text.split())
    code = len(CODE.findall(text))
    features = {
        "len:" + bucket(len(text), (16, 40, 90, 200, 450, 1000, 2500, 6000)): 1.0,
        "words:" + bucket(words, (3, 8, 20, 50, 120, 300)): 1.0,
        "lines:" + bucket(lines, (2, 4, 10, 30)): 1.0,
        "questions:" + bucket(text.count("?") + text.count("¿"), (1, 2, 4)): 1.0,
        "numbers:" + bucket(len(NUMBER.findall(text)), (1, 3, 6, 12)): 1.0,
    }
    if "```" in text:
        features["code:fence"] = 1.0
    if code:
        features["code:tokens:" + bucket(code, (2, 5, 12))] = 1.0
    if TRACE.search(text):
        features["code:trace"] = 1.0
    if MATH.search(text):
        features["math:symbols"] = 1.0
    if URL.search(text):
        features["url"] = 1.0
    if re.search(r"^\s*(?:[-*•]|\d+[.)])\s", text, re.M):
        features["list"] = 1.0
    # A long paste after a short instruction is usually a transform, not a hard task.
    head, _, rest = text.partition("\n")
    if len(rest) > 300 and len(head) < 200:
        features["pasted"] = 1.0
    return features


def hashed(name):
    return zlib.crc32(name.encode("utf-8")) % BUCKETS


def text_features(text):
    folded = fold(text)
    window = folded if len(folded) <= HEAD_CHARS + TAIL_CHARS else folded[:HEAD_CHARS] + " " + folded[-TAIL_CHARS:]
    words = WORD.findall(window)
    features = {}
    for word in words:
        features["w:" + word] = features.get("w:" + word, 0.0) + 1.0
    for first, second in zip(words, words[1:]):
        features["b:" + first + "_" + second] = 1.0
    for word in words[:400]:
        padded = f"<{word}>"
        for size in (3, 4, 5):
            for start in range(max(1, len(padded) - size + 1)):
                gram = "c:" + padded[start:start + size]
                features[gram] = features.get(gram, 0.0) + 0.5
    return features


def extract(profile):
    """Every classifier input for one request profile, as a name → value map."""
    text = profile["prompt"]
    lang = profile.get("language") or language(text)
    features = text_features(text)
    features.update(structure(text))
    features["bias"] = 1.0
    features["lang:" + lang.split("+")[0]] = 1.0
    for kind in profile.get("attachments") or ():
        features["att:" + kind] = 1.0
    explicit = profile.get("explicit") or {}
    for flag in ("image", "file"):
        if explicit.get(flag):
            features["explicit:" + flag] = 1.0
    previous = (profile.get("history") or {}).get("previous")
    if previous:
        features["prev:task:" + previous["task"]] = 1.0
        features["prev:level:" + str(previous["difficulty"])] = 1.0
        features["prev:search:" + previous["search"]] = 1.0
        features["prev:output:" + previous["output"]] = 1.0
        if len(text) < 120:
            # Short follow-ups inherit most of the previous turn; these crossed features let them.
            features["followup:task:" + previous["task"]] = 1.0
            features["followup:level:" + str(previous["difficulty"])] = 1.0
            features["followup:search:" + previous["search"]] = 1.0
    return features


def vectorize(features):
    vector = {}
    for name, value in features.items():
        index = hashed(name)
        vector[index] = vector.get(index, 0.0) + value
    norm = sum(value * value for value in vector.values()) ** 0.5 or 1.0
    return {index: value / norm for index, value in vector.items()}


def requested_model(text, models):
    """The model, family or maker the user asks to answer (see auto/intent.py), or None."""
    from auto import intent
    return intent.read(text, models).requested
