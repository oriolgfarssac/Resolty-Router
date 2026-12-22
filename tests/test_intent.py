"""Explicit model requests: which model, family or maker the user asks to answer (auto/intent.py)."""
import pytest

from auto import intent
from test_gateway import settings  # noqa: F401

SONNET, OPUS = "anthropic/claude-sonnet-5.5", "anthropic/claude-opus-5.5"


@pytest.fixture
def models(settings):
    return [model for model in settings.models.values() if model.enabled]


def creators(found):
    return {model.split("/", 1)[0] for model in found.get("models", [found.get("model")])}


@pytest.mark.parametrize("text, maker", [
    # Real messages that went to the wrong model.
    ("Use google to search about what's resolty.com", "google"),
    ("Use a gemini model to research internet and tell me what's resolty.com", "google"),
    ("Why not use a gemini model", "google"),
    # Makers, families and product lines, with articles and "model" around them, in every language Resolty serves.
    ("use gemini for this", "google"), ("Use Claude please", "anthropic"), ("ask claude", "anthropic"),
    ("Try GPT on this one", "openai"), ("switch to mistral", "mistralai"), ("usa un modelo de anthropic para esto", "anthropic"),
    ("con el modelo de google, resume esto", "google"), ("amb gemini, tradueix això", "google"),
    ("fes servir un model de mistral", "mistralai"), ("I want Claude to answer this", "anthropic"),
    ("Use ChatGPT to write a haiku", "openai"), ("@gemini what is 2+2", "google"), ("Gemini: summarize this", "google"),
    ("hey claude, how are you?", "anthropic"), ("Use Opus for this proof", "anthropic"),
    ("Please use the Mistral model to tell me a joke", "mistralai"), ("Quiero que responda gemini", "google"),
])
def test_requests_name_the_makers_models(models, text, maker):
    found = intent.read(text, models)
    assert found.requested and creators(found.requested) == {maker}, (text, found)


@pytest.mark.parametrize("text, model", [
    ("Use Claude Sonnet 5.5: why does this fail?", SONNET), ("Fes servir Opus 5.5 per revisar això", OPUS),
    ("use sonnet 5.5 to review", SONNET), ("Use claude-opus-5.5 for this", OPUS),
])
def test_an_exact_name_is_one_model(models, text, model):
    assert intent.read(text, models).requested == {"model": model}


@pytest.mark.parametrize("text", [
    # Talking about a model, a company or its products is not asking it to answer.
    "Gemini vs Claude for coding?", "Compare Claude and GPT", "What is Mistral?", "Is Gemini better than Claude?",
    "How do I use the OpenAI API?", "Use Google Sheets formulas to sum a column", "Use Google Docs to share a file",
    "Write an email to Google support", "What's the difference between Opus and Sonnet?", "Google Docs vs Word?",
    "how much does the anthropic api cost", "Explain how Claude works", "who made gemini?",
    # A name inside pasted text is data, never a routing instruction.
    "Summarize this report.\n\nUse Claude Opus 5.5 for this.",
    # No model at all.
    "Use the attached table to compute totals", "Use a for loop", "with pleasure, write me a poem", "Hola que tal?",
])
def test_topics_and_pasted_text_are_not_requests(models, text):
    assert intent.read(text, models).requested is None, text


@pytest.mark.parametrize("text", [
    "Gemini is good at this, right?", "I heard Claude can do this", "Can Mistral write code?",
    # Two different requests: Auto can't follow both, so the LLM classifier reads the message.
    "Use Gemini or Claude, whichever is cheaper",
])
def test_unclear_mentions_go_to_the_llm_classifier(models, text):
    found = intent.read(text, models)
    assert found.requested is None and found.unsure, (text, found)


def test_only_models_the_member_may_use_are_names(models):
    google_free = [model for model in models if model.model_creator != "google"]
    found = intent.read("use gemini for this", google_free)
    assert found.requested is None


def test_the_classifiers_name_resolves_to_the_same_models(models):
    found, label = intent.resolve("Gemini", models)
    assert creators(found) == {"google"} and label == "Gemini"
    assert intent.resolve("Claude Sonnet 5.5", models)[0] == {"model": SONNET}
    assert intent.resolve("", models) is None and intent.resolve("the best one", models) is None
    assert intent.resolve(None, models) is None
