import json
import re
from decimal import Decimal

import httpx


class GatewayError(Exception):
    def __init__(self, status, code, message, headers=None, safe_release=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers or {}
        self.safe_release = safe_release
        # For a provider rejection: the provider's error status and the request fields it names. Never its text.
        self.diagnostic = {}

    def payload(self):
        return {"error": {"code": self.status, "type": self.code, "message": str(self)}}


def read_json(content):
    return json.loads(content, parse_float=Decimal, parse_constant=invalid_constant)


def invalid_constant(_):
    raise ValueError("Non-finite JSON number")


def encode(value):
    return json.dumps(value, separators=(",", ":"), default=str, allow_nan=False)


def frame(payload):
    return "data: " + encode(payload) + "\n\n"


def rejection_fields(error):
    """A loggable summary of a provider rejection: its status word and the request field paths it names.

    Only short identifier-like values are kept, so no provider message or request content can enter logs.
    """
    if not isinstance(error, dict):
        return {}
    word = lambda value: isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,80}", value)
    fields = [violation.get("field") for detail in error.get("details") or [] if isinstance(detail, dict)
              for violation in detail.get("fieldViolations") or [] if isinstance(violation, dict)]
    summary = {"provider_status": error.get("status") if word(error.get("status")) else None,
               "fields": [field for field in fields if word(field)][:5]}
    return {key: value for key, value in summary.items() if value}


async def upstream_error(response):
    status = response.status_code
    retry = response.headers.get("retry-after", "")
    headers = {"Retry-After": retry} if retry.isascii() and retry.isdecimal() and len(retry) < 9 else {}
    if status in {400, 403, 429}:
        # Inspect a bounded structured error. Provider text never reaches the client or logs.
        payload = None
        try:
            async for chunk in response.aiter_bytes(chunk_size=8192):
                payload = read_json(chunk) if len(chunk) < 8192 else None
                break
        except (ValueError, httpx.HTTPError):
            pass
        error = payload.get("error") if isinstance(payload, dict) else None
        diagnostic = rejection_fields(error)
        if isinstance(error, dict):
            values = {value for value in (error.get("code"), error.get("type")) if isinstance(value, str)}
            if values & {"insufficient_quota", "insufficient_credits", "billing_hard_limit_reached", "payment_required"}:
                return GatewayError(503, "provider_billing_unavailable", "Provider billing is unavailable for this model.", safe_release=True)
            # llama.cpp (Resolty's own server) reports exceed_context_size_error.
            if values & {"context_length_exceeded", "context_limit_exceeded", "exceed_context_size_error"}:
                return GatewayError(400, "model_context_limit", "The provider rejected the request's input and output context.", safe_release=True)
    if status == 429:
        return GatewayError(429, "provider_rate_limited", "The provider rate limit or quota was reached.", headers, True)
    if status in {400, 413, 422}:
        rejected = GatewayError(400, "provider_rejected", "The provider rejected the request parameters or context.", safe_release=True)
        rejected.diagnostic = diagnostic if status == 400 else {}
        return rejected
    if status == 401:
        return GatewayError(503, "provider_authentication_failed", "The provider rejected the Router credential.", safe_release=True)
    if status == 402:
        return GatewayError(503, "provider_billing_unavailable", "Provider billing is unavailable for this model.", safe_release=True)
    if status in {403, 404}:
        return GatewayError(503, "provider_model_access_denied", "The provider did not grant access to this model.", safe_release=True)
    if status >= 500:
        return GatewayError(503 if status == 503 else 502, "provider_temporarily_unavailable",
                            "The provider is temporarily unavailable.")
    return GatewayError(502, "provider_error", "The provider could not complete the request.")


async def sse_data(response):
    messages = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            messages.append(line[5:].removeprefix(" "))
        elif not line and messages:
            yield "\n".join(messages)
            messages.clear()
    # An unterminated event at EOF may be a truncated provider frame.
