import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import httpx

from config import PROVIDERS
from pricing import Usage, count, reported_money
from protocol import read_json
from providers.base import mapping

BALANCE_CONFIG = {
    "deepseek": ("https://api.deepseek.com/user/balance", "deepseek", None),
    "openrouter": ("https://openrouter.ai/api/v1/credits", None, "openrouter_management_key"),
}
LOG = logging.getLogger("resolty.gateway")
LIMIT_PATTERN = (
    "retry-after", "x-ratelimit-limit-requests", "x-ratelimit-limit-tokens",
    "x-ratelimit-remaining-requests", "x-ratelimit-remaining-tokens",
    "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
    "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset", "ratelimit-policy",
    "anthropic-ratelimit-requests-limit", "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-requests-reset", "anthropic-ratelimit-tokens-limit",
    "anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-tokens-reset",
)


async def json_get(client, url, key, *, params=None, headers=None):
    if not key:
        return None
    try:
        response = await client.get(url, params=params, timeout=4, headers=headers or {"Authorization": f"Bearer {key}"})
        if response.is_success:
            data = read_json(response.content)
            return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        pass
    return None


class ProviderStatus:
    def __init__(self, client, settings):
        self.client = client
        self.settings = settings
        self.headers = {}
        self.cooldowns = {}
        self.low_balance_alerts = set()

    def note(self, provider, response):
        limits = {key: response.headers[key] for key in LIMIT_PATTERN if key in response.headers
                  and response.headers[key].isascii() and len(response.headers[key]) <= 128}
        if limits:
            self.headers[provider] = {"observed_at": datetime.now(timezone.utc).isoformat(), **limits}
        delay = limits.get("retry-after", "")
        if response.status_code == 429 and delay.isdecimal() and 0 < len(delay) < 9:
            self.cooldowns[provider] = time.monotonic() + int(delay)

    def retry_after(self, provider):
        return max(0, int(self.cooldowns.get(provider, 0) - time.monotonic() + 0.999))

    async def account(self, provider):
        if provider in BALANCE_CONFIG:
            url, inference_key, attribute = BALANCE_CONFIG[provider]
            key = self.settings.keys[inference_key] if inference_key else getattr(self.settings, attribute)
            data = await json_get(self.client, url, key)
            if not data:
                return {}
            if provider == "deepseek":
                entries = data.get("balance_infos")
                if not isinstance(entries, list):
                    return {}
                balances = {info["currency"]: str(amount) for info in entries if isinstance(info, dict)
                            and info.get("currency") in {"USD", "CNY"}
                            and (amount := reported_money(info.get("total_balance"))) is not None}
                return {"balances": balances or None, "billing_available": data.get("is_available")}
            data = mapping(data.get("data"))
            total = reported_money(data.get("total_credits"))
            used = reported_money(data.get("total_usage"))
            if total is not None and used is not None:
                return {"balances": {"USD": str(total - used)}, "account_usage_usd": str(used)}
        now = datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if provider == "openai" and self.settings.openai_admin_key:
            data = await json_get(self.client, "https://api.openai.com/v1/organization/costs",
                                  self.settings.openai_admin_key,
                                  params={"start_time": int(start.timestamp()), "limit": 31})
            if data and isinstance(data.get("data"), list) and not data.get("has_more"):
                amounts = [mapping(mapping(item).get("amount")) for bucket in data["data"]
                           for item in (mapping(bucket).get("results") or [])]
                usd = [reported_money(amount.get("value")) for amount in amounts if amount.get("currency") == "usd"]
                if len(usd) == len(amounts) and all(amount is not None for amount in usd):
                    return {"account_usage_usd": str(sum(usd, Decimal(0))), "usage_period": "utc_month"}
        if provider == "anthropic" and self.settings.anthropic_analytics_key:
            key = self.settings.anthropic_analytics_key
            data = await json_get(self.client, "https://api.anthropic.com/v1/organizations/analytics/cost", key,
                                  params={"starting_at": start.isoformat(), "ending_at": now.isoformat()},
                                  headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                           "anthropic-beta": "analytics-usage-cost-2026-08-24"})
            if data and isinstance(data.get("data"), list) and not data.get("has_more"):
                cents = [reported_money(mapping(mapping(row).get("cost")).get("amount")) for row in data["data"]]
                if all(amount is not None for amount in cents):
                    return {"account_usage_usd": str(sum(cents, Decimal(0)) / 100), "usage_period": "utc_month"}
        if provider == "xai" and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", self.settings.xai_team):
            url = f"https://management-api.x.ai/v1/billing/teams/{self.settings.xai_team}/prepaid/balance"
            data = await json_get(self.client, url, self.settings.xai_management_key)
            if data:
                try:
                    # Prepaid credit is stored as a negative entry in the xAI billing ledger.
                    credits = -Decimal(data["total"]["val"]) / 100
                    if credits.is_finite():
                        return {"balances": {"USD": str(credits)}}
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    pass
        return {}

    async def overview(self, ledger):
        internal = await ledger.overview()
        upstream = await asyncio.gather(*(self.account(provider) for provider in PROVIDERS))
        data = {}
        for provider, account in zip(PROVIDERS, upstream):
            row = {
                "configured": bool(self.settings.keys[provider]), "balances": None,
                "billing_available": None, "account_usage_usd": None,
                "rate_limits": self.headers.get(provider), "gateway_this_month_usd": internal.get(
                    provider, {"spent": "0", "held": "0", "requests": 0}
                ), **account,
            }
            limit = self.settings.monthly_limits.get(provider)
            floor = self.settings.low_balances.get(provider)
            balance = (row["balances"] or {}).get("USD")
            row["monthly_limit_usd"] = None if limit is None else str(limit)
            row["low_balance"] = None if floor is None or balance is None else Decimal(balance) <= floor
            if row["low_balance"] and provider not in self.low_balance_alerts:
                LOG.warning("Provider low balance threshold reached for %s", provider)
                self.low_balance_alerts.add(provider)
            elif row["low_balance"] is False:
                self.low_balance_alerts.discard(provider)
            limits = row["rate_limits"] or {}
            row["quota_remaining"] = next((limits[key] for key in (
                "x-ratelimit-remaining-requests", "anthropic-ratelimit-requests-remaining",
                "x-ratelimit-remaining", "ratelimit-remaining",
            ) if key in limits), None)
            data[provider] = row
        return data

    async def reconcile_openrouter(self, record):
        upstream_id = record.get("provider_generation_id")
        if not isinstance(upstream_id, str) or not re.fullmatch(r"gen-[A-Za-z0-9_-]{1,124}", upstream_id):
            return None
        payload = await json_get(self.client, "https://openrouter.ai/api/v1/generation",
                                 self.settings.keys["openrouter"], params={"id": upstream_id})
        data = payload.get("data") if payload else None
        if not isinstance(data, dict) or data.get("id") != upstream_id:
            return None
        return Usage(
            input=count(data.get("native_tokens_prompt", data.get("tokens_prompt"))),
            output=count(data.get("native_tokens_completion", data.get("tokens_completion"))),
            cached=count(data.get("native_tokens_cached", data.get("native_tokens_cache_read"))),
            reasoning=count(data.get("native_tokens_reasoning")),
            reported_cost=reported_money(data.get("total_cost")),
        )
