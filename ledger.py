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
    # Provider spend counts what the provider charged, even above the ceiling the customer paid.
    spent = billing.get("provider_cost") or billing.get("cost")
    return max(Decimal(spent), Decimal(0)) if billing.get("billing_status") == "actual" else Decimal(record["ceiling"])


class MemoryLedger:
    def __init__(self):
        self.records = {}
        self.keys = {}
        self.sealed_keys = set()
        self.processors = {}
        self.routes = {}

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

    # Auto routing decisions, one per App request key. Shared by every Router instance that uses this ledger.
    async def route_begin(self, key, fingerprint, stale_seconds):
        now = time.time()
        row = self.routes.get(key)
        if row is None:
            self.routes[key] = {"fingerprint": fingerprint, "decision": None, "started": now,
                                "reserved": Decimal(0), "cost": None, "reserved_at": None}
            return {"outcome": "owner"}
        if row["fingerprint"] != fingerprint:
            return {"outcome": "conflict"}
        if row["decision"] is not None:
            return {"outcome": "decided", "decision": row["decision"]}
        if now - row["started"] < stale_seconds:
            return {"outcome": "pending"}
        row["started"] = now
        return {"outcome": "owner"}

    async def route_reserve(self, key, ceiling, daily_cap, rpm):
        now = time.time()
        today = datetime.now(timezone.utc).date()
        rows = [row for row in self.routes.values() if row["reserved_at"] is not None]
        if sum(row["reserved_at"] > now - 60 for row in rows) >= rpm:
            return {"outcome": "rate"}
        spent = sum((row["cost"] if row["cost"] is not None else row["reserved"]) for row in rows
                    if datetime.fromtimestamp(row["reserved_at"], timezone.utc).date() == today)
        if spent + Decimal(ceiling) > Decimal(daily_cap):
            return {"outcome": "daily_cap"}
        row = self.routes[key]
        row.update(reserved=Decimal(ceiling), reserved_at=now)
        return {"outcome": "allowed"}

    async def route_finish(self, key, fingerprint, decision, cost):
        row = self.routes.get(key)
        if row is None or row["fingerprint"] != fingerprint:
            return {"outcome": "conflict"}
        if row["decision"] is None:
            row["decision"] = decision
        if cost is not None:
            row["cost"] = Decimal(cost)
        elif row["reserved_at"] is not None and row["cost"] is None:
            # A call that failed or timed out is kept at its reservation: the provider may still bill it.
            row["cost"] = row["reserved"]
        return {"outcome": "stored", "decision": row["decision"]}

    async def route_get(self, key):
        row = self.routes.get(key)
        return row and row["decision"]

    async def route_rebind(self, key, provider):
        """Before admission only, a routed request may move to another candidate's processor."""
        if key in self.sealed_keys:
            return "sealed"
        if self.keys.get(key):
            return "conflict"
        decision = (self.routes.get(key) or {}).get("decision") or {}
        if provider not in {candidate["provider"] for candidate in decision.get("candidates", ())}:
            return "conflict"
        self.processors[key] = provider
        return "selected"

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
        self.route_url = settings.supabase_url + "/rest/v1/rpc/resolty_gateway_route"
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

    async def route_call(self, operation, args):
        try:
            response = await self.client.post(
                self.route_url, headers=self.headers, timeout=3,
                json={"operation": operation, "args": args},
            )
            response.raise_for_status()
            return read_json(response.content)
        except (httpx.HTTPError, ValueError):
            raise GatewayError(503, "ledger_unavailable", "The routing ledger is unavailable.") from None

    async def route_begin(self, key, fingerprint, stale_seconds):
        return await self.route_call("begin", {"key": key, "fingerprint": fingerprint, "stale_seconds": stale_seconds})

    async def route_reserve(self, key, ceiling, daily_cap, rpm):
        return await self.route_call("reserve", {"key": key, "ceiling": str(ceiling), "daily_cap": str(daily_cap), "rpm": rpm})

    async def route_finish(self, key, fingerprint, decision, cost):
        return await self.route_call("finish", {"key": key, "fingerprint": fingerprint, "decision": decision,
                                                "cost": None if cost is None else str(cost)})

    async def route_get(self, key):
        return await self.route_call("get", {"key": key})

    async def route_rebind(self, key, provider):
        return await self.route_call("rebind", {"key": key, "provider": provider})
