from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext

from config import PRICE_FIELDS, money

MILLION = Decimal(1_000_000)
ZERO = Decimal(0)
CACHE_WRITES = tuple(field for field in PRICE_FIELDS if field.startswith("cache_write_"))


def count(value):
    if type(value) is int and 0 <= value <= 2_147_483_647:
        return value
    return None


def reported_money(value):
    try:
        return money(value)
    except (ValueError, InvalidOperation):
        return None


@dataclass
class Usage:
    input: int | None = None
    output: int | None = None
    cached: int | None = None
    reasoning: int | None = None
    total: int | None = None
    writes: dict[str, int] = field(default_factory=dict)
    reported_cost: Decimal | None = None
    missing_dimensions: bool = False
    searches: int = 0
    # Provider sandbox sessions used to create files.
    containers: int = 0
    # Image model tokens (OpenAI tool_usage.image_gen, or Google's image model), billed at the image model's rates.
    images: int = 0
    image_text_input: int = 0
    image_input: int = 0
    image_output: int = 0
    image_text_output: int = 0
    # The whole reply came from the image model (Google): its tokens are billed only through the image fields.
    image_only: bool = False

    @property
    def valid(self):
        return (
            self.input is not None and self.output is not None
            and (self.cached or 0) + sum(self.writes.values()) <= self.input
            and (self.reasoning is None or self.reasoning <= self.output)
        )

    def plus(self, later):
        """Usage of two provider calls for one reply. A resumed turn keeps its sandbox session."""
        def add(a, b):
            return None if a is None or b is None else a + b
        writes = {key: self.writes.get(key, 0) + later.writes.get(key, 0) for key in {*self.writes, *later.writes}}
        return Usage(input=add(self.input, later.input), output=add(self.output, later.output),
                     cached=add(self.cached or 0, later.cached or 0) if self.cached is not None or later.cached is not None else None,
                     reasoning=add(self.reasoning or 0, later.reasoning or 0)
                     if self.reasoning is not None or later.reasoning is not None else None,
                     total=add(self.total, later.total), writes=writes,
                     reported_cost=add(self.reported_cost, later.reported_cost),
                     missing_dimensions=self.missing_dimensions or later.missing_dimensions,
                     searches=self.searches + later.searches, containers=max(self.containers, later.containers),
                     images=self.images + later.images, image_text_input=self.image_text_input + later.image_text_input,
                     image_input=self.image_input + later.image_input, image_output=self.image_output + later.image_output,
                     image_text_output=self.image_text_output + later.image_text_output,
                     image_only=self.image_only or later.image_only)

    def openai(self, cost):
        return {
            "prompt_tokens": self.input,
            "completion_tokens": self.output,
            "total_tokens": self.total if self.total is not None else (
                self.input + self.output if self.input is not None and self.output is not None else None
            ),
            "prompt_tokens_details": {"cached_tokens": self.cached, **self.writes},
            "completion_tokens_details": {"reasoning_tokens": self.reasoning},
            "cost": cost,
        }


def rates_for(model, now, input_tokens, settings):
    rule = model.pricing
    rates = rule["base"]
    if "future" in rule:
        cutover = datetime.fromisoformat(rule["future_at"])
        if rule.get("future_timezone_unspecified") and cutover - timedelta(hours=14) <= now < cutover + timedelta(hours=12):
            return None
        if now >= cutover:
            rates = rule["future"]
    if "off_peak" in rule and "off_peak_utc_hours" in rule:
        # A fixed daily window in UTC, with no holiday calendar (Alibaba's DeepSeek: 22:00-08:00 Beijing time).
        start, end = rule["off_peak_utc_hours"]
        if start <= now.hour < end:
            rates = rule["off_peak"]
    elif "off_peak" in rule:
        date = now.date().isoformat()
        peak_window = now.weekday() < 5 and (1 <= now.hour < 4 or 6 <= now.hour < 10)
        if not peak_window or date in settings.deepseek_holidays:
            rates = rule["off_peak"]
        elif not settings.deepseek_calendar_through or date > settings.deepseek_calendar_through:
            return None
    if "long" in rule and input_tokens is not None and (
        input_tokens > rule.get("long_after", model.context) or
        input_tokens >= rule.get("long_from", model.context + 1)
    ):
        rates = rule["long"]
    return {key: rates.get(key, ZERO) for key in PRICE_FIELDS}


def bound_rates(model, input_limit=None):
    allowed = {"base", "long", "future", "off_peak"}
    if input_limit is not None and input_limit <= model.pricing.get("long_after", model.context) and (
        input_limit < model.pricing.get("long_from", model.context + 1)
    ):
        allowed.remove("long")
    variants = [rates for key, rates in model.pricing.items() if key in allowed]
    return {key: max(rates.get(key, ZERO) for rates in variants) for key in PRICE_FIELDS}


def input_rate_bound(rates):
    return max(rates["input"], rates["cache_read"], *(rates[key] for key in CACHE_WRITES))


def budgeted_output(model, requested, budget):
    rates = bound_rates(model)
    maximum = min(requested, model.max_output)
    if model.tier == "free":
        return maximum, ZERO
    if budget is None:
        return 0, ZERO
    input_rate = input_rate_bound(rates)
    with localcontext() as context:
        context.prec = 60
        input_bound = model.max_input or model.context
        fixed = (input_bound * input_rate + model.thinking_bound * rates["output"]) / MILLION + rates["request"]
        if budget <= fixed:
            return 0, ZERO
        affordable = int((budget - fixed) * MILLION / rates["output"])
        allowed = min(maximum, affordable)
        return allowed, fixed + allowed * rates["output"] / MILLION


def image_cost(usage, rates):
    with localcontext() as context:
        context.prec = 60
        return (usage.image_text_input * rates["image_text_input"] + usage.image_input * rates["image_input"]
                + usage.image_output * rates["image_output"] + usage.image_text_output * rates["image_text_output"]) / MILLION


def cost_at(model, usage, rates):
    ordinary = usage.input - (usage.cached or 0) - sum(usage.writes.values())
    if (any(usage.writes.get(key) and not rates[key] for key in CACHE_WRITES)
            or (model.tier == "paid" and usage.cached and "cache_read" not in model.pricing["base"])):
        return None
    with localcontext() as context:
        context.prec = 60
        tokens = ordinary * rates["input"] + usage.output * rates["output"]
        tokens += (usage.cached or 0) * rates["cache_read"]
        tokens += sum(quantity * rates[key] for key, quantity in usage.writes.items())
        if usage.image_only:
            tokens = 0
        calculated = tokens / MILLION + rates["request"] + usage.searches * rates["search"]
        calculated += usage.containers * rates["container"]
        return calculated + image_cost(usage, rates)


def settlement_rates(model, usage, started, finished, settings):
    """The rates a reply is billed at, or None when either end has no verified price.

    A reply that crosses a price window (off-peak start, a tier change) is billed at whichever end's
    rates cost the customer less, so a boundary never leaves an exactly measured reply unsettled.
    """
    if not usage.valid:
        return None
    rates = rates_for(model, started, usage.input, settings)
    end_rates = rates_for(model, finished, usage.input, settings)
    if rates is None or end_rates is None:
        return None
    if rates == end_rates:
        return rates
    costs = [(cost_at(model, usage, candidate), index) for index, candidate in enumerate((rates, end_rates))]
    if any(cost is None for cost, _ in costs):
        return None
    return (rates, end_rates)[min(costs)[1]]


def price_usage(model, usage, started, finished, settings):
    if not usage.valid:
        return None, None
    rates = settlement_rates(model, usage, started, finished, settings)
    calculated = None
    if rates is not None and not usage.missing_dimensions:
        calculated = cost_at(model, usage, rates)
    if model.provider == "openrouter" and model.tier == "paid" and usage.reported_cost is None:
        return calculated, None
    cost = usage.reported_cost if usage.reported_cost is not None else calculated
    return calculated, cost
