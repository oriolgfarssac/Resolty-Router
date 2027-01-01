import asyncio
import hmac
import logging
import re
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from uuid import uuid4

import anyio
import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, StreamingResponse

from config import MODEL_ID, PROVIDERS, UNAVAILABLE_MODELS, Settings, load_env_files
import attachments
import extraction
import generated_files
import local_capacity
import generated_images
import memory
import summary
from ledger import MemoryLedger, SupabaseLedger
from monitoring import AVAILABILITY_ERRORS, ProviderStatus
from pricing import (MILLION, Usage, bound_rates, budgeted_output, image_cost, input_rate_bound, price_usage, rates_for,
                     settlement_rates)
from protocol import GatewayError, encode, frame, read_json, upstream_error
from providers import alibaba, anthropic, deepseek_files, google, local, openai_compatible, openai_responses
from quotes import QUOTE_HEADER, canonical, issue_quote, tool_options, verify_quote
import search
from search import Evidence
from validation import IDEMPOTENCY, body_from, invalid, parse_budget, validate

LOG = logging.getLogger("resolty.gateway")
LOG.setLevel(logging.INFO)
ADAPTERS = {"compatible": openai_compatible, "responses": openai_responses, "anthropic": anthropic, "google": google,
            "alibaba": alibaba, "local": local}
SAFE_ID = re.compile(r"^[@a-zA-Z0-9_.:/-]{1,180}$")
APP_REQUEST_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
ADMISSION_CONTRACT = "resolty-router-v1"
HEADERS = {"Cache-Control": "private, no-store"}
UNAVAILABLE = (429, "provider_rate_limited", "The provider quota or rate limit was reached.")


def utcnow():
    return datetime.now(timezone.utc)


def trace(event, key=None, **fields):
    # Only caller-created UUIDs can enter logs. Never log opaque keys or payload-derived data.
    if key and APP_REQUEST_ID.fullmatch(key):
        fields["app_request_id"] = key
    LOG.info(encode({"event": event, **fields}))


# Content tagged with this origin carries Google user data; see config.GOOGLE_DATA_PROVIDERS.
DATA_ORIGINS = {"google"}


def data_origin(request):
    origin = request.headers.get("X-Resolty-Data-Origin")
    if origin is not None and origin not in DATA_ORIGINS:
        raise invalid("X-Resolty-Data-Origin must be google when present.")
    return origin


def authorize_processor(request, settings, model):
    # Checked first and whatever the processor policy: content carrying Google user data never reaches a provider
    # that isn't cleared for it, however the App chose the model (by hand, by Auto or as a fallback).
    if data_origin(request) == "google" and not settings.google_data_eligible(model):
        raise GatewayError(403, "processor_not_eligible",
                           "This conversation includes Google data, which this model's provider is not cleared to process.")
    authorized = request.headers.get("X-Resolty-Processor")
    if not settings.require_processor and authorized is None:
        return
    if authorized != model.provider:
        raise GatewayError(403, "processor_not_authorized", "Authorize the selected provider before sending customer content.")


async def bind_processor(request, ledger, key, provider):
    if request.headers.get("X-Resolty-Processor") is None:
        return
    if not APP_REQUEST_ID.fullmatch(key):
        raise invalid("Processor authorization requires the canonical application request UUID as Idempotency-Key.")
    result = await ledger.select_processor(key, provider)
    if result == "sealed":
        raise GatewayError(409, "request_sealed", "This request is closed to admission.")
    if result == "conflict":
        # An Auto request may move to another routed candidate's processor, but only before admission.
        try:
            result = await ledger.route_rebind(key, provider)
        except (GatewayError, AttributeError):
            result = "conflict"
        if result == "sealed":
            raise GatewayError(409, "request_sealed", "This request is closed to admission.")
    if result == "conflict":
        raise GatewayError(409, "processor_conflict", "This request key is already bound to another provider.")
    if result != "selected":
        raise GatewayError(503, "ledger_unavailable", "The usage ledger is unavailable.")


async def connected(receive, work):
    async with anyio.create_task_group() as tasks:
        async def watch():
            while True:
                if (await receive())["type"] == "http.disconnect":
                    tasks.cancel_scope.cancel()
                    return

        tasks.start_soon(watch)
        try:
            # Save the error outside the task group so it keeps its original type.
            try:
                result, error = await work(), None
            except Exception as exc:
                result, error = None, exc
        finally:
            tasks.cancel_scope.cancel()
    if "result" not in locals():
        raise ClientDisconnect()
    if error:
        raise error
    return result


class GatewayStream(StreamingResponse):
    def __init__(self, inference):
        self.inference = inference
        super().__init__(inference.stream(), media_type="text/event-stream",
                         headers={**inference.headers, "X-Accel-Buffering": "no"})

    async def __call__(self, scope, receive, send):
        try:
            await connected(receive, lambda: self.stream_response(send))
        except (ClientDisconnect, OSError):
            pass
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()
                try:
                    await self.inference.finalize(rejected=not self.inference.dispatched, failure="request_interrupted")
                except GatewayError:
                    LOG.error("Could not finalize generation %s", self.inference.record["id"])


# Anthropic pauses long server tool loops (pause_turn). Resuming continues the same turn.
MAX_RESUMES = 3
MIN_RESUME_OUTPUT = 512
MIN_RESUME_SECONDS = 20


def normalize_id(value):
    return value if isinstance(value, str) and SAFE_ID.fullmatch(value) else None


class Inference:
    def __init__(self, gateway, model, record, body, output, started, subject=None):
        self.gateway = gateway
        self.model = model
        self.record = record
        self.body = body
        self.output = output
        self.started = started
        self.deadline = asyncio.get_running_loop().time() + gateway.settings.timeout_for(model)
        # Resolty's own server: the member's opaque subject, the slot lease, and timings for monitoring.
        self.subject = subject
        self.lease = None
        self.queue_seconds = None
        self.sent_at = None
        self.first_token_at = None
        self.adapter = adapter_for(model)
        self.response = None
        self.usage = Usage()
        self.usage_final = False
        self.finish_reason = None
        self.upstream_id = None
        self.upstream_model = None
        self.closed = False
        self.dispatch_started = False
        self.dispatched = False
        self.final_changes = None
        self.rendering_usage = None
        self.searches = record.get("searches", 0)
        self.files = record.get("files", False)
        self.images = record.get("images", 0)
        self.image_ids = set()
        self.file_refs = []
        self.code_cells = []
        self.containers = set()
        self.artifacts = []
        self.files_skipped = 0
        self.evidence = Evidence()
        # Anthropic pauses long server tool loops; the Router resumes the same turn.
        self.resumes = 0
        self.earlier_usage = None
        self.text_length = 0
        self.activity = None
        self.files_collected = False
        self.deepseek_files = []

    @property
    def google_images(self):
        """Google image mode: the reply comes from Google's image model rather than the chat model."""
        return bool(self.images) and self.adapter is google

    @property
    def parse_options(self):
        return {"images": True} if self.google_images else {}

    @property
    def info(self):
        return {
            "id": self.record["id"], "model": self.model.id, "provider": self.model.provider,
            "created": int(self.started.timestamp()),
            "provider_generation_id": self.upstream_id,
            "provider_model": self.upstream_model,
        }

    @property
    def headers(self):
        return {**HEADERS, "X-Request-ID": self.record["id"], "X-Resolty-Admission": "admitted"}

    async def open(self):
        if self.record.get("quote_expires_at", float("inf")) <= utcnow().timestamp():
            raise GatewayError(409, "quote_expired", "The authorization quote has expired.", safe_release=True)
        options, extra = tool_options(self.searches, self.files, self.images)
        if self.body.get("effort") and self.model.id in self.gateway.effort_refused:
            self.body = {key: value for key, value in self.body.items() if key != "effort"}
        body = self.body
        if self.model.provider == "deepseek" and not self.deepseek_files:
            # DeepSeek reads PDF, Office and Excel only through its Files API: upload them first, in parallel.
            body, self.deepseek_files = await deepseek_files.prepare(self.gateway.client, self.gateway.settings, body)
        url, headers, payload = self.adapter.request_for(self.model, body, self.output, self.gateway.settings,
                                                         *options, **extra)
        request = self.gateway.client.build_request("POST", url, headers=headers, json=payload)
        if self.model.local and self.lease is None:
            # A slot on Resolty's server, shared by every Router instance, before anything is dispatched.
            self.lease = self.record["id"]
            self.queue_seconds = await local_capacity.acquire(self.gateway.capacity, self.gateway.settings.local,
                                                              self.lease, self.subject)
        # A durable dispatch marker precedes the network call. An instance loss after this point can be ambiguous.
        await self.begin_dispatch()
        trace("provider_dispatch", self.record["key"], generation_id=self.record["id"],
              quote_id=self.record.get("quote_id"), provider=self.model.provider)
        self.sent_at = asyncio.get_running_loop().time()
        try:
            self.response = await self.gateway.client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # No connection was established for the upstream request.
            self.dispatched = False
            if self.model.local:
                self.gateway.status.observe_model(self.model, "provider_temporarily_unavailable", "inference")
            raise
        self.gateway.status.note(self.model.provider, self.response)
        if self.response.status_code == 400 and self.body.get("effort") and self.model.native_effort(self.body["effort"]):
            # A provider that rejects the per-reply effort generated nothing and billed nothing: send the same request
            # once more at its default thinking. If that succeeds, the effort was the cause, so this instance stops
            # sending it to this model and the trace says to fix the registry.
            await self.response.aclose()
            plain = {key: value for key, value in self.body.items() if key != "effort"}
            url, headers, payload = self.adapter.request_for(self.model, plain, self.output, self.gateway.settings,
                                                             *options, **extra)
            retry = self.gateway.client.build_request("POST", url, headers=headers, json=payload)
            self.response = await self.gateway.client.send(retry, stream=True)
            self.gateway.status.note(self.model.provider, self.response)
            if self.response.is_success:
                self.gateway.effort_refused.add(self.model.id)
                self.body = plain
                trace("effort_refused", self.record["key"], generation_id=self.record["id"], provider=self.model.provider,
                      model=self.model.id, effort=body.get("effort"))
        if not self.response.is_success:
            code = self.response.status_code
            error = await upstream_error(self.response)
            observed = (error.code if error.code == "provider_billing_unavailable"
                        else AVAILABILITY_ERRORS.get(code, "provider_temporarily_unavailable" if code >= 500 else None))
            if observed:
                self.gateway.status.observe_model(self.model, observed, "inference",
                                                  authenticated=False if code == 401 else None)
            if error.code == "provider_rejected":
                trace("provider_rejected", self.record["key"], generation_id=self.record["id"], provider=self.model.provider,
                      image_mode=bool(self.images), **error.diagnostic)
            raise error
        request_id = normalize_id(self.response.headers.get("x-request-id") or self.response.headers.get("request-id"))
        if request_id:
            await self.gateway.ledger.update(self.record["id"], {"provider_request_id": request_id})

    def resume_fits(self, remaining, searches):
        """Whether the usage so far plus the most a resumed call can bill stays within the reply's ceiling."""
        prompt = self.record.get("quoted_prompt_tokens")
        if prompt is None:
            return False
        rates = bound_rates(self.model)
        rate = input_rate_bound(rates)
        usage = self.usage
        code_steps = generated_files.CODE_STEPS if self.files else 0
        # The resumed request carries the prompt, the tools and the whole paused turn: its results and output.
        carried = min(self.model.context, prompt + search.TOOL_TOKENS + usage.searches * search.RESULT_TOKENS.get(self.model.provider, 0)
                      + code_steps * generated_files.CODE_RESULT_TOKENS + (usage.output or 0))
        with localcontext() as context:
            context.prec = 60
            spent = (((usage.input or 0) * rate + (usage.output or 0) * rates["output"]) / MILLION + rates["request"]
                     + usage.searches * rates["search"] + (rates["container"] if usage.containers else 0))
            billed = search.input_bound(self.model, carried, remaining, searches, code_steps, generated_files.CODE_RESULT_TOKENS)
            worst = ((billed * rate + (remaining + self.model.thinking_bound) * rates["output"]) / MILLION
                     + rates["request"] + searches * rates["search"])
        return spent + worst <= self.record["ceiling_decimal"]

    async def resume(self, paused):
        """Continue a turn the provider paused, within the quoted output and the request deadline."""
        remaining = self.output - (self.usage.output or 0)
        if (self.adapter is not anthropic or self.resumes >= MAX_RESUMES or not self.usage_final or remaining < MIN_RESUME_OUTPUT
                or self.deadline - asyncio.get_running_loop().time() < MIN_RESUME_SECONDS):
            return False
        # A resumed turn may search only within the quoted allowance, and runs only when the rest of the
        # ceiling covers its worst case, so the reply's exposure still bounds everything it can bill.
        left = self.searches - self.usage.searches if self.searches else 0
        if self.searches and left < 1:
            return False
        # The most remaining searches (at least one, which the paused tool call needs) whose worst case still fits.
        searches = next((count for count in range(left, 0, -1) if self.resume_fits(remaining, count)), None) \
            if self.searches else (0 if self.resume_fits(remaining, 0) else None)
        if searches is None:
            trace("provider_resume_skipped", self.record["key"], generation_id=self.record["id"], provider=self.model.provider)
            return False
        url, headers, payload = anthropic.request_for(self.model, self.body, remaining, self.gateway.settings,
                                                      searches, self.files, paused)
        with suppress(httpx.HTTPError):
            await self.response.aclose()
        self.resumes += 1
        self.earlier_usage, self.usage_final, self.finish_reason = self.usage, False, None
        trace("provider_resume", self.record["key"], generation_id=self.record["id"], provider=self.model.provider)
        self.response = await self.gateway.client.send(
            self.gateway.client.build_request("POST", url, headers=headers, json=payload), stream=True)
        if not self.response.is_success:
            raise await upstream_error(self.response)
        return True

    async def collect_files(self):
        # A bounded window of its own, so files are copied and containers removed even after a timeout.
        try:
            with anyio.CancelScope(shield=True):
                async with asyncio.timeout(generated_files.DOWNLOAD_SECONDS + 10):
                    self.artifacts, self.files_skipped = await generated_files.collect(
                        self.gateway.client, self.model, self.gateway.settings, self.file_refs, sorted(self.containers),
                        self.code_cells)
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
            self.artifacts, self.files_skipped = [], len(self.file_refs)
            LOG.warning("Generated files could not be copied for %s", self.record["id"])
        self.files_collected = True

    async def discard_files(self):
        """The App left before the files could be delivered: still remove the provider copies."""
        if self.files and not self.files_collected and (self.file_refs or self.containers):
            with suppress(TimeoutError, httpx.HTTPError):
                async with asyncio.timeout(15):
                    await generated_files.discard(self.gateway.client, self.model, self.gateway.settings,
                                                  self.file_refs, sorted(self.containers))

    async def begin_dispatch(self):
        if self.dispatch_started:
            return
        if not await self.gateway.ledger.begin_dispatch(self.record["id"]):
            raise GatewayError(409, "request_sealed", "This request is closed to upstream dispatch.")
        self.dispatch_started = self.dispatched = True

    async def observe(self, event):
        payload = event.payload or {}
        upstream_id = normalize_id(payload.get("id"))
        upstream_model = normalize_id(payload.get("model"))
        native = upstream_model.removeprefix("models/") if upstream_model and self.model.provider == "google" else upstream_model
        expected = generated_images.GOOGLE_MODEL if self.google_images else self.model.native
        if native and not re.fullmatch(re.escape(expected) + r"(?:-\d{4}-\d{2}-\d{2}|-\d{8})?", native):
            raise ValueError("The provider returned a different model than the authorized model.")
        if event.usage is not None and (event.usage_final or not self.usage_final):
            self.usage = event.usage if self.earlier_usage is None else self.earlier_usage.plus(event.usage)
            self.usage_final = event.usage_final
        new = {}
        if upstream_id and self.upstream_id is None:
            self.upstream_id = upstream_id
            new["provider_generation_id"] = upstream_id
        if upstream_model and self.upstream_model is None:
            self.upstream_model = upstream_model
            new["provider_model"] = upstream_model
        if new:
            await self.gateway.ledger.update(self.record["id"], new)
        for choice in payload.get("choices", []):
            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                self.finish_reason = choice["finish_reason"]
            content = (choice.get("delta") or {}).get("content")
            if isinstance(content, str):
                self.text_length += len(content)
                if content and self.first_token_at is None:
                    self.first_token_at = asyncio.get_running_loop().time()
        if self.files:
            self.file_refs += event.files or []
            self.containers.update(event.containers or [])
            self.code_cells += event.code or []
        if self.images:
            self.keep_images(event.images or [])
        return self.observe_search(event.search)

    def keep_images(self, images):
        """Finished images become files for the App; an invalid or oversized image is reported as skipped."""
        for call_id, data, extension in images:
            if call_id in self.image_ids:
                continue
            self.image_ids.add(call_id)
            file = None
            if len(self.artifacts) < self.images:
                file = generated_images.artifact(len(self.artifacts), data, extension)
            if file:
                self.artifacts.append(file)
            else:
                self.files_skipped += 1

    def activity_update(self, event):
        """The model's current activity for the App's status line, when it changed."""
        activity = event.activity
        if activity and ((activity.get("state") == "creating_file" and not self.files)
                         or (activity.get("state") == "creating_image" and not self.images)):
            activity = None
        if activity is None and any(isinstance((choice.get("delta") or {}).get("reasoning"), str)
                                    and choice["delta"]["reasoning"] for choice in (event.payload or {}).get("choices") or []):
            activity = {"state": "thinking"}
        if activity is None:
            if any((choice.get("delta") or {}).get("content") for choice in (event.payload or {}).get("choices") or []):
                self.activity = None
            return None
        activity = {"state": activity["state"], **({"format": activity["format"]} if activity.get("format") else {})}
        if activity == self.activity:
            return None
        self.activity = activity
        return activity

    def observe_search(self, update):
        """Apply a provider search update. Returns True when the public progress changed."""
        if not update or not self.searches:
            return False
        started = not self.evidence.searching and update.get("searching", False)
        self.evidence.searching |= bool(update.get("searching") or update.get("sources") or update.get("citations"))
        for url, title, published in update.get("sources") or []:
            self.evidence.source(url, title, published)
        for url, title, start, end in update.get("citations") or []:
            self.evidence.cite(url, title, start, end)
        self.evidence.suggest(update.get("suggestions"))
        return started

    @property
    def research(self):
        return self.evidence.public(finished=True) if self.searches else None

    def response_payload(self, choices, usage=None):
        data = {
            **self.info, "object": "chat.completion.chunk" if self.body["stream"] else "chat.completion",
            "choices": choices,
        }
        if usage is not None:
            data["usage"] = usage
        if usage is not None and self.research:
            data["research"] = self.research
        return data

    async def release_slot(self):
        if self.lease is None:
            return
        lease, self.lease = self.lease, None
        tokens = (self.usage.input or 0) + (self.usage.output or 0)
        await local_capacity.release_quietly(self.gateway.capacity, lease, tokens)

    async def finalize(self, completed=False, rejected=False, failure=None):
        if self.closed:
            return None
        with anyio.CancelScope(shield=True):
            await self.release_slot()
            if self.deepseek_files:
                uploaded, self.deepseek_files = self.deepseek_files, []
                with suppress(TimeoutError):
                    async with asyncio.timeout(15):
                        await deepseek_files.delete(self.gateway.client, self.gateway.settings, uploaded)
            if self.final_changes is not None:
                return await self.persist_final()
            if self.response is not None:
                with suppress(httpx.HTTPError):
                    await self.response.aclose()
            billing, usage = self.rendering_usage or self.metered_usage(completed, rejected)
            if billing["billing_status"] == "actual" and completed:
                self.gateway.status.observe_model(self.model, "operational", "inference",
                                                  authenticated=True, model_access=True, billing_available=True)
            if rejected:
                execution = "rejected"
            elif self.finish_reason == "length" and completed and not failure:
                execution = "truncated"
            elif completed and not failure and self.finish_reason in {"stop", "tool_calls", "function_call"}:
                execution = "completed"
            elif failure == "request_interrupted":
                execution = "interrupted"
            else:
                execution = "failed"
            self.final_changes = {
                "state": "finished", "billing": billing, "usage": usage,
                "execution_status": execution,
                "finish_reason": self.finish_reason, "stream_complete": completed,
                "upstream_dispatched": self.dispatched,
                "provider_http_status": self.response.status_code if self.response is not None else None,
                "failure_code": failure,
                "provider_generation_id": self.upstream_id, "provider_model": self.upstream_model,
                **({"research": self.research} if self.searches else {}),
                **({"artifact_count": len(self.artifacts), "files_skipped": self.files_skipped}
                   if self.files or self.images else {}),
            }
            return await self.persist_final()

    async def persist_final(self):
        changes = self.final_changes
        record = await self.gateway.ledger.update(self.record["id"], changes,
                                                  expected="running" if self.dispatch_started else "admitted")
        if not record or record.get("state") != "finished":
            raise GatewayError(503, "ledger_unavailable", "Final usage could not be confirmed by the ledger.")
        self.closed = True
        billing = record["billing"]
        trace("generation_finalized", self.record["key"], generation_id=self.record["id"],
              quote_id=self.record.get("quote_id"), provider=self.model.provider,
              execution_status=record.get("execution_status"), billing_status=billing["billing_status"],
              failure_code=record.get("failure_code"), actual_cost_usd=billing.get("cost"),
              observed_cost_usd=billing.get("observed_cost"), ceiling_usd=self.record["ceiling"],
              elapsed_ms=int((utcnow() - self.started).total_seconds() * 1000), **self.timings())
        return record["usage"]

    def timings(self):
        """Latency and throughput, without content: time to first token, and output tokens per second after it."""
        if self.sent_at is None:
            return {}
        now = asyncio.get_running_loop().time()
        result = {"duration_ms": int((now - self.sent_at) * 1000)}
        if self.first_token_at is not None:
            result["ttft_ms"] = int((self.first_token_at - self.sent_at) * 1000)
            generating = now - self.first_token_at
            if self.usage.output and generating > 0:
                result["tokens_per_second"] = round(self.usage.output / generating, 1)
        if self.queue_seconds is not None:
            result["queue_ms"] = int(self.queue_seconds * 1000)
        if self.model.local:
            result.update(input_tokens=self.usage.input, output_tokens=self.usage.output)
        return result

    def metered_usage(self, completed=False, rejected=False):
        calculated = cost = None
        status = "rejected" if rejected else "pending_reconciliation"
        if self.model.tier == "free" and not rejected:
            # Resolty's own server costs the customer nothing whatever happened, so the receipt is final at zero.
            # Token counts are kept when the server reported them; an interrupted stream may have none.
            billing = {"billing_status": "actual", "currency": "USD", "pricing_version": self.model.version,
                       "cost": "0", "calculated_cost": "0", "provider_reported_cost": None, "cost_source": "free"}
            return billing, {**self.usage.openai("0"), **billing}
        if not rejected and (completed or self.usage_final) and self.quoted_usage_within_limits():
            calculated, cost = price_usage(self.model, self.usage, self.started, utcnow(), self.gateway.settings)
            if cost is not None:
                status = "actual"
            elif self.usage.missing_dimensions:
                # Token counts only, to show which part of the provider's usage did not add up.
                trace("usage_incomplete", self.record["key"], generation_id=self.record["id"], provider=self.model.provider,
                      input_tokens=self.usage.input, output_tokens=self.usage.output, images=self.usage.images,
                      image_output_tokens=self.usage.image_output, image_text_output_tokens=self.usage.image_text_output)
        billing = {"billing_status": status, "currency": "USD", "pricing_version": self.model.version,
                   "cost": str(cost) if cost is not None else None,
                   "calculated_cost": None if calculated is None else str(calculated),
                   "provider_reported_cost": None if self.usage.reported_cost is None else str(self.usage.reported_cost),
                   "cost_source": ("provider_reported" if self.usage.reported_cost is not None else "calculated")
                   if status == "actual" else None}
        if cost is not None and cost > self.record["ceiling_decimal"]:
            # The customer never pays more than the exposure they were admitted with: the charge is the ceiling and
            # Resolty absorbs the rest. The real provider cost is kept for provider spend caps and founder review,
            # so the request settles at once instead of waiting for a manual reconciliation.
            billing.update(cost=self.record["ceiling"], cost_source="ceiling", observed_cost=str(cost),
                           provider_cost=str(cost), ceiling_exceeded=True)
            trace("reservation_ceiling_exceeded", self.record["key"], generation_id=self.record["id"],
                  provider=self.model.provider, ceiling_usd=self.record["ceiling"], observed_cost_usd=str(cost))
        usage = {**self.usage.openai(billing["cost"]), **billing}
        if self.searches or self.files or self.images:
            rates = (settlement_rates(self.model, self.usage, self.started, utcnow(), self.gateway.settings)
                     or bound_rates(self.model))
            search_fee = self.usage.searches * rates["search"]
            sandbox_fee = self.usage.containers * rates["container"]
            image_fee = image_cost(self.usage, rates)
            if self.searches:
                usage.update(search_requests=self.usage.searches, search_cost_usd=str(search_fee))
            if self.files:
                usage.update(sandbox_sessions=self.usage.containers, sandbox_cost_usd=str(sandbox_fee))
            if self.images:
                usage.update(images=self.usage.images, image_text_input_tokens=self.usage.image_text_input,
                             image_input_tokens=self.usage.image_input, image_output_tokens=self.usage.image_output,
                             image_cost_usd=str(image_fee))
            usage["model_cost_usd"] = (str(cost - search_fee - sandbox_fee - image_fee)
                                       if billing["cost"] is not None else None)
        return billing, usage

    def quoted_usage_within_limits(self):
        if "quoted_input_tokens" not in self.record:
            return True
        if (not self.usage.valid or (self.adapter is openai_responses and not self.upstream_model)):
            return False
        if self.usage.image_only:
            # The image model's tokens are bounded by its own quoted cost; the reservation ceiling still applies.
            return True
        if (self.usage.input > self.record["quoted_input_tokens"]
                or self.usage.output > self.output + self.model.thinking_bound
                or self.usage.searches > self.searches):
            # The usage is still exact, so the reply settles at its computed cost when that fits the hold;
            # the reservation ceiling check in metered_usage keeps anything above it pending.
            trace("usage_beyond_quote", self.record["key"], generation_id=self.record["id"], provider=self.model.provider,
                  input_tokens=self.usage.input, quoted_input_tokens=self.record["quoted_input_tokens"],
                  output_tokens=self.usage.output, output_limit=self.output + self.model.thinking_bound,
                  searches=self.usage.searches, quoted_searches=self.searches)
        return True

    async def nonstream(self):
        async with asyncio.timeout_at(self.deadline):
            await self.open()
            event = self.adapter.complete(read_json(await self.response.aread()), self.model, **self.parse_options)
            await self.observe(event)
            if not event.payload["choices"] or self.finish_reason is None:
                raise ValueError("Missing provider finish reason")
        usage = await self.finalize(completed=True)
        return JSONResponse(self.response_payload(event.payload["choices"], usage), headers=self.headers)

    async def stream(self):
        parser = None
        terminal = False
        error = None
        try:
            try:
                parser = self.adapter.stream(self.response, self.model, **self.parse_options)
                while True:
                    try:
                        async with asyncio.timeout_at(self.deadline):
                            event = await anext(parser)
                            progressed = await self.observe(event)
                    except StopAsyncIteration:
                        break
                    if progressed:
                        yield frame({**self.info, "research": self.evidence.public()})
                    activity = self.activity_update(event)
                    if activity:
                        yield frame({**self.info, "activity": activity})
                    if event.terminal:
                        if event.paused:
                            async with asyncio.timeout_at(self.deadline):
                                resumed = await self.resume(event.paused)
                            if resumed:
                                await parser.aclose()
                                parser = self.adapter.stream(self.response, self.model, offset=self.text_length)
                                continue
                            # The turn cannot resume within its budget or deadline: keep the partial reply.
                            self.finish_reason = "length"
                            yield frame(self.response_payload([{"index": 0, "delta": {}, "finish_reason": "length"}]))
                        terminal = True
                        break
                    choices = [choice for choice in (event.payload or {}).get("choices") or []
                               if not (self.resumes and "role" in (choice.get("delta") or {}))]
                    if self.adapter is anthropic:
                        # A pause is not the end of the reply; the Router resumes it or reports "length".
                        choices = [{**choice, "finish_reason": None} if choice.get("finish_reason") == "provider_incomplete"
                                   else choice for choice in choices]
                    if choices:
                        yield frame(self.response_payload(choices))
                if not terminal or not self.finish_reason:
                    raise ValueError("Incomplete provider stream")
                if self.file_refs or self.containers:
                    self.rendering_usage = billing, metered = self.metered_usage(completed=True)
                    # Preserve terminal usage before copying files or yielding control to the client.
                    await self.gateway.ledger.update(self.record["id"], {
                        "execution_status": "rendering", "billing": billing, "usage": metered,
                    })
            except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, AttributeError, GatewayError) as exc:
                error = inference_error(exc)
            # Files the model already created are complete and paid for: keep them even when the
            # reply did not finish, and always remove the provider copies.
            if self.files and (self.file_refs or self.containers):
                yield frame({**self.info, "artifact_progress": "rendering"})
                await self.collect_files()
        finally:
            with anyio.CancelScope(shield=True):
                if parser is not None:
                    await parser.aclose()
                await self.discard_files()
                try:
                    usage = await self.finalize(completed=terminal and bool(self.finish_reason) and error is None,
                                                rejected=not self.dispatched, failure=error.code if error else "provider_stream_interrupted" if not terminal else None)
                except GatewayError as exc:
                    error, usage = exc, None
        if error is not None:
            yield frame({**error.payload(), **self.info})
        if usage is not None:
            yield frame(self.response_payload([], usage))
        for artifact in self.artifacts:
            yield frame({**self.info, "artifact": artifact})
        if self.files_skipped:
            yield frame({**self.info, "files_skipped": self.files_skipped})
        yield "data: [DONE]\n\n"


def inference_error(exc):
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return GatewayError(504, "provider_timeout", "The provider timed out. Check generation status before retrying.")
    return GatewayError(502, "provider_error", "The provider response failed. Check generation status before retrying.")


def adapter_for(model):
    return ADAPTERS[PROVIDERS[model.provider].adapter]


MEDIA_UNSUPPORTED = "This model does not support one or more attached media types through the gateway."


def select_model(settings, model_id):
    if model_id in UNAVAILABLE_MODELS:
        raise GatewayError(503, "direct_integration_unavailable", UNAVAILABLE_MODELS[model_id])
    model = settings.models.get(model_id)
    if model is None:
        raise GatewayError(404, "model_not_found", "The model is outside the gateway allowlist.")
    if not model.routing_allowed:
        raise GatewayError(503, "route_policy_blocked", "Inference requires an approved direct provider.")
    return model


def configuration_error(settings, model, now):
    status = settings.configuration_status(model, now)
    if status == "configured":
        return None
    messages = {
        "credential_missing": ("provider_credential_missing", "A Router credential for this provider is missing."),
        "configuration_incomplete": ("provider_configuration_incomplete", "The Router provider configuration is incomplete."),
        "model_deprecated": ("model_deprecated", "The registered provider model has retired."),
    }
    return GatewayError(503, *messages.get(status, ("model_unavailable", "This model is currently unavailable.")))


class Gateway:
    def __init__(self, client, settings, ledger, capacity=None):
        self.client = client
        self.settings = settings
        self.ledger = ledger
        self.status = ProviderStatus(client, settings)
        # Models that refused a per-reply effort on this instance: later replies keep their provider's default.
        self.effort_refused = set()
        # Slots on Resolty's own inference server, shared through the ledger database by every instance.
        self.capacity = capacity or (local_capacity.SupabaseCapacity(client, settings) if settings.supabase_url
                                     else local_capacity.MemoryCapacity())
        # Built on the first /v1/route call, so manual traffic never loads the classifier weights.
        self.auto = None

    async def admit(self, request, model_id, body, requested, media):
        key = request.headers.get("Idempotency-Key", "")
        if not IDEMPOTENCY.fullmatch(key):
            raise invalid("Send a stable Idempotency-Key for this inference.")
        budget = parse_budget(request.headers.get("X-Resolty-Budget-USD"))
        if request.headers.get("X-Resolty-Fallback-Models"):
            raise invalid("Select exactly one direct model.")
        started = utcnow()
        settings = self.settings
        quote_token = request.headers.get(QUOTE_HEADER)
        registered = settings.models.get(model_id)
        # Providers that can count input must always be quoted, so the hold reflects the real prompt.
        counted = registered is not None and hasattr(ADAPTERS[PROVIDERS[registered.provider].adapter], "count_input")
        quoted = quote_token is not None or counted
        budget_text = format(budget, "f") if budget is not None else None
        if budget_text and "." in budget_text:
            budget_text = budget_text.rstrip("0").rstrip(".")
        fields = [model_id, body, requested, budget_text, []]
        secret = settings.signing_key.encode()
        def request_fingerprint(normalize):
            data = canonical(fields) if normalize else encode(fields).encode()
            return hmac.digest(secret, data, "sha256").hex()

        fingerprint = request_fingerprint(quoted)
        # Recovery precedes quote and catalog checks. Keep exact legacy replays valid.
        prior = await self.ledger.get_by_key(key)
        if prior is not None:
            same = prior["fingerprint"] == fingerprint or prior["fingerprint"] == request_fingerprint(not quoted)
            raise duplicate_error(prior["id"], same)

        model = select_model(settings, model_id)
        authorize_processor(request, settings, model)
        free = model.tier == "free"
        if not free and (budget is None or budget <= 0):
            raise GatewayError(402, "budget_required", "Paid inference requires an authorized USD budget.")
        subject = None
        if model.local:
            # Fair sharing of Resolty's server needs to know which requests come from the same member.
            subject = request.headers.get("X-Resolty-Subject", "")
            if not local_capacity.SUBJECT.fullmatch(subject):
                raise invalid("Send the member's opaque subject for this model.")
        if free and quote_token is not None:
            raise invalid("Free models take no quote.")
        unavailable = configuration_error(settings, model, started)
        if unavailable is not None:
            raise unavailable
        if media - set(model.capabilities):
            raise invalid(MEDIA_UNSUPPORTED)
        if ("temperature" in body or "top_p" in body) and not model.accepts_sampling:
            raise invalid("This model does not accept gateway sampling overrides.")
        retry = self.status.retry_after(model.provider)
        if retry:
            raise GatewayError(*UNAVAILABLE, {"Retry-After": str(retry)})
        request_id = "gen-" + uuid4().hex
        quote_fields = {}
        if quoted:
            output, ceiling, tokens, expires, quote_id, searches, files, images, prompt_tokens = verify_quote(
                quote_token, settings, key, model, body, requested, budget, utcnow(), adapter_for(model)
            )
            quote_fields = {"quoted_input_tokens": tokens, "quoted_prompt_tokens": prompt_tokens,
                            "quote_expires_at": expires, "quote_id": quote_id,
                            **({"searches": searches} if searches else {}), **({"files": True} if files else {}),
                            **({"images": images} if images else {})}
        else:
            if body.get("image_generation"):
                raise GatewayError(400, "quote_required", "Request a quote before creating images.")
            output, ceiling = budgeted_output(model, requested, budget)
            if output < 1:
                raise GatewayError(402, "budget_insufficient", "The budget cannot cover the permitted input and output.")
        await bind_processor(request, self.ledger, key, model.provider)
        record = {
            "id": request_id, "key": key, "fingerprint": fingerprint, "model": model.id,
            "admission_version": 1,
            "execution_status": "accepted", "upstream_dispatched": False,
            "provider": model.provider, "model_creator": model.model_creator, "requested_model": model_id, "ceiling": str(ceiling),
            "authorized_budget_usd": budget_text,
            "max_output_tokens": output, "pricing": read_json(encode(asdict(model))),
            "timeout": settings.timeout_for(model),
            **quote_fields,
        }
        admitted = await self.ledger.claim(
            record, settings.rpm, model.rpm, model.daily, settings.monthly_limits.get(model.provider)
        )
        outcome = admitted["outcome"]
        if outcome == "claimed":
            trace("request_admitted", key, generation_id=request_id, quote_id=record.get("quote_id"),
                  provider=model.provider, ceiling_usd=record["ceiling"])
            return Inference(self, model, {**record, "ceiling_decimal": ceiling}, body, output, started, subject)
        if outcome == "sealed":
            raise GatewayError(409, "request_sealed", "This request is closed to admission.")
        if outcome == "processor_conflict":
            raise GatewayError(409, "processor_conflict", "This request key is already bound to another provider.")
        if outcome in {"duplicate", "conflict"}:
            raise duplicate_error(admitted["id"], outcome == "duplicate")
        if outcome == "gateway_rate":
            raise GatewayError(429, "gateway_rate_limited", "The gateway request rate was exceeded.",
                               {"Retry-After": "60"})
        if outcome == "provider_spend":
            raise GatewayError(503, "provider_spending_limit", "The configured provider spending limit was reached.")
        raise GatewayError(*UNAVAILABLE)



def duplicate_error(request_id, same):
    return GatewayError(
        409, "duplicate_request" if same else "idempotency_conflict",
        "This request already exists. Read generation status using X-Request-ID."
        if same else "The idempotency key already identifies a different request.",
        {"X-Request-ID": request_id} if same else {},
    )


def generation_data(record):
    usage = record.get("usage") or {}
    status = usage.get("billing_status", "running")
    execution = record.get("execution_status")
    if (status == "running" or record.get("state") == "running") and time.time() - float(record["created"]) > float(record.get("timeout", 900)) + 15:
        if status == "running":
            status = "pending_reconciliation"
        execution = "interrupted"
    if execution is None:
        execution = "rejected" if status == "rejected" else "completed" if record.get("stream_complete") else "running" if status == "running" else "interrupted"
    prompt = usage.get("prompt_tokens_details") or {}
    completion = usage.get("completion_tokens_details") or {}
    return {
        "id": record["id"], "model": record["model"], "provider_name": record["provider"],
        "provider_generation_id": record.get("provider_generation_id"), "provider_model": record.get("provider_model"),
        "provider_request_id": record.get("provider_request_id"),
        "upstream_dispatched": record.get("upstream_dispatched"),
        "provider_http_status": record.get("provider_http_status"),
        "failure_code": record.get("failure_code"),
        "admitted_at": int(record["created"]),
        "admission_status": "admitted",
        "execution_status": execution,
        "native_tokens_prompt": usage.get("prompt_tokens"), "native_tokens_completion": usage.get("completion_tokens"),
        "native_tokens_cached": prompt.get("cached_tokens"), "native_tokens_reasoning": completion.get("reasoning_tokens"),
        "native_tokens_cache_write": {key: value for key, value in prompt.items() if key.startswith("cache_write_")},
        "total_tokens": usage.get("total_tokens"), "total_cost": usage.get("cost"), "currency": "USD",
        "calculated_cost": usage.get("calculated_cost"), "provider_reported_cost": usage.get("provider_reported_cost"),
        "observed_cost": usage.get("observed_cost"), "billing_status": status,
        "ceiling_exceeded": bool(usage.get("ceiling_exceeded")),
        "cost_source": usage.get("cost_source"), "pricing_version": record["pricing"]["version"],
        "quote_id": record.get("quote_id"),
        "model_creator": record.get("model_creator") or record["pricing"].get("creator") or record["model"].split("/", 1)[0],
        "routing_service": "gateway", "inference_route": "brokered" if record["provider"] == "openrouter" else "direct",
        "provider_route": record.get("provider_route"),
        "requested_model": record.get("requested_model"),
        "fallback_used": record["model"] != record.get("requested_model", record["model"]),
        "artifact_tool": record.get("artifact_tool"), "artifact_count": record.get("artifact_count", 0),
        "artifact_error": record.get("artifact_error"), "file_creation": record.get("files", False),
        "files_skipped": record.get("files_skipped", 0),
        **({"research": record["research"], "search_requests": usage.get("search_requests"),
            "search_cost_usd": usage.get("search_cost_usd"), "model_cost_usd": usage.get("model_cost_usd")}
           if "research" in record else {}),
        **({"sandbox_sessions": usage.get("sandbox_sessions"), "sandbox_cost_usd": usage.get("sandbox_cost_usd"),
            "model_cost_usd": usage.get("model_cost_usd")} if record.get("files") else {}),
        **({"images": usage.get("images"), "image_cost_usd": usage.get("image_cost_usd"),
            "model_cost_usd": usage.get("model_cost_usd")} if record.get("images") else {}),
        "authorized_budget_usd": record["authorized_budget_usd"], "reserved_ceiling_usd": record["ceiling"],
        "finish_reason": record.get("finish_reason"), "stream_complete": record.get("stream_complete"),
    }


def create_app(settings=None, *, transport=None, ledger=None, capacity=None):
    @asynccontextmanager
    async def lifespan(app):
        active_settings = settings or Settings()
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        async with httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(active_settings.timeout, connect=10, pool=5),
            trust_env=False,
        ) as client:
            active_ledger = ledger or (
                SupabaseLedger(client, active_settings) if active_settings.supabase_url else MemoryLedger()
            )
            app.state.gateway = Gateway(client, active_settings, active_ledger, capacity)
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def check_token(request, secret):
        provided = request.headers.get("Authorization", "")
        if not secret or not hmac.compare_digest(provided.encode(), ("Bearer " + secret).encode()):
            raise GatewayError(401, "unauthorized", "Valid Resolty backend credentials are required.",
                               {"WWW-Authenticate": "Bearer"})

    async def authorized(request: Request):
        check_token(request, request.app.state.gateway.settings.token)

    async def paid_authorized(request: Request):
        """For endpoints that can reach a paid provider or open a wallet hold."""
        check_token(request, request.app.state.gateway.settings.token)
        if not request.app.state.gateway.settings.allow_paid_inference:
            raise GatewayError(403, "paid_inference_disabled",
                               "Paid inference is disabled on this Router. Set GATEWAY_ALLOW_PAID_INFERENCE=true to allow it.")

    async def ops_authorized(request: Request):
        settings = request.app.state.gateway.settings
        legacy_token = "" if settings.require_processor else settings.token
        check_token(request, settings.ops_token or legacy_token)

    @app.exception_handler(GatewayError)
    async def handle_error(request, error):
        route = request.scope.get("route")
        trace("http_failure", request.headers.get("Idempotency-Key"), endpoint=getattr(route, "path", None),
              code=error.code, status=error.status)
        return JSONResponse(error.payload(), status_code=error.status, headers={**HEADERS, **error.headers})

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request, _):
        return await handle_error(request, invalid("Invalid request parameters."))

    @app.exception_handler(ClientDisconnect)
    async def handle_disconnect(_, __):
        return JSONResponse({"error": {"code": 499, "message": "Client disconnected."}}, status_code=499)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/v1/contract", dependencies=[Depends(authorized)])
    async def contract(request: Request):
        settings = request.app.state.gateway.settings
        return JSONResponse({"version": ADMISSION_CONTRACT, "manual_chat": True, "auto_route": True,
                             "processor_authorization_required": settings.require_processor,
                             "admission_seal": True,
                             # The App refuses a Router whose wallet ledger is another Supabase project.
                             "ledger_origin": settings.supabase_url or None,
                             "paid_inference": settings.allow_paid_inference}, headers=HEADERS)

    @app.get("/v1/attachments/limits", dependencies=[Depends(authorized)])
    async def attachment_limits(request: Request):
        body_limit = request.app.state.gateway.settings.max_body_bytes
        # The App sends signed Storage links (transport "storage_url"); the Router downloads each file and
        # sends it inline to the selected provider, which reads it natively. Inline bodies remain accepted.
        return JSONResponse({"chat_body_bytes": body_limit,
                             "inline_raw_bytes_upper_bound": body_limit // 4 * 3,
                             "transport": "storage_url", "file_bytes": attachments.MAX_FILE_BYTES,
                             "files": attachments.MAX_FILES}, headers=HEADERS)

    @app.get("/v1/models", dependencies=[Depends(authorized)])
    async def models(request: Request):
        gateway = request.app.state.gateway
        settings = gateway.settings
        now = utcnow()
        # Resolty's own model is listed with the window its server reports, so the App sizes its context to it.
        usable = [gateway.status.effective(model) for model in settings.models.values() if settings.usable(model, now)]
        # Confirm account access with bounded, cached metadata checks so the catalog never lists
        # a model the provider key cannot reach. A slow check leaves the model "unverified".
        if settings.catalog_probe_seconds > 0 and usable:
            # Checks that miss the bound continue in the background and are cached for later calls.
            # Only never-checked models are waited for: an expired check keeps its last result
            # while it refreshes, so the catalog answers at once after the first check. Resolty's own server is
            # no exception: waiting on its health check through the tunnel held every page load for up to
            # catalog_probe_seconds. Its check is refreshed here in the background, and Auto, the only way to
            # reach it, routes on the Router's own health status rather than on the App's catalog.
            probes = [(model, gateway.status.probe_in_background(model, now)) for model in usable]
            waiting = [task for model, task in probes if not gateway.status.checked(model)]
            if waiting:
                await asyncio.wait(waiting, timeout=settings.catalog_probe_seconds)
        data = [
            {**model.catalog_entry(rates_for(model, now, None, settings) or bound_rates(model)),
             "availability": gateway.status.catalog_status(model, now)["status"],
             # Whether conversations carrying Google user data may use it (the App offers only these there).
             "google_data": settings.google_data_eligible(model)}
            for model in usable
        ]
        unavailable = [{"id": id, "availability": "integration_not_implemented", "reason": reason}
                       for id, reason in UNAVAILABLE_MODELS.items()]
        return JSONResponse({"object": "list", "data": data, "unavailable": unavailable,
                             "names": settings.retired_names}, headers=HEADERS)

    @app.get("/v1/generation", dependencies=[Depends(authorized)])
    async def generation(request: Request, id: str = "", request_key: str = ""):
        if bool(id) == bool(request_key) or (id and not re.fullmatch(r"gen-[a-f0-9]{32}", id)) or (
            request_key and not IDEMPOTENCY.fullmatch(request_key)
        ):
            raise invalid("Provide a valid gateway generation ID or request key.")
        gateway = request.app.state.gateway
        if request_key:
            match = await gateway.ledger.get_by_key(request_key)
            id = match["id"] if match else ""
        record = await gateway.ledger.get(id) if id else None
        if record is None:
            raise GatewayError(404, "generation_not_found", "No generation exists for this request ID.")
        return JSONResponse({"data": generation_data(record)}, headers=HEADERS)

    @app.post("/v1/admission/seal", dependencies=[Depends(authorized)])
    async def seal(request: Request):
        key = request.headers.get("Idempotency-Key", "")
        if not APP_REQUEST_ID.fullmatch(key):
            raise invalid("Send the original application request UUID as Idempotency-Key.")
        ledger = request.app.state.gateway.ledger
        result = await ledger.seal(key)
        trace("admission_seal", key, outcome=result["outcome"], generation_id=result.get("id"))
        return JSONResponse({"data": result}, headers=HEADERS)

    @app.get("/internal/providers", dependencies=[Depends(ops_authorized)])
    async def providers(request: Request):
        gateway = request.app.state.gateway
        data = await gateway.status.overview(gateway.ledger)
        if "resolty" in data:
            # Slots in use and requests waiting on Resolty's own server, across every Router instance.
            try:
                data["resolty"]["capacity"] = {**await gateway.capacity.status(),
                                               "max_concurrent": gateway.settings.local.max_concurrent,
                                               "queue": gateway.settings.local.queue}
            except GatewayError:
                data["resolty"]["capacity"] = None
            # Each slot's context as llama.cpp reports it (None: not verified), beside the catalog's window.
            data["resolty"]["windows"] = {model.id: {"catalog_context": model.context,
                                                     **gateway.status.local_windows.get(model.id, {"slot_context": None, "slots": None})}
                                          for model in gateway.settings.models.values() if model.local}
        return JSONResponse({"data": data}, headers=HEADERS)

    @app.get("/internal/availability", dependencies=[Depends(ops_authorized)])
    async def availability(request: Request, refresh: bool = False):
        gateway = request.app.state.gateway
        return JSONResponse({"data": await gateway.status.model_diagnostics(utcnow(), refresh),
                             "vercel_ai_gateway": "integration_not_implemented"}, headers=HEADERS)

    @app.post("/v1/files/extract", dependencies=[Depends(authorized)])
    async def files_extract(request: Request):
        """The text of one stored file, for project knowledge and models that can't read the original."""
        gateway = request.app.state.gateway
        data = await body_from(request, 4_000, {"url", "mime"})
        url, mime = data.get("url"), data.get("mime")
        if not isinstance(mime, str) or mime not in extraction.SUPPORTED:
            raise invalid("Choose a supported file type.")
        if not attachments.storage_link(gateway.settings, url):
            raise invalid("Files must be signed links to the chat attachment store.")
        content = await attachments.download(gateway.client, url, mime)
        result = await extraction.extract_isolated(mime, content)
        trace("file_extracted", None, status=result["status"], chars=result.get("chars", 0))
        return JSONResponse(result, headers=HEADERS)

    @app.post("/v1/memory/extract", dependencies=[Depends(paid_authorized)])
    async def memory_extract(request: Request):
        gateway = request.app.state.gateway
        settings = gateway.settings
        model = select_model(settings, memory.MODEL)
        # The exchange goes to the memory model's provider, which the App authorizes like any chat processor.
        # Memories outlive their conversation and reach every later chat, whichever provider answers it, so an
        # exchange carrying Google user data is never turned into memories.
        if data_origin(request) == "google":
            raise GatewayError(403, "processor_not_eligible", "Exchanges that include Google data are not saved as memories.")
        authorize_processor(request, settings, model)
        unavailable = configuration_error(settings, model, utcnow())
        if unavailable is not None:
            raise unavailable
        data = await body_from(request, 256_000, memory.FIELDS)
        result = await memory.extract(gateway.client, settings, model, data, utcnow)
        trace("memory_extracted", request.headers.get("Idempotency-Key"), changes=len(result["changes"]),
              cost_usd=result["usage"]["cost_usd"])
        return JSONResponse(result, headers=HEADERS)

    @app.post("/v1/context/summarize", dependencies=[Depends(paid_authorized)])
    async def context_summarize(request: Request):
        gateway = request.app.state.gateway
        settings = gateway.settings
        model = select_model(settings, summary.MODEL)
        authorize_processor(request, settings, model)
        unavailable = configuration_error(settings, model, utcnow())
        if unavailable is not None:
            raise unavailable
        data = await body_from(request, 2_600_000, summary.FIELDS)
        result = await summary.summarize(gateway.client, settings, model, data, utcnow)
        trace("context_summarized", request.headers.get("Idempotency-Key"), complete=result["summary"] is not None,
              cost_usd=result["usage"]["cost_usd"])
        return JSONResponse(result, headers=HEADERS)

    @app.post("/v1/route", dependencies=[Depends(paid_authorized)])
    async def route(request: Request):
        from auto import route as auto_route  # Loaded on first use: manual chat never pays for it.

        gateway = request.app.state.gateway
        if gateway.auto is None:
            gateway.auto = auto_route.Router(gateway, utcnow)
        data = await body_from(request, auto_route.MAX_BODY, auto_route.FIELDS)
        decision = await gateway.auto.decide(request.headers.get("Idempotency-Key", ""), data)
        trace("auto_routed", request.headers.get("Idempotency-Key"), status=decision["status"],
              classifier=decision["classifier"]["used"], category=decision["category"],
              model=(decision["candidates"] or [{}])[0].get("model"), replayed=decision.get("replayed", False))
        return JSONResponse(decision, headers=HEADERS)

    @app.post("/v1/chat/quote", dependencies=[Depends(paid_authorized)])
    async def quote(request: Request):
        gateway = request.app.state.gateway
        settings = gateway.settings
        model_id, body, requested, media = validate(await body_from(request, settings.max_body_bytes))
        if request.headers.get("X-Resolty-Fallback-Models"):
            raise invalid("Quotes require one model without fallbacks.")
        key = request.headers.get("Idempotency-Key", "")
        if not IDEMPOTENCY.fullmatch(key):
            raise invalid("Send the inference Idempotency-Key when requesting a quote.")
        model = select_model(settings, model_id)
        authorize_processor(request, settings, model)
        unavailable = configuration_error(settings, model, utcnow())
        if unavailable is not None:
            raise unavailable
        if model.tier != "paid":
            raise invalid("Free models do not require a wallet quote.")
        if media - set(model.capabilities):
            raise invalid(MEDIA_UNSUPPORTED)
        await attachments.materialize(gateway.client, settings, body)
        available = parse_budget(request.headers.get("X-Resolty-Budget-USD"))
        expected = request.headers.get("X-Resolty-Expected-Output-Tokens")
        max_searches = request.headers.get("X-Resolty-Max-Searches")
        if max_searches is not None and not re.fullmatch(r"(?:[0-9]|10)", max_searches):
            raise invalid("Max searches must be a whole number from 0 to 10.")
        # What the reply needs. Callers that send neither (earlier App versions) get detection from the prompt.
        search_mode = request.headers.get("X-Resolty-Search", "detect")
        file_mode = request.headers.get("X-Resolty-Files", "detect")
        file_output = request.headers.get("X-Resolty-File-Output-Tokens")
        if search_mode not in search.MODES or file_mode not in {"none", "detect", "required"}:
            raise invalid("Search must be none, detect, optional, required or deep; files none, detect or required.")
        if file_output is not None and not re.fullmatch(r"[1-9][0-9]{0,6}", file_output):
            raise invalid("File output tokens must be a positive integer.")
        if expected is not None and not re.fullmatch(r"[1-9][0-9]{0,6}", expected):
            raise invalid("Expected output tokens must be a positive integer.")
        await bind_processor(request, gateway.ledger, key, model.provider)
        def count_attempt(quote_id):
            trace("provider_token_count", key, quote_id=quote_id, provider=model.provider)

        data = await issue_quote(gateway.client, settings, key, model, body, requested, utcnow, adapter_for(model),
                                 available, int(expected) if expected is not None else None, count_attempt,
                                 int(max_searches) if max_searches is not None else None, search_mode, file_mode,
                                 int(file_output) if file_output is not None else None)
        data["processor"] = {"provider": model.provider, "content_forwarded": data["input_token_basis"] == "provider_count"}
        trace("quote_issued", key, quote_id=data["quote_id"], provider=model.provider, ceiling_usd=data["max_cost_usd"],
              estimated_cost_usd=data.get("estimated_cost_usd"), fits=data.get("budget_preflight", {}).get("fits"))
        return JSONResponse(data, headers=HEADERS)

    @app.post("/v1/chat/completions", dependencies=[Depends(paid_authorized)])
    async def chat(request: Request):
        gateway = request.app.state.gateway
        inputs = validate(await body_from(request, gateway.settings.max_body_bytes))
        if attachments.references(inputs[1]):
            # Refuse unreadable types before downloading; admission repeats every check on the inline body.
            registered = gateway.settings.models.get(inputs[0])
            if registered is not None and inputs[3] - set(registered.capabilities):
                raise invalid(MEDIA_UNSUPPORTED)
            await attachments.materialize(gateway.client, gateway.settings, inputs[1])
        inference = await gateway.admit(request, *inputs)
        try:
            if inputs[1]["stream"]:
                async def open_stream():
                    async with asyncio.timeout_at(inference.deadline):
                        await inference.open()
                await connected(request.receive, open_stream)
                return GatewayStream(inference)
            return await connected(request.receive, inference.nonstream)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, TimeoutError, GatewayError) as exc:
            error = inference_error(exc)
            try:
                await inference.finalize(rejected=error.safe_release or not inference.dispatched, failure=error.code)
            except GatewayError as ledger_error:
                error = ledger_error
            error.headers.update(inference.headers)
            raise error from None
        except BaseException:
            try:
                await inference.finalize(rejected=not inference.dispatched, failure="request_interrupted")
            except GatewayError:
                LOG.error("Could not finalize generation %s", inference.record["id"])
            raise

    return app


# Local development reads .env.development.local and .env (see config.load_env_files).
load_env_files()
app = create_app()
