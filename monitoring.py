import asyncio
import logging
import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import httpx

from config import PROVIDERS, local_reply_tokens
from pricing import Usage, count, reported_money
from protocol import GatewayError, encode, read_json
from providers.base import mapping

BALANCE_CONFIG = {
    "deepseek": ("https://api.deepseek.com/user/balance", "deepseek", None),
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
METADATA_URL = {
    "openai": "https://api.openai.com/v1/models/",
    "anthropic": "https://api.anthropic.com/v1/models/",
    "google": "https://generativelanguage.googleapis.com/v1beta/models/",
    "mistral": "https://api.mistral.ai/v1/models/",
}
AVAILABILITY_ERRORS = {
    401: "credential_invalid", 402: "provider_billing_unavailable",
    403: "model_access_denied", 404: "model_access_denied", 429: "provider_rate_limited",
}
CHECK_TTL = 120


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
        self.availability = {}
        self.probe_lock = asyncio.Lock()
        self.probes = asyncio.Semaphore(5)
        self.probing = {}
        # Set once a running check has recorded its result, by model id. Resolty's own server records its health
        # before it reads the slot window, so routing waits one round trip through the tunnel, not two.
        self.recorded = {}
        # Resolty's own server: the context of one slot and the slot count llama.cpp reports, by model id.
        self.local_windows = {}

    def probe_in_background(self, model, now):
        """Start one access check per model that keeps running past a caller's time limit."""
        task = self.probing.get(model.id)
        if task is None:
            self.recorded[model.id] = asyncio.Event()
            task = asyncio.create_task(self.probe_model(model, now))
            self.probing[model.id] = task

            def finished(done):
                self.probing.pop(model.id, None)
                event = self.recorded.pop(model.id, None)
                if event:
                    event.set()
                if not done.cancelled() and done.exception():
                    LOG.warning(encode({"event": "availability_probe_failed", "provider": model.provider}))

            task.add_done_callback(finished)
        return task

    async def health_recorded(self, model):
        """Wait until the running check of `model` has recorded a result, or has ended without one."""
        event = self.recorded.get(model.id)
        if event:
            await event.wait()

    def observe_model(self, model, status, evidence, *, authenticated=None, model_access=None, billing_available=None):
        checked = datetime.now(timezone.utc)
        prior = self.availability.get(model.id)
        if prior is None or prior[1]["status"] != status:
            LOG.info(encode({"event": "provider_availability", "provider": model.provider,
                             "model": model.id, "status": status, "evidence": evidence}))
        ttl = self.settings.local.health_seconds if model.local else CHECK_TTL
        self.availability[model.id] = (time.monotonic() + ttl, {
            "status": status, "evidence": evidence, "checked_at": checked.isoformat(),
            "authenticated": authenticated, "model_access": model_access, "billing_available": billing_available,
        })
        event = self.recorded.get(model.id)
        if event:
            event.set()

    def model_status(self, model, now):
        configured = self.settings.configuration_status(model, now)
        if configured != "configured":
            return {"status": configured}
        cached = self.availability.get(model.id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        return {"status": "unverified"}

    def catalog_status(self, model, now):
        """Like model_status, but an expired check keeps its last result while a new check runs."""
        configured = self.settings.configuration_status(model, now)
        if configured != "configured":
            return {"status": configured}
        cached = self.availability.get(model.id)
        return cached[1] if cached else {"status": "unverified"}

    def checked(self, model):
        """Whether the model has a recorded access check here, or has no check to wait for."""
        return model.id in self.availability or not (METADATA_URL.get(model.provider) or model.provider == "deepseek"
                                                     or model.local)

    def stale(self, model):
        cached = self.availability.get(model.id)
        return cached is None or cached[0] <= time.monotonic()

    async def probe_local(self, model):
        """Resolty's own server: its model list through the tunnel, with the Access token and the server key, so a
        pass proves the whole path, the key and the loaded model. No prompt is sent and nothing is billed."""
        local = self.settings.local
        key = self.settings.key_for(model)
        try:
            async with self.probes:
                response = await self.client.get(local.url + "/v1/models", timeout=3,
                                                 headers={"Authorization": f"Bearer {key}", **local.access_headers})
            listed = {mapping(item).get("id") for item in mapping(read_json(response.content)).get("data") or []
                      if isinstance(item, dict)} if response.is_success else set()
            healthy = model.native in listed
            # Health first: routing can use it while the window is still being read (until then the catalog's
            # window stands, as after a failed read).
            self.observe_model(model, "operational" if healthy else "provider_temporarily_unavailable", "health",
                               authenticated=None if healthy else (False if response.status_code in {401, 403} else None))
            if healthy:
                await self.read_local_window(model, key)
        except (httpx.HTTPError, ValueError):
            self.observe_model(model, "provider_temporarily_unavailable", "health")

    async def read_local_window(self, model, key):
        """llama.cpp divides --ctx-size among its --parallel slots, and one request gets one slot. Its /props reports
        the context of a slot and the number of slots, so Auto and the catalog use the window the server really has,
        not the one it was meant to have. Without an answer the catalog value stands and the window is "unverified"."""
        local = self.settings.local
        try:
            async with self.probes:
                response = await self.client.get(local.url + "/props", timeout=3,
                                                 headers={"Authorization": f"Bearer {key}", **local.access_headers})
            data = mapping(read_json(response.content)) if response.is_success else {}
        except (httpx.HTTPError, ValueError):
            data = {}
        slot = mapping(data.get("default_generation_settings")).get("n_ctx")
        slots = data.get("total_slots")
        window = {"slot_context": slot if type(slot) is int and slot > 0 else None,
                  "slots": slots if type(slots) is int and slots > 0 else None}
        if window["slot_context"] is None and model.id in self.local_windows:
            return  # A failed read keeps the last verified window.
        if self.local_windows.get(model.id) != window:
            mismatch = ((window["slot_context"] is not None and window["slot_context"] < model.context)
                        or (window["slots"] is not None and window["slots"] < local.max_concurrent))
            (LOG.warning if mismatch else LOG.info)(encode({
                "event": "local_window_mismatch" if mismatch else "local_window", "model": model.id,
                "slot_context": window["slot_context"], "catalog_context": model.context, "slots": window["slots"],
                "max_concurrent": local.max_concurrent}))
        self.local_windows[model.id] = window

    def effective(self, model):
        """The model with the context its server really serves: a slot smaller than the catalog's window lowers it,
        and the reply keeps its share of the real window, as with_local_output gives it of the catalog's."""
        slot = (self.local_windows.get(model.id) or {}).get("slot_context") if model.local else None
        if slot is None or slot >= model.context:
            return model
        return replace(model, context=slot, max_output=local_reply_tokens(slot, self.settings.local.max_output))

    def effective_models(self, models):
        return {model_id: self.effective(model) for model_id, model in models.items()} if self.local_windows else models

    async def probe_model(self, model, now):
        if not self.settings.usable(model, now):
            return
        if self.model_status(model, now)["status"] != "unverified":
            return
        if model.local:
            await self.probe_local(model)
            return
        url = METADATA_URL.get(model.provider)
        if not url and model.provider != "deepseek":
            return
        key = self.settings.key_for(model)
        headers = {"Authorization": f"Bearer {key}"}
        if model.provider == "anthropic":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        elif model.provider == "google":
            headers = {"x-goog-api-key": key}
        if url:
            url += quote(model.native, safe="")
        else:
            url = "https://api.deepseek.com/models"
        try:
            async with self.probes:
                response = await self.client.get(url, headers=headers, timeout=4)
            if response.is_success:
                data = read_json(response.content)
                if model.provider == "deepseek":
                    listed = {mapping(item).get("id") for item in mapping(data).get("data") or []}
                    status = "metadata_accessible" if model.native in listed else "model_access_denied"
                    self.observe_model(model, status, "model_list", authenticated=True)
                    return
                reported_id = mapping(data).get("name") if model.provider == "google" else mapping(data).get("id")
                if reported_id in {model.native, "models/" + model.native}:
                    self.observe_model(model, "metadata_accessible", "model_metadata", authenticated=True)
                    return
            status = AVAILABILITY_ERRORS.get(response.status_code, "provider_temporarily_unavailable")
            self.observe_model(model, status, "model_metadata",
                               authenticated=False if response.status_code == 401 else None)
        except (httpx.HTTPError, ValueError):
            self.observe_model(model, "provider_temporarily_unavailable", "model_metadata")

    async def model_diagnostics(self, now, refresh):
        if refresh:
            async with self.probe_lock:
                await asyncio.gather(*(self.probe_model(model, now) for model in self.settings.models.values()))
        else:
            # Resolty's own server is checked whenever its short-lived result has expired: the check is a free model
            # list, and without it this instance would report "unverified" for a working server.
            local = [self.probe_in_background(model, now) for model in self.settings.models.values()
                     if model.local and self.settings.usable(model, now) and self.stale(model)]
            if local:
                await asyncio.wait(local, timeout=4)
        return {model.id: {
            "provider": model.provider, "native_model": model.native,
            "credential_configured": bool(self.settings.key_for(model)),
            **self.model_status(model, now),
        } for model in self.settings.models.values()}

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
        if provider == "deepseek":
            url, _, _ = BALANCE_CONFIG[provider]
            data = await json_get(self.client, url, self.settings.keys[provider])
            entries = data.get("balance_infos") if data else None
            if not isinstance(entries, list):
                return {}
            balances = {info["currency"]: str(amount) for info in entries if isinstance(info, dict)
                        and info.get("currency") in {"USD", "CNY"}
                        and (amount := reported_money(info.get("total_balance"))) is not None}
            return {"balances": balances or None, "billing_available": data.get("is_available")}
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
                                 self.settings.legacy_openrouter_key, params={"id": upstream_id})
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
