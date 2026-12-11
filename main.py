import asyncio
import hmac
import logging
import re
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import anyio
import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, StreamingResponse

from config import MODEL_ID, PROVIDERS, UNAVAILABLE_MODELS, Settings
from artifact_tools import MAX_ARGUMENTS, ArtifactError, render
from document_edits import FORMATS as EDITABLE_FORMATS, transform
from document_inputs import DOCUMENT_FORMATS, EVIDENCE_BYTES, MAX_PARTS, DocumentInputError
from interpreter import Interpreter, WIRE_BYTES as INTERPRETER_BODY_BYTES
from ledger import MemoryLedger, SupabaseLedger
from monitoring import AVAILABILITY_ERRORS, ProviderStatus
from office_inputs import MAX_FILE_BYTES, ROOTS, OfficeInputError, decode_office, inspect_office
from pricing import Usage, bound_rates, budgeted_output, price_usage, rates_for
from protocol import GatewayError, encode, frame, read_json, upstream_error
from providers import anthropic, google, openai_compatible, openai_responses
from quotes import QUOTE_HEADER, canonical, issue_quote, quoted_price, verify_quote
import shared_research
from research import MAX_SEARCH_CALLS, PROVIDER_SEARCH_LIMITS, SEARCH_MAX_OUTPUT, SEARCH_RATE, search_limit, capabilities as research_capabilities
from research import enabled as research_enabled, input_bound as research_input_bound
from spreadsheet_ingest import SpreadsheetError
from spreadsheet_service import (
    ENCODED_BYTES, LIMITS as SPREADSHEET_LIMITS, REQUEST_FIELDS as SPREADSHEET_FIELDS, TIMEOUT_SECONDS,
    SpreadsheetCache, handle_id, scope_key, spreadsheet_error, spreadsheet_work,
)
from validation import IDEMPOTENCY, IMAGE, body_from, decode_attachment, invalid, parse_budget, validate

LOG = logging.getLogger("resolty.gateway")
LOG.setLevel(logging.INFO)
ADAPTERS = {"compatible": openai_compatible, "anthropic": anthropic, "google": google}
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


def authorize_processor(request, settings, model):
    authorized = request.headers.get("X-Resolty-Processor")
    if not settings.require_processor and authorized is None:
        return
    if authorized != model.provider:
        raise GatewayError(403, "processor_not_authorized", "Authorize the selected provider before sending customer content.")
    if model.provider == "openrouter" and (
            not model.endpoint or request.headers.get("X-Resolty-Provider-Route") != model.endpoint):
        raise GatewayError(403, "processor_not_authorized", "Authorize the pinned free provider route before dispatch.")


def authorize_research(request, settings, model, body):
    if not body.get("web_search"):
        return
    shared = body.get("research_mode") == "shared"
    if not (shared_research.enabled(settings, model) if shared else research_enabled(settings, model)):
        raise GatewayError(422, "search_unavailable", "Web research is unavailable for the selected model.")
    if not shared and search_limit(body) > PROVIDER_SEARCH_LIMITS[model.provider]:
        raise invalid("Requested searches exceed the selected provider's execution limit.")
    processor = shared_research.PROCESSOR if shared else model.provider
    if (request.headers.get("X-Resolty-Processor") != model.provider
            or request.headers.get("X-Resolty-Research-Processor") != processor):
        raise GatewayError(403, "research_processor_not_authorized", "Authorize the answer and research processors.")


async def bind_processor(request, ledger, key, provider):
    if request.headers.get("X-Resolty-Processor") is None:
        return
    if not APP_REQUEST_ID.fullmatch(key):
        raise invalid("Processor authorization requires the canonical application request UUID as Idempotency-Key.")
    result = await ledger.select_processor(key, provider)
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


def normalize_id(value):
    return value if isinstance(value, str) and SAFE_ID.fullmatch(value) else None


class Inference:
    def __init__(self, gateway, model, record, body, output, started):
        self.gateway = gateway
        self.model = model
        self.record = record
        self.body = body
        self.output = output
        self.started = started
        self.deadline = asyncio.get_running_loop().time() + gateway.settings.timeout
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
        self.artifact = None
        self.artifact_error = None
        self.citations = []
        self.research_progress = None
        self.shared = shared_research.SearchSession(gateway, record) if body.get("research_mode") == "shared" else None
        self.answer_dispatched = False
        self.answer_rejected = False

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
        if self.model.provider == "openrouter":
            routes = await self.gateway.status.openrouter_routes(self.model)
            if not any(route["tag"] == self.model.endpoint and route["max_output_tokens"] >= self.output for route in routes):
                raise GatewayError(503, "free_pricing_unverified", "The selected free endpoint could not be revalidated.")
        answer_body = self.answer_body if self.shared else self.body
        url, headers, payload = self.adapter.request_for(
            self.model, answer_body, self.output, self.gateway.settings
        )
        if self.shared and self.model.provider == "google":
            actual_input = await self.adapter.count_input(self.gateway.client, url, headers, payload)
            if actual_input > self.record["quoted_input_tokens"]:
                raise GatewayError(422, "model_context_limit", "Research evidence exceeded the authorized answer input.")
        request = self.gateway.client.build_request("POST", url, headers=headers, json=payload)
        # A durable dispatch marker precedes the network call. An instance loss after this point can be ambiguous.
        await self.begin_dispatch()
        self.answer_dispatched = True
        trace("provider_dispatch", self.record["key"], generation_id=self.record["id"],
              quote_id=self.record.get("quote_id"), provider=self.model.provider)
        try:
            self.response = await self.gateway.client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # No connection was established for the upstream request.
            self.answer_dispatched = False
            if not self.shared:
                self.dispatched = False
            raise
        self.gateway.status.note(self.model.provider, self.response)
        if not self.response.is_success:
            code = self.response.status_code
            error = await upstream_error(self.response)
            self.answer_rejected = error.safe_release
            observed = (error.code if error.code == "provider_billing_unavailable"
                        else AVAILABILITY_ERRORS.get(code, "provider_temporarily_unavailable" if code >= 500 else None))
            if observed:
                self.gateway.status.observe_model(self.model, observed, "inference",
                                                  authenticated=False if code == 401 else None)
            raise error
        request_id = normalize_id(self.response.headers.get("x-request-id") or self.response.headers.get("request-id"))
        if request_id:
            await self.gateway.ledger.update(self.record["id"], {"provider_request_id": request_id})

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
        research = self.body.get("web_search")
        if (self.adapter is openai_responses or research) and upstream_model and not re.fullmatch(
            re.escape(self.model.native) + r"(?:-\d{4}-\d{2}-\d{2})?", upstream_model
        ):
            self.citations = []
            raise ValueError("The provider returned a different model than the authorized model.")
        if event.usage is not None and (event.usage_final or not self.usage_final):
            self.usage = event.usage
            self.usage_final = event.usage_final
        new = {}
        if upstream_id and self.upstream_id is None:
            self.upstream_id = upstream_id
            new["provider_generation_id"] = upstream_id
        if upstream_model and self.upstream_model is None:
            self.upstream_model = upstream_model
            new["provider_model"] = upstream_model
        if research and not self.shared and self.upstream_model and event.citations is not None:
            self.citations = event.citations
        if new:
            await self.gateway.ledger.update(self.record["id"], new)
        for choice in payload.get("choices", []):
            if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                self.finish_reason = choice["finish_reason"]

    def response_payload(self, choices, usage=None):
        data = {
            **self.info, "object": "chat.completion.chunk" if self.body["stream"] else "chat.completion",
            "choices": choices,
        }
        if usage is not None:
            data["usage"] = usage
        return data

    async def finalize(self, completed=False, rejected=False, failure=None):
        if self.closed:
            return None
        with anyio.CancelScope(shield=True):
            if self.final_changes is not None:
                return await self.persist_final()
            if self.response is not None:
                with suppress(httpx.HTTPError):
                    await self.response.aclose()
            billing, usage = self.rendering_usage or self.metered_usage(completed, rejected)
            if billing["billing_status"] == "actual" and completed:
                self.gateway.status.observe_model(self.model, "operational", "inference",
                                                  authenticated=True, model_access=True, billing_available=True)
            failure = failure or self.artifact_error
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
                **({"research_operations": self.shared.operations} if self.shared else {}),
                **({"research": self.research_summary("verified" if self.citations else "unverified")}
                   if self.body.get("web_search") else {}),
                **({"artifact_count": int(self.artifact is not None), "artifact_error": self.artifact_error}
                   if "artifact_tool" in self.body else {}),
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
              elapsed_ms=int((utcnow() - self.started).total_seconds() * 1000))
        return record["usage"]

    def metered_usage(self, completed=False, rejected=False):
        calculated = cost = None
        status = "rejected" if rejected else "pending_reconciliation"
        if not rejected and (completed or self.usage_final) and self.quoted_usage_within_limits():
            calculated, cost = price_usage(self.model, self.usage, self.started, utcnow(), self.gateway.settings)
            if cost is not None:
                status = "actual"
        research_billing = {}
        if self.shared and not rejected:
            requests, tool_fee = self.shared.usage
            if self.shared.unresolved:
                status, cost, calculated = "pending_reconciliation", None, None
            elif not self.answer_dispatched or self.answer_rejected:
                status, cost, calculated = "actual", tool_fee, tool_fee
            elif cost is not None:
                cost += tool_fee
                if calculated is not None:
                    calculated += tool_fee
            research_billing = {"search_requests": requests,
                                "search_cost_usd": format(tool_fee, "f"),
                                "model_cost_usd": format(cost - tool_fee, "f") if cost is not None else None}
        elif self.body.get("web_search"):
            requests = 0 if rejected else self.usage.search_requests if self.usage_final else None
            tool_fee = None if requests is None else SEARCH_RATE * requests
            research_billing = {"search_requests": requests, "search_cost_usd": None if tool_fee is None else format(tool_fee, "f"),
                                "model_cost_usd": None if cost is None else format(cost, "f")}
            if not rejected and (tool_fee is None or requests > search_limit(self.body) or cost is None):
                if requests is not None and requests > search_limit(self.body):
                    trace("search_call_limit_exceeded", self.record["key"], generation_id=self.record["id"],
                          provider=self.model.provider, search_requests=requests)
                status, cost, calculated = "pending_reconciliation", None, None
            elif not rejected:
                cost += tool_fee
                if calculated is not None:
                    calculated += tool_fee
        billing = {"billing_status": status, "currency": "USD", "pricing_version": self.model.version,
                   "cost": str(cost) if cost is not None else None,
                   "calculated_cost": None if calculated is None else str(calculated),
                   "provider_reported_cost": None if self.usage.reported_cost is None else str(self.usage.reported_cost),
                   "cost_source": ("provider_reported" if self.usage.reported_cost is not None else "calculated")
                   if status == "actual" else None, **research_billing}
        if cost is not None and cost > self.record["ceiling_decimal"]:
            billing.update(billing_status="pending_reconciliation", observed_cost=billing["cost"], cost=None, cost_source=None)
            trace("reservation_ceiling_exceeded", self.record["key"], generation_id=self.record["id"],
                  provider=self.model.provider, ceiling_usd=self.record["ceiling"], observed_cost_usd=str(cost))
        return billing, {**self.usage.openai(billing["cost"]), **billing}

    def research_summary(self, status):
        return {"mode": "shared" if self.shared else "native", "provider": self.model.provider,
                **({"retrieval_processor": shared_research.PROCESSOR} if self.shared else {}),
                "status": status, "source_count": len(self.citations)}

    def quoted_usage_within_limits(self):
        if "quoted_input_tokens" not in self.record:
            return True
        if (not self.usage.valid
                or ((self.adapter is openai_responses or self.body.get("web_search")) and not self.upstream_model)):
            return False
        if (self.usage.input > self.record["quoted_input_tokens"]
                or self.usage.output > self.output + self.model.thinking_bound):
            LOG.error("Provider usage exceeded the quoted token limits for %s", self.record["id"])
            return False
        return True

    async def nonstream(self):
        async with asyncio.timeout_at(self.deadline):
            await self.open()
            event = self.adapter.complete(read_json(await self.response.aread()), self.model.provider)
            await self.observe(event)
            if not event.payload["choices"] or self.finish_reason is None:
                raise ValueError("Missing provider finish reason")
        usage = await self.finalize(completed=True)
        return JSONResponse(self.response_payload(event.payload["choices"], usage), headers=self.headers)

    async def stream(self):
        parser = None
        terminal = False
        error = None
        tool = self.body.get("artifact_tool")
        calls = []
        draft = bytearray() if tool else None
        research = self.body.get("web_search", False)
        try:
            if self.shared:
                async with asyncio.timeout_at(self.deadline):
                    await self.begin_dispatch()
                    yield frame({**self.info, "research": self.research_summary("searching")})
                    self.citations, self.answer_body = await self.shared.collect(self.body["messages"][0]["content"])
                    yield frame({**self.info, "research": self.research_summary("preparing_answer")})
                    yield frame({**self.info, "research": {
                        **self.research_summary("verified"), "citations": self.citations,
                    }})
                    await self.open()
            parser = self.adapter.stream(self.response, self.model.provider)
            if tool:
                yield frame({**self.info, "artifact_progress": "generating"})
            while True:
                try:
                    async with asyncio.timeout_at(self.deadline):
                        event = await anext(parser)
                        await self.observe(event)
                        if research and event.search_progress and event.search_progress != self.research_progress:
                            self.research_progress = event.search_progress
                            await self.gateway.ledger.update(self.record["id"], {
                                "research": self.research_summary(event.search_progress),
                            })
                except StopAsyncIteration:
                    break
                if research and event.search_progress:
                    yield frame({**self.info, "research": self.research_summary(event.search_progress)})
                if tool and event.tool_calls:
                    calls.extend(event.tool_calls[:2])
                    if len(calls) > 2:
                        calls = calls[:2]
                if event.terminal:
                    terminal = True
                    break
                choices = (event.payload or {}).get("choices")
                if choices:
                    if tool:
                        for item in choices:
                            value = (item.get("delta") or {}).get("content")
                            if draft is not None and isinstance(value, str):
                                draft.extend(value.encode("utf-8"))
                                if len(draft) > MAX_ARGUMENTS:
                                    draft = None
                        choices = [{**choice, "delta": {}} for choice in choices]
                    yield frame(self.response_payload(choices))
            if not terminal or not self.finish_reason:
                raise ValueError("Incomplete provider stream")
            if research and not self.citations:
                raise GatewayError(502, "search_unverified", "The provider did not return verifiable citations for this research.")
            if tool:
                self.rendering_usage = billing, metered = self.metered_usage(completed=True)
                # Preserve terminal usage before rendering or yielding control to the client.
                await self.gateway.ledger.update(self.record["id"], {
                    "execution_status": "rendering", "billing": billing, "usage": metered,
                    **({"research": self.research_summary("verified")} if research else {}),
                })
                yield frame({**self.info, "artifact_progress": "rendering"})
                try:
                    if len(calls) == 1 and calls[0][0] == tool and self.finish_reason in {"stop", "tool_calls"}:
                        arguments = calls[0][1]
                    elif not calls and draft and self.finish_reason == "stop":
                        # Recover one complete structured object from the existing paid response.
                        # The renderer validates the same schema; there is no second inference call.
                        arguments = draft.decode().strip()
                        fenced = re.fullmatch(r"```json\s*(\{[\s\S]*\})\s*```", arguments)
                        if fenced:
                            arguments = fenced[1]
                        if not arguments.startswith("{") or not arguments.endswith("}"):
                            raise ArtifactError("The model did not return structured file content.")
                    else:
                        raise ArtifactError("The model did not return one complete document.")
                    async with asyncio.timeout_at(min(self.deadline, asyncio.get_running_loop().time() + 8)):
                        latest_user = next(message["content"] for message in reversed(self.body["messages"]) if message["role"] == "user")
                        images = [decode_attachment(part["image_url"]["url"], IMAGE, "image")
                                  for part in latest_user if part["type"] == "image_url"] if isinstance(latest_user, list) else []
                        self.artifact = await anyio.to_thread.run_sync(
                            render, tool, arguments, images, *((self.citations,) if research else ()),
                            abandon_on_cancel=True, limiter=self.gateway.renderer_slots,
                        )
                except Exception as exc:
                    self.artifact_error = "artifact_generation_failed"
                    LOG.warning("Artifact rendering failed for %s (%s)", self.record["id"], type(exc).__name__)
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, AttributeError, GatewayError) as exc:
            error = inference_error(exc)
        finally:
            with anyio.CancelScope(shield=True):
                if parser is not None:
                    await parser.aclose()
                try:
                    usage = await self.finalize(completed=terminal and bool(self.finish_reason) and error is None,
                                                rejected=not self.dispatched, failure=error.code if error else "provider_stream_interrupted" if not terminal else None)
                except GatewayError as exc:
                    error, usage = exc, None
        if error is not None:
            yield frame({**error.payload(), **self.info})
        if usage is not None:
            yield frame(self.response_payload([], usage))
        if research:
            yield frame({**self.info, "research": {
                **self.research_summary("verified" if self.citations else "unverified"), "citations": self.citations,
            }})
        if self.artifact_error:
            failure = GatewayError(422, self.artifact_error, "The file could not be generated. Try a shorter or simpler document.")
            yield frame({**failure.payload(), **self.info})
        if self.artifact is not None and error is None:
            yield frame({**self.info, "artifact": self.artifact})
        yield "data: [DONE]\n\n"


def inference_error(exc):
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return GatewayError(504, "provider_timeout", "The provider timed out. Check generation status before retrying.")
    return GatewayError(502, "provider_error", "The provider response failed. Check generation status before retrying.")


def adapter_for(model):
    if model.id in openai_responses.RESPONSES_MODELS:
        if not openai_responses.supports_quotes(model):
            raise GatewayError(503, "model_unavailable", "The configured OpenAI model identity does not match.")
        return openai_responses
    return ADAPTERS[PROVIDERS[model.provider].adapter]


MEDIA_UNSUPPORTED = "This model does not support one or more attached media types through the gateway."


def select_model(settings, model_id):
    if model_id in UNAVAILABLE_MODELS:
        raise GatewayError(503, "direct_integration_unavailable", UNAVAILABLE_MODELS[model_id])
    model = settings.models.get(model_id)
    if model is None:
        raise GatewayError(404, "model_not_found", "The model is outside the gateway allowlist.")
    if not model.routing_allowed:
        raise GatewayError(503, "route_policy_blocked", "Paid inference requires a direct route and free inference requires OpenRouter.")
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
    def __init__(self, client, settings, ledger):
        self.client = client
        self.settings = settings
        self.ledger = ledger
        self.status = ProviderStatus(client, settings)
        self.renderer_slots = anyio.CapacityLimiter(2)
        self.inspector_slots = anyio.CapacityLimiter(2)
        self.spreadsheet_slots = anyio.CapacityLimiter(2)
        self.spreadsheets = SpreadsheetCache()
        self.interpreter = Interpreter()
        self.interpreter_slots = anyio.CapacityLimiter(2)

    async def admit(self, request, model_id, body, requested, media):
        key = request.headers.get("Idempotency-Key", "")
        if not IDEMPOTENCY.fullmatch(key):
            raise invalid("Send a stable Idempotency-Key for this inference.")
        budget = parse_budget(request.headers.get("X-Resolty-Budget-USD"))
        fallback = request.headers.get("X-Resolty-Fallback-Models", "")
        quote_token = request.headers.get(QUOTE_HEADER)
        fallbacks = [item.strip() for item in fallback.split(",")] if fallback else []
        if len(fallbacks) > 4 or any(not MODEL_ID.fullmatch(item) for item in fallbacks):
            raise invalid("Provide up to four explicit fallback model identifiers.")
        started = utcnow()
        settings = self.settings
        quoted = (quote_token is not None or model_id in openai_responses.RESPONSES_MODELS
                  or "artifact_tool" in body or body.get("web_search", False))
        budget_text = format(budget, "f") if budget is not None else None
        if budget_text and "." in budget_text:
            budget_text = budget_text.rstrip("0").rstrip(".")
        fields = [model_id, body, requested, budget_text, fallbacks]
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

        primary = select_model(settings, model_id)
        authorize_processor(request, settings, primary)
        authorize_research(request, settings, primary, body)
        if fallbacks and (settings.require_processor or request.headers.get("X-Resolty-Processor") is not None):
            raise invalid("Processor-authorized inference requires one selected model without fallbacks.")
        candidates = [primary]
        for candidate in fallbacks:
            if candidate not in settings.models:
                raise invalid("Fallback models must be allowlisted and match the requested billing tier.")
            model = select_model(settings, candidate)
            if model.tier != primary.tier:
                raise invalid("Fallback models must be allowlisted and match the requested billing tier.")
            if model not in candidates:
                candidates.append(model)
        if primary.tier == "paid" and (budget is None or budget <= 0):
            raise GatewayError(402, "budget_required", "Paid inference requires an authorized USD budget.")
        if primary.tier == "free" and (budget not in (None, 0) or quoted):
            raise invalid("Free inference must use a zero or omitted budget.")
        request_id = "gen-" + uuid4().hex

        if quoted and fallbacks:
            raise invalid("Quoted inference must use the quoted model.")

        failure = GatewayError(503, "model_unavailable", "No authorized model is currently available.")
        for model in candidates:
            unavailable = configuration_error(settings, model, started)
            if unavailable is not None:
                failure = unavailable
                continue
            if media - set(model.capabilities):
                failure = invalid(MEDIA_UNSUPPORTED)
                continue
            if "artifact_tool" in body and not model.artifact_support:
                raise GatewayError(422, "capability_unsupported", "This model cannot generate downloadable files.")
            if ("temperature" in body or "top_p" in body) and not model.accepts_sampling:
                failure = invalid("This model does not accept gateway sampling overrides.")
                continue
            retry = self.status.retry_after(model.provider)
            if retry:
                failure = GatewayError(*UNAVAILABLE, {"Retry-After": str(retry)})
                continue
            quote_fields = {}
            if model.id in openai_responses.RESPONSES_MODELS and not quoted:
                continue
            if quoted:
                output, ceiling, tokens, expires, quote_id = verify_quote(
                    quote_token, settings, key, model, body, requested, budget, utcnow(), adapter_for(model)
                )
                quote_fields = {"quoted_input_tokens": tokens, "quote_expires_at": expires, "quote_id": quote_id}
            else:
                output, ceiling = budgeted_output(model, requested, budget)
            await bind_processor(request, self.ledger, key, model.provider)
            if model.provider == "openrouter":
                try:
                    routes = await self.status.openrouter_routes(model)
                except GatewayError as error:
                    failure = error
                    continue
                route = next((route for route in routes if "image" not in media or route["image"]), None)
                if route is None:
                    failure = GatewayError(503, "free_pricing_unverified", "No compatible OpenRouter endpoint has verified zero pricing.")
                    continue
                model = replace(model, endpoint=route["tag"])
                output = min(output, route["max_output_tokens"])
            if not output:
                failure = GatewayError(402, "budget_insufficient", "The authorized budget cannot cover this model.")
                continue
            record = {
                "id": request_id, "key": key, "fingerprint": fingerprint, "model": model.id,
                "admission_version": 1,
                "execution_status": "accepted", "upstream_dispatched": False,
                "provider": model.provider, "model_creator": model.model_creator, "requested_model": model_id, "ceiling": str(ceiling),
                "authorized_budget_usd": budget_text,
                "max_output_tokens": output, "pricing": read_json(encode(asdict(model))),
                "timeout": settings.timeout,
                **({"provider_route": model.endpoint} if model.provider == "openrouter" else {}),
                **({"artifact_tool": body["artifact_tool"]} if "artifact_tool" in body else {}),
                **({"research": {"mode": body.get("research_mode", "native"), "provider": model.provider, "status": "pending", "source_count": 0}}
                   if body.get("web_search") else {}),
                **({"retrieval_budget_usd": format(settings.shared_search_budget, "f"), "research_operations": []}
                   if body.get("research_mode") == "shared" else {}),
                **quote_fields,
            }
            admitted = await self.ledger.claim(
                record, settings.rpm, model.rpm, model.daily, settings.monthly_limits.get(model.provider)
            )
            outcome = admitted["outcome"]
            if outcome == "claimed":
                trace("request_admitted", key, generation_id=request_id, quote_id=record.get("quote_id"),
                      provider=model.provider, ceiling_usd=record["ceiling"])
                return Inference(self, model, {**record, "ceiling_decimal": ceiling}, body, output, started)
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
                failure = GatewayError(503, "provider_spending_limit", "The configured provider spending limit was reached.")
            else:
                failure = GatewayError(*UNAVAILABLE)
        raise failure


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
        "cost_source": usage.get("cost_source"), "pricing_version": record["pricing"]["version"],
        "quote_id": record.get("quote_id"),
        "model_creator": record.get("model_creator") or record["pricing"].get("creator") or record["model"].split("/", 1)[0],
        "routing_service": "gateway", "inference_route": "brokered" if record["provider"] == "openrouter" else "direct",
        "provider_route": record.get("provider_route"),
        "requested_model": record.get("requested_model"),
        "fallback_used": record["model"] != record.get("requested_model", record["model"]),
        "artifact_tool": record.get("artifact_tool"), "artifact_count": record.get("artifact_count", 0),
        "artifact_error": record.get("artifact_error"),
        **({"research": record["research"], "search_requests": usage.get("search_requests"),
            "search_cost_usd": usage.get("search_cost_usd"), "model_cost_usd": usage.get("model_cost_usd")}
           if "research" in record else {}),
        "authorized_budget_usd": record["authorized_budget_usd"], "reserved_ceiling_usd": record["ceiling"],
        "finish_reason": record.get("finish_reason"), "stream_complete": record.get("stream_complete"),
    }


def create_app(settings=None, *, transport=None, ledger=None):
    @asynccontextmanager
    async def lifespan(app):
        active_settings = settings or Settings()
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
        async with httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(active_settings.timeout, connect=10, pool=5),
            trust_env=False,
        ) as client:
            active_ledger = ledger or (
                SupabaseLedger(client, active_settings) if active_settings.supabase_url else MemoryLedger()
            )
            app.state.gateway = Gateway(client, active_settings, active_ledger)
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def check_token(request, secret):
        provided = request.headers.get("Authorization", "")
        if not secret or not hmac.compare_digest(provided.encode(), ("Bearer " + secret).encode()):
            raise GatewayError(401, "unauthorized", "Valid Resolty backend credentials are required.",
                               {"WWW-Authenticate": "Bearer"})

    async def authorized(request: Request):
        check_token(request, request.app.state.gateway.settings.token)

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
        return JSONResponse({"version": ADMISSION_CONTRACT, "candidate_estimates": True,
                             "processor_authorization_required": settings.require_processor,
                             "admission_seal": True}, headers=HEADERS)

    @app.get("/v1/attachments/limits", dependencies=[Depends(authorized)])
    async def attachment_limits(request: Request):
        body_limit = request.app.state.gateway.settings.max_body_bytes
        return JSONResponse({"chat_body_bytes": body_limit,
                             "inline_raw_bytes_upper_bound": body_limit // 4 * 3,
                             "office_inspection": {"formats": [*ROOTS, "csv"], "file_bytes": MAX_FILE_BYTES,
                                                   "encoding": "base64"},
                             "document_evidence": {"formats": list(DOCUMENT_FORMATS), "max_bytes": EVIDENCE_BYTES,
                                                   "file_bytes": MAX_FILE_BYTES, "edits": list(EDITABLE_FORMATS)},
                             "spreadsheet_analysis": SPREADSHEET_LIMITS,
                             "interpreter": bool(request.app.state.gateway.interpreter.image)}, headers=HEADERS)

    @app.post("/v1/interpreter/runs", dependencies=[Depends(authorized)])
    async def interpreter_run(request: Request):
        gateway = request.app.state.gateway
        if not gateway.interpreter.image:
            raise GatewayError(503, "interpreter_unavailable", "Document processing is temporarily unavailable.")
        try:
            with anyio.fail_after(26):
                async with gateway.interpreter_slots:
                    body = await body_from(request, INTERPRETER_BODY_BYTES, {"code", "files"})
                    result = await connected(request.receive, lambda: gateway.interpreter.execute(body))
        except TimeoutError:
            raise GatewayError(503, "interpreter_timeout", "The document operation ran out of time.") from None
        return JSONResponse({"data": result}, headers=HEADERS)

    @app.post("/v1/attachments/spreadsheet", dependencies=[Depends(authorized)])
    async def spreadsheet(request: Request):
        gateway = request.app.state.gateway
        started = time.monotonic()
        try:
            with anyio.fail_after(TIMEOUT_SECONDS):
                # Admit before reading the potentially large encoded file, including requests queued per instance.
                async with gateway.spreadsheet_slots:
                    body = await body_from(request, ENCODED_BYTES + 18_432, SPREADSHEET_FIELDS)
                    result = await anyio.to_thread.run_sync(spreadsheet_work, gateway.spreadsheets, body, started)
        except (SpreadsheetError, TimeoutError) as exc:
            raise spreadsheet_error(exc) from None
        return JSONResponse({"data": result}, headers=HEADERS)

    @app.delete("/v1/attachments/spreadsheet", dependencies=[Depends(authorized)])
    async def release_spreadsheet(request: Request, workspace_id: str, attachment_id: str, dataset_id: str):
        try:
            request.app.state.gateway.spreadsheets.release(scope_key(workspace_id, attachment_id), handle_id(dataset_id))
        except SpreadsheetError as exc:
            raise spreadsheet_error(exc) from None
        return JSONResponse({"data": {"status": "released"}}, headers=HEADERS)

    @app.post("/v1/attachments/inspect", dependencies=[Depends(authorized)])
    async def inspect_attachment(request: Request):
        gateway = request.app.state.gateway
        body = await body_from(request, 4 * ((MAX_FILE_BYTES + 2) // 3) + 4608, {"format", "base64", "view"})
        kind = body.get("format")
        if not isinstance(kind, str) or kind not in (*ROOTS, "csv", "pdf"):
            raise invalid("Select one supported Office inspection format.")
        view = body.get("view")
        if ("view" in body or kind == "pdf") and (
            kind not in DOCUMENT_FORMATS or not isinstance(view, dict) or view.keys() - {"query", "part", "max_bytes"}
            or type(view.get("max_bytes")) is not int or not 1_024 <= view["max_bytes"] <= EVIDENCE_BYTES
            or not isinstance(view.get("query", ""), str) or len(encode(view.get("query", ""))) > 4096
            or ("part" in view and (type(view["part"]) is not int or not 1 <= view["part"] <= MAX_PARTS))
        ):
            raise invalid("Provide a bounded document evidence view.")
        try:
            content = decode_office(body.get("base64"))
            async with asyncio.timeout(8):
                result = await anyio.to_thread.run_sync(inspect_office, kind, content, view, limiter=gateway.inspector_slots)
        except TimeoutError:
            raise GatewayError(503, "inspection_timeout", "The file could not be inspected within the time limit.") from None
        except OfficeInputError as exc:
            raise GatewayError(422, "invalid_office_file", str(exc)) from None
        except Exception:
            raise GatewayError(422, "invalid_office_file", "The file could not be inspected.") from None
        return JSONResponse({"data": result}, headers=HEADERS)

    @app.post("/v1/attachments/transform", dependencies=[Depends(authorized)])
    async def transform_attachment(request: Request):
        gateway = request.app.state.gateway
        body = await body_from(request, 4 * ((MAX_FILE_BYTES + 2) // 3) + 8192, {"format", "base64", "operation"})
        kind, operation = body.get("format"), body.get("operation")
        if (not isinstance(kind, str) or kind not in EDITABLE_FORMATS or not isinstance(operation, dict)
                or not isinstance(operation.get("op"), str) or len(encode(operation)) > 8192):
            raise invalid("Provide one supported document format and a bounded edit operation.")
        try:
            content = decode_office(body.get("base64"))
            async with asyncio.timeout(8):
                result = await anyio.to_thread.run_sync(transform, kind, content, operation, limiter=gateway.inspector_slots)
        except TimeoutError:
            raise GatewayError(503, "document_edit_timeout", "The document edit exceeded the processing deadline.") from None
        except (OfficeInputError, DocumentInputError) as exc:
            raise GatewayError(422, "invalid_document_edit", str(exc)) from None
        except Exception:
            raise GatewayError(422, "invalid_document_edit", "The original could not be safely edited and verified.") from None
        return JSONResponse({"data": result}, headers=HEADERS)

    @app.get("/v1/models", dependencies=[Depends(authorized)])
    async def models(request: Request):
        gateway = request.app.state.gateway
        settings = gateway.settings
        now = utcnow()
        data = [
            {**model.catalog_entry(rates_for(model, now, None, settings) or bound_rates(model)),
             "research": shared_research.capabilities(settings, model) or research_capabilities(settings, model),
             "availability": gateway.status.model_status(model, now)["status"],
            **({"free_price_status": gateway.status.free_price_status(model), "provider_route": model.endpoint}
                if model.provider == "openrouter" else {})}
            for model in settings.models.values() if settings.usable(model, now)
        ]
        for entry in data:
            entry["capabilities"]["web_search"] = entry["research"]["mode"] == "native"
        unavailable = [{"id": id, "availability": "integration_not_implemented", "reason": reason}
                       for id, reason in UNAVAILABLE_MODELS.items()]
        return JSONResponse({"object": "list", "data": data, "unavailable": unavailable}, headers=HEADERS)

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
        if (record["provider"] == "openrouter"
                and generation_data(record)["billing_status"] == "pending_reconciliation"):
            usage = await gateway.status.reconcile_openrouter(record)
            if usage and usage.valid and usage.reported_cost is not None and usage.reported_cost <= Decimal(record["ceiling"]):
                billing = {
                    **(record.get("billing") or {}), "billing_status": "actual", "currency": "USD",
                    "cost": str(usage.reported_cost), "provider_reported_cost": str(usage.reported_cost),
                    "cost_source": "provider_reported",
                }
                record = await gateway.ledger.update(record["id"], {"billing": billing, "state": "reconciled",
                                                          "usage": {**usage.openai(billing["cost"]), **billing}},
                                                     expected=record["state"])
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
        return JSONResponse({"data": await gateway.status.overview(gateway.ledger)}, headers=HEADERS)

    @app.get("/internal/availability", dependencies=[Depends(ops_authorized)])
    async def availability(request: Request, refresh: bool = False):
        gateway = request.app.state.gateway
        return JSONResponse({"data": await gateway.status.model_diagnostics(utcnow(), refresh),
                             "vercel_ai_gateway": "integration_not_implemented"}, headers=HEADERS)

    @app.post("/v1/chat/estimate", dependencies=[Depends(authorized)])
    async def estimate(request: Request):
        gateway = request.app.state.gateway
        settings = gateway.settings
        metadata = await body_from(request, 4096, {"models", "input_tokens", "max_output_tokens", "modalities", "web_search", "max_search_calls", "shared_search", "research_budget_usd"})
        models, tokens, output = (metadata.get(field) for field in ("models", "input_tokens", "max_output_tokens"))
        media = metadata.get("modalities", ["text"])
        search = metadata.get("web_search", False)
        calls = metadata.get("max_search_calls", 1 if search else 0)
        allow_shared = metadata.get("shared_search", False)
        budget_text = metadata.get("research_budget_usd")
        if "research_budget_usd" in metadata and (not search or not isinstance(budget_text, str) or "max_search_calls" in metadata):
            raise invalid("Supply one research budget or search-call limit.")
        research_budget = parse_budget(budget_text)
        if type(allow_shared) is not bool or (allow_shared and not search):
            raise invalid("Invalid shared-search candidate metadata.")
        if (not isinstance(models, list) or not 1 <= len(models) <= 32
                or any(not isinstance(model, str) or not MODEL_ID.fullmatch(model) for model in models)
                or type(tokens) is not int or not 1 <= tokens <= 10_000_000
                or type(output) is not int or not 1 <= output <= 10_000_000
                or not isinstance(media, list) or not 1 <= len(media) <= 3
                or any(item not in ("text", "image", "pdf") for item in media) or type(search) is not bool
                or type(calls) is not int or (not 1 <= calls <= MAX_SEARCH_CALLS if search else "max_search_calls" in metadata)):
            raise invalid("Invalid candidate metadata.")
        now = utcnow()
        data = []
        for id in dict.fromkeys(models):
            model = settings.models.get(id)
            if model is None or not model.routing_allowed:
                continue
            availability = settings.configuration_status(model, now)
            compatible = (set(media) <= set(model.capabilities) and output <= model.max_output
                          and tokens <= (model.max_input or model.context) and tokens + output <= model.context
                          and not (settings.require_processor and model.provider == "openrouter" and not model.endpoint))
            shared = bool(search and allow_shared and shared_research.enabled(settings, model))
            if search:
                compatible = (compatible and (shared or research_enabled(settings, model)) and set(media) == {"text"}
                              and 16 <= output <= SEARCH_MAX_OUTPUT)
            planned_calls = None
            if compatible and search and not shared:
                provider_limit = PROVIDER_SEARCH_LIMITS[model.provider]
                if research_budget is None and calls > provider_limit:
                    compatible = False
                if research_budget is not None:
                    # Rank with a compact scenario. Admit only against the full
                    # sustained input, output and search-fee ceiling.
                    planned_calls = next((limit for limit in range(provider_limit, 0, -1) if
                        quoted_price(model, research_input_bound(model, limit), output, now, settings, False, limit)[0]
                        <= research_budget), 1)
            cost = ranking_cost = None
            if compatible:
                price_calls = 0 if shared else planned_calls or calls
                count_for_price = shared_research.input_limit(model) if shared else research_input_bound(model, price_calls) if search else tokens
                retrieval = settings.shared_search_budget if shared else Decimal(0)
                cost = "0" if model.tier == "free" else format(
                    quoted_price(model, count_for_price, output, now, settings, False, price_calls)[0] + retrieval, "f"
                )
                if search:
                    # A common retrieved-context scenario for comparing rates. This
                    # includes uncached input, output/reasoning rates and the tool fee.
                    # Only the full contextual bound may be used for authorization.
                    scenario_tokens = min(count_for_price, tokens + calls * (8192 if output >= 4096 else 4096))
                    ranking_cost = format(quoted_price(model, scenario_tokens, output, now, settings, False, price_calls)[0] + retrieval, "f")
            data.append({"model": id, "provider": model.provider, "availability": availability,
                         "compatible": compatible, "estimated_cost_usd": cost, "tier": model.tier,
                         "research": shared_research.capabilities(settings, model) if shared else research_capabilities(settings, model),
                         **({"planned_search_calls": planned_calls} if planned_calls is not None else {}),
                         **({"ranking_cost_usd": ranking_cost} if ranking_cost is not None else {}),
                         **({"provider_route": model.endpoint} if model.provider == "openrouter" else {})})
        return JSONResponse({"data": data, "currency": "USD",
                             "basis": "search_context_bound" if search else "caller_token_scenario",
                             "authorization": False}, headers=HEADERS)

    @app.post("/v1/chat/quote", dependencies=[Depends(authorized)])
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
        authorize_research(request, settings, model, body)
        unavailable = configuration_error(settings, model, utcnow())
        if unavailable is not None:
            raise unavailable
        if model.tier != "paid":
            raise invalid("Free models do not require a wallet quote.")
        if media - set(model.capabilities):
            raise invalid(MEDIA_UNSUPPORTED)
        if "artifact_tool" in body and not model.artifact_support:
            raise GatewayError(422, "capability_unsupported", "This model cannot generate downloadable files.")
        available = parse_budget(request.headers.get("X-Resolty-Budget-USD"))
        expected = request.headers.get("X-Resolty-Expected-Output-Tokens")
        if expected is not None and not re.fullmatch(r"[1-9][0-9]{0,6}", expected):
            raise invalid("Expected output tokens must be a positive integer.")
        await bind_processor(request, gateway.ledger, key, model.provider)
        def count_attempt(quote_id):
            trace("provider_token_count", key, quote_id=quote_id, provider=model.provider)

        data = await issue_quote(gateway.client, settings, key, model, body, requested, utcnow, adapter_for(model),
                                 available, int(expected) if expected is not None else None, count_attempt)
        data["processor"] = {"provider": model.provider, "content_forwarded": data["input_token_basis"] == "provider_count"}
        trace("quote_issued", key, quote_id=data["quote_id"], provider=model.provider, ceiling_usd=data["max_cost_usd"],
              estimated_cost_usd=data.get("estimated_cost_usd"), fits=data.get("budget_preflight", {}).get("fits"))
        return JSONResponse(data, headers=HEADERS)

    @app.post("/v1/chat/completions", dependencies=[Depends(authorized)])
    async def chat(request: Request):
        gateway = request.app.state.gateway
        inputs = validate(await body_from(request, gateway.settings.max_body_bytes))
        inference = await gateway.admit(request, *inputs)
        try:
            if inputs[1]["stream"]:
                async def open_stream():
                    async with asyncio.timeout_at(inference.deadline):
                        await inference.open()
                if not inference.shared:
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


app = create_app()
