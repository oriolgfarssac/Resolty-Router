import time
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from protocol import GatewayError, read_json


def record_result(record):
    return record.get("billing") or {}


def held_amount(record):
    billing = record_result(record)
    if billing.get("billing_status") == "rejected":
        return Decimal(0)
    return max(Decimal(billing["cost"]), Decimal(0)) if billing.get("billing_status") == "actual" else Decimal(record["ceiling"])


class MemoryLedger:
    def __init__(self):
        self.records = {}
        self.keys = {}
        self.sealed_keys = set()
        self.processors = {}

    async def claim(self, record, rpm, provider_rpm, provider_daily, monthly_cap):
        now = time.time()
        if record["key"] in self.sealed_keys:
            return {"outcome": "sealed"}
        if self.processors.get(record["key"], record["provider"]) != record["provider"]:
            return {"outcome": "processor_conflict"}
        existing = self.keys.get(record["key"])
        if existing:
            prior = self.records[existing]
            return {"outcome": "duplicate" if prior["fingerprint"] == record["fingerprint"] else "conflict",
                    "id": existing}
        rows = list(self.records.values())
        if sum(row["created"] > now - 60 for row in rows) >= rpm:
            return {"outcome": "gateway_rate"}
        rows = [row for row in rows if row["provider"] == record["provider"]]
        if provider_rpm and sum(row["created"] > now - 60 for row in rows) >= provider_rpm:
            return {"outcome": "provider_rate"}
        today = datetime.now(timezone.utc).date()
        if provider_daily and sum(datetime.fromtimestamp(row["created"], timezone.utc).date() == today
                                  for row in rows) >= provider_daily:
            return {"outcome": "provider_daily"}
        if monthly_cap is not None:
            spent = sum(held_amount(row) for row in rows if datetime.fromtimestamp(
                row["created"], timezone.utc).strftime("%Y-%m") == today.strftime("%Y-%m"))
            if spent + Decimal(record["ceiling"]) > monthly_cap:
                return {"outcome": "provider_spend"}
        self.keys[record["key"]] = record["id"]
        state = "admitted" if record.get("admission_version") == 1 else "running"
        self.records[record["id"]] = {**record, "state": state, "created": now}
        return {"outcome": "claimed", "id": record["id"]}

    async def begin_dispatch(self, request_id):
        row = self.records.get(request_id)
        if not row or row["state"] != "admitted":
            return False
        row.update(state="running", execution_status="running", upstream_dispatched=True)
        return True

    async def select_processor(self, key, provider):
        if key in self.sealed_keys:
            return "sealed"
        previous = self.records.get(self.keys.get(key))
        if previous and previous.get("failure_code") == "request_sealed":
            return "sealed"
        selected = previous["provider"] if previous else self.processors.setdefault(key, provider)
        return "selected" if selected == provider else "conflict"

    async def seal(self, key):
        row = self.records.get(self.keys.get(key))
        if not row:
            self.sealed_keys.add(key)
            return {"outcome": "sealed_no_admission"}
        if row["state"] == "admitted":
            billing = {"billing_status": "rejected", "currency": "USD", "cost": None}
            row.update(state="finished", execution_status="cancelled", failure_code="request_sealed",
                       usage=billing, billing=billing)
        outcome = "sealed_before_dispatch" if row.get("failure_code") == "request_sealed" else "receipt_exists"
        return {"outcome": outcome, "id": row["id"]}

    async def update(self, request_id, changes, expected="running"):
        row = self.records.get(request_id)
        if row and row["state"] == expected:
            row.update(changes)
        return row

    async def get(self, request_id):
        return self.records.get(request_id)

    async def get_by_key(self, key):
        return self.records.get(self.keys.get(key))

    async def overview(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m")
        results = {}
        for row in self.records.values():
            month = datetime.fromtimestamp(row["created"], timezone.utc).strftime("%Y-%m")
            if month != now:
                continue
            stats = results.setdefault(row["provider"], {"spent": Decimal(0), "held": Decimal(0), "requests": 0})
            stats["requests"] += 1
            billing = record_result(row)
            key = "spent" if billing.get("billing_status") == "actual" else "held"
            stats[key] += held_amount(row)
        for stats in results.values():
            stats["spent"], stats["held"] = str(stats["spent"]), str(stats["held"])
        return results


class SupabaseLedger:
    def __init__(self, client, settings):
        self.client = client
        self.url = settings.supabase_url + "/rest/v1/rpc/resolty_gateway_ledger"
        self.headers = {"apikey": settings.supabase_key}
        if not settings.supabase_key.startswith("sb_secret_"):
            self.headers["Authorization"] = f"Bearer {settings.supabase_key}"

    async def call(self, operation, args):
        try:
            response = await self.client.post(
                self.url, headers=self.headers, timeout=5,
                json={"operation": operation, "args": args},
            )
            response.raise_for_status()
            return read_json(response.content)
        except (httpx.HTTPError, ValueError):
            raise GatewayError(503, "ledger_unavailable", "The usage ledger is unavailable.") from None

    async def claim(self, record, rpm, provider_rpm, provider_daily, monthly_cap):
        return await self.call("claim", {
            "record": record, "rpm": rpm, "provider_rpm": provider_rpm,
            "provider_daily": provider_daily,
            "monthly_cap": str(monthly_cap) if monthly_cap is not None else None,
        })

    async def update(self, request_id, changes, expected="running"):
        return await self.call("update", {"id": request_id, "expected": expected, "changes": changes})

    async def begin_dispatch(self, request_id):
        return await self.call("begin_dispatch", {"id": request_id}) is True

    async def select_processor(self, key, provider):
        return await self.call("select_processor", {"key": key, "provider": provider})

    async def seal(self, key):
        result = await self.call("seal", {"key": key})
        if not isinstance(result, dict) or result.get("outcome") not in {
            "sealed_no_admission", "sealed_before_dispatch", "receipt_exists",
        }:
            raise GatewayError(503, "ledger_unavailable", "The usage ledger is unavailable.")
        return result

    async def get(self, request_id):
        return await self.call("get", {"id": request_id})

    async def get_by_key(self, key):
        return await self.call("get_by_key", {"key": key})

    async def overview(self):
        return await self.call("overview", {})
