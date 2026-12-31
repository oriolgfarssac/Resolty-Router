"""Price tables that replace a model's base rates must price everything the base does."""
from config import Settings


def test_a_future_price_table_never_drops_a_rate_the_base_table_charges():
    # A missing field is read as zero (pricing.rates_for), so a dropped rate would bill that usage at nothing from the
    # day the new prices start: Gemini 3.6/3.8 Flash image generation did until 2027-01-01.
    for model in Settings().models.values():
        rule = model.pricing
        if "future" in rule:
            assert set(rule["base"]) <= set(rule["future"]), model.id
