"""Slots on Resolty's own inference server, shared fairly by every Router instance.

Vercel runs many Router instances, so a semaphore in one process limits nothing. Each generation instead holds
a lease row in the shared Supabase ledger (sql/local_capacity.sql), taken and released under one advisory lock:

- at most `max_concurrent` active leases in total, and `max_per_subject` for one member;
- a bounded queue: a request that finds every slot busy waits in line, oldest first, for `queue_seconds`;
  a waiting member whose own limit is reached never holds up the members behind them;
- leases expire: an active lease after the longest possible generation, a queued one a few seconds after its
  instance stops checking in, so a crash, timeout or disconnect can never keep a slot;
- optional daily quotas per member (requests and tokens), counted only for requests that get a slot.

A subject is an opaque hash of the member that the App sends; the Router never sees who it is.
"""
import asyncio
import re
import time
from datetime import datetime, timezone

import httpx

from protocol import GatewayError, read_json

SUBJECT = re.compile(r"[a-f0-9]{32,64}")
# How long a queued request stays in line after its instance last checked in.
QUEUE_HEARTBEAT_SECONDS = 6
POLL_SECONDS = 0.5



def full():
    return GatewayError(503, "local_capacity_full", "Resolty's free model is at capacity. Try again shortly.",
                        {"Retry-After": "10"}, safe_release=True)


def quota():
    return GatewayError(429, "local_quota_exceeded", "The daily allowance for Resolty's free model is used up.",
                        safe_release=True)


def limits(local):
    return {"global": local.max_concurrent, "per_subject": local.max_per_subject, "queue": local.queue,
            "lease_seconds": local.lease_seconds, "queue_seconds": QUEUE_HEARTBEAT_SECONDS,
            "daily_requests": local.daily_requests, "daily_tokens": local.daily_tokens}


class MemoryCapacity:
    """The same rules in one process: for local development and tests only."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.leases = {}
        self.usage = {}
        self.sequence = 0

    def _expire(self, now):
        for lease, row in list(self.leases.items()):
            if row["expires"] <= now:
                del self.leases[lease]

    async def acquire(self, lease, subject, args):
        now = self.clock()
        self._expire(now)
        row = self.leases.get(lease)
        if row and row["state"] == "active":
            return {"outcome": "acquired"}
        day = datetime.now(timezone.utc).date().isoformat()
        used = self.usage.get((subject, day), {"requests": 0, "tokens": 0})
        if row is None and ((args["daily_requests"] and used["requests"] >= args["daily_requests"])
                            or (args["daily_tokens"] and used["tokens"] >= args["daily_tokens"])):
            return {"outcome": "quota"}
        active = [item for item in self.leases.values() if item["state"] == "active"]
        busy = {}
        for item in active:
            busy[item["subject"]] = busy.get(item["subject"], 0) + 1
        created = row["created"] if row else float("inf")
        ahead = [item for item in self.leases.values() if item["state"] == "queued" and item["created"] < created
                 and busy.get(item["subject"], 0) < args["per_subject"]]
        if len(active) < args["global"] and busy.get(subject, 0) < args["per_subject"] and not ahead:
            self.sequence += 1
            self.leases[lease] = {"subject": subject, "state": "active", "created": created if row else self.sequence,
                                  "expires": now + args["lease_seconds"]}
            used = {**used, "requests": used["requests"] + 1}
            self.usage[(subject, day)] = used
            return {"outcome": "acquired"}
        if row:
            row["expires"] = now + args["queue_seconds"]
            position = 1 + sum(item["state"] == "queued" and item["created"] < row["created"] for item in self.leases.values())
            return {"outcome": "queued", "position": position}
        queued = [item for item in self.leases.values() if item["state"] == "queued"]
        if len(queued) >= args["queue"] or sum(item["subject"] == subject for item in queued) >= args["per_subject"]:
            return {"outcome": "full"}
        self.sequence += 1
        self.leases[lease] = {"subject": subject, "state": "queued", "created": self.sequence,
                              "expires": now + args["queue_seconds"]}
        return {"outcome": "queued", "position": len(queued) + 1}

    async def release(self, lease, tokens):
        row = self.leases.pop(lease, None)
        if row and row["state"] == "active" and tokens:
            day = datetime.now(timezone.utc).date().isoformat()
            used = self.usage.get((row["subject"], day), {"requests": 0, "tokens": 0})
            self.usage[(row["subject"], day)] = {**used, "tokens": used["tokens"] + tokens}
        return {"outcome": "released" if row else "missing"}

    async def status(self):
        self._expire(self.clock())
        rows = list(self.leases.values())
        return {"active": sum(row["state"] == "active" for row in rows),
                "queued": sum(row["state"] == "queued" for row in rows)}


class SupabaseCapacity:
    def __init__(self, client, settings):
        self.client = client
        self.url = settings.supabase_url + "/rest/v1/rpc/resolty_gateway_local"
        self.headers = {"apikey": settings.supabase_key}
        if not settings.supabase_key.startswith("sb_secret_"):
            self.headers["Authorization"] = f"Bearer {settings.supabase_key}"

    async def call(self, operation, args):
        try:
            response = await self.client.post(self.url, headers=self.headers, timeout=4,
                                              json={"operation": operation, "args": args})
            response.raise_for_status()
            result = read_json(response.content)
        except (httpx.HTTPError, ValueError):
            raise GatewayError(503, "local_capacity_unavailable", "The free model's capacity check is unavailable.",
                               safe_release=True) from None
        if not isinstance(result, dict):
            raise GatewayError(503, "local_capacity_unavailable", "The free model's capacity check is unavailable.",
                               safe_release=True)
        return result

    async def acquire(self, lease, subject, args):
        return await self.call("acquire", {"lease": lease, "subject": subject, **args})

    async def release(self, lease, tokens):
        return await self.call("release", {"lease": lease, "tokens": tokens})

    async def status(self):
        return await self.call("status", {})


async def acquire(capacity, local, lease, subject):
    """Wait in line for a slot until `queue_seconds` pass. Returns the seconds spent waiting.

    Raises a safe-release GatewayError when the queue is full, the member's quota is used up, or no slot freed in
    time; a queued entry left behind expires on its own within seconds.
    """
    args = limits(local)
    started = time.monotonic()
    deadline = started + local.queue_seconds
    while True:
        result = await capacity.acquire(lease, subject, args)
        outcome = result.get("outcome")
        if outcome == "acquired":
            return time.monotonic() - started
        if outcome == "quota":
            raise quota()
        if outcome != "queued" or time.monotonic() + POLL_SECONDS > deadline:
            if outcome == "queued":
                await release_quietly(capacity, lease, 0)
            raise full()
        await asyncio.sleep(POLL_SECONDS)


async def release_quietly(capacity, lease, tokens):
    try:
        await capacity.release(lease, tokens)
    except GatewayError:
        # The lease expires on its own; a missed release only delays the next request by the lease time.
        pass
