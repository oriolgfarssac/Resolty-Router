import json
from decimal import Decimal


class GatewayError(Exception):
    def __init__(self, status, code, message, headers=None, safe_release=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers or {}
        self.safe_release = safe_release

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


def upstream_error(response):
    status = response.status_code
    retry = response.headers.get("retry-after", "")
    headers = {"Retry-After": retry} if retry.isascii() and retry.isdecimal() and len(retry) < 9 else {}
    if status == 429:
        return GatewayError(429, "provider_rate_limited", "The provider rate limit or quota was reached.", headers, True)
    if status in {400, 413, 422}:
        return GatewayError(400, "provider_rejected", "The provider rejected the request parameters or context.", safe_release=True)
    if status == 401:
        return GatewayError(503, "provider_authentication_failed", "The provider rejected the Router credential.", safe_release=True)
    if status == 402:
        return GatewayError(503, "provider_billing_unavailable", "Provider billing is unavailable for this model.", safe_release=True)
    if status in {403, 404}:
        return GatewayError(503, "provider_model_access_denied", "The provider did not grant access to this model.", safe_release=True)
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
