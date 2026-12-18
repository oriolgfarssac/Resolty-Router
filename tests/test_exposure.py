"""Exposure ceilings: what a reply may cost at most, and proof that every billable use within the quote fits it."""
import base64
import dataclasses
import random
from datetime import datetime, timezone
from decimal import Decimal

import pytest

import generated_files
import search
from pricing import CACHE_WRITES, Usage, cost_at, rates_for
from providers import deepseek_files
from quotes import quoted_price
from test_gateway import settings  # noqa: F401

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
FX = Decimal("1.17")  # US dollars per euro
WALLET = Decimal(20) * FX
OUTPUT_TOKENS, TOOL_OUTPUT_TOKENS = 16_384, 32_768


def worst_usage(model, billed, output, searches, files, rng):
    """A random usage inside the quote: input up to the billed bound split across cached, cache write and
    ordinary tokens, output plus reasoning up to their limits, and up to the allowed searches and sandbox."""
    used = rng.choice([billed, rng.randint(1, billed)])
    writes = {key: 0 for key in CACHE_WRITES}
    cached = rng.randint(0, used) if rng.random() < 0.5 else 0
    if rng.random() < 0.5:
        key = rng.choice(CACHE_WRITES)
        writes[key] = rng.randint(0, used - cached)
    out = rng.choice([output + model.thinking_bound, rng.randint(0, output + model.thinking_bound)])
    return Usage(input=used, output=out, cached=cached, writes={k: v for k, v in writes.items() if v},
                 searches=rng.choice([searches, rng.randint(0, searches)]), containers=int(files))


@pytest.mark.parametrize("seed", range(4))
def test_no_use_within_the_quote_can_cost_more_than_its_ceiling(settings, seed):  # noqa: F811
    rng = random.Random(seed)
    checked = 0
    for model in settings.models.values():
        if not model.enabled or model.tier != "paid" or model.provider in {"openrouter"}:
            continue
        for _ in range(25):
            tokens = rng.randint(10, min(200_000, model.context // 4))
            output = rng.randint(1, min(model.max_output or OUTPUT_TOKENS, OUTPUT_TOKENS))
            searches = rng.randint(0, search.MAX_SEARCHES) if search.supported(model) else 0
            files = rng.random() < 0.3 and generated_files.supported(model)
            ceiling, _, billed = quoted_price(model, tokens, output, NOW, settings, True, searches, files)
            usage = worst_usage(model, billed, output, searches, files, rng)
            rates = rates_for(model, NOW, usage.input, settings)
            cost = cost_at(model, usage, rates)
            if cost is None:  # Cache dimensions the model does not price are refused at settlement, not billed.
                continue
            assert cost <= ceiling, (model.id, tokens, output, searches, files, usage, cost, ceiling)
            checked += 1
    assert checked > 500


def test_document_parsing_fees_are_part_of_the_ceiling(settings):  # noqa: F811
    # DeepSeek's own API bills document parsing per page at upload; the DeepSeek models served by Alibaba do not.
    served = settings.models["deepseek/deepseek-v4.1-flash"]
    model = dataclasses.replace(served, provider="deepseek")
    pdf = b"%PDF-1.7\n" + b"".join(b"<< /Type /Page >>\n" for _ in range(40))
    sheet = b"PK" + b"x" * 10_000
    part = lambda mime, data: {"type": "file", "file": {"filename": "f", "file_data": f"data:{mime};base64,"
                                                          + base64.b64encode(data).decode()}}
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "Compare these"}, part("application/pdf", pdf),
        part("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", sheet)]}]}
    fee = deepseek_files.fee_bound(model, body)
    assert fee == 40 * deepseek_files.PAGE_FEE_USD  # Excel is not billed.
    plain, _, _ = quoted_price(model, 1000, 1000, NOW, settings, True)
    with_fee, _, _ = quoted_price(model, 1000, 1000, NOW, settings, True, fees=fee)
    assert with_fee - plain == fee
    assert deepseek_files.fee_bound(served, body) == 0


def wallet_sized(model, tokens, output, budget, settings):  # noqa: F811
    """The previous rule: as many searches as the wallet could cover, up to the maximum, on every search model."""
    if not search.supported(model):
        return 0
    return max((count for count in range(search.MAX_SEARCHES + 1)
                if quoted_price(model, tokens, output, NOW, settings, True, count)[0] <= budget), default=0)


def need_based(model, tokens, text, settings):  # noqa: F811
    price = lambda count: quoted_price(model, tokens, OUTPUT_TOKENS, NOW, settings, True, count)
    searches = search.allowance(model, price, WALLET, search.wanted("detect", text))
    return quoted_price(model, tokens, OUTPUT_TOKENS, NOW, settings, True, searches)[0], searches


def actual(model, tokens, output, cached, searches, settings):  # noqa: F811
    used = tokens + (searches * search.RESULT_TOKENS[model.provider] if searches else 0)
    return cost_at(model, Usage(input=used, output=output, cached=cached, searches=searches),
                   rates_for(model, NOW, used, settings))


# (model, prompt tokens, output used, cached tokens, searches used, message, previous hold €, new ceiling €)
EXAMPLES = [
    ("anthropic/claude-haiku-5.5", 3000, 500, 0, 0, "What is a Roth IRA?", "1.99", "0.008"),
    ("anthropic/claude-sonnet-5.5", 6000, 900, 4000, 0, "Rewrite this paragraph", "7.80", "0.16"),
    ("anthropic/claude-sonnet-5.5", 6000, 1200, 0, 3, "What's the weather in Barcelona today?", "7.80", "1.10"),
    ("anthropic/claude-opus-5.5", 40000, 2000, 30000, 0, "Continue the analysis", "18.08", "0.55"),
    ("anthropic/claude-opus-5.5", 8000, 1500, 0, 2, "What are the latest EU AI Act changes?", "15.67", "2.23"),
    ("google/gemini-3.8-flash", 6000, 900, 0, 0, "Summarize this", "0.49", "0.27"),
]


@pytest.mark.parametrize("model_id, tokens, output, cached, used, text, before, after", EXAMPLES)
def test_before_and_after_exposure_examples(settings, model_id, tokens, output, cached, used, text, before, after):  # noqa: F811
    """Search models used to reserve 32K output and as many searches as a €20 wallet covered on every reply.
    Now a reply reserves 16K output and only the searches its message needs."""
    model = settings.models[model_id]
    old_searches = wallet_sized(model, tokens, TOOL_OUTPUT_TOKENS, WALLET, settings)
    old = quoted_price(model, tokens, TOOL_OUTPUT_TOKENS, NOW, settings, True, old_searches)[0] / FX
    new, searches = need_based(model, tokens, text, settings)
    new /= FX
    cost = actual(model, tokens, output, cached, used, settings) / FX
    assert searches >= used
    assert cost <= new < old
    assert round(old, 2) == Decimal(before), old
    assert round(new, len(after.split(".")[1])) == Decimal(after), new


def test_deep_research_reserves_six_searches_only_when_asked(settings):  # noqa: F811
    model = settings.models["anthropic/claude-sonnet-5.5"]
    _, plain = need_based(model, 6000, "Rewrite this paragraph", settings)
    _, news = need_based(model, 6000, "What's the weather today?", settings)
    _, deep = need_based(model, 6000, "Research the EV market in depth with sources", settings)
    assert (plain, news, deep) == (0, search.DEFAULT_SEARCHES, search.DEEP_SEARCHES)
