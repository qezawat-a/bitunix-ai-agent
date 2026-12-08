"""Async token buckets matching the official per-endpoint limits (req/sec per uid or per ip)."""
from __future__ import annotations

import asyncio
import time


class TokenBucket:
    """One request per token, refilled at the documented rate.

    Capacity is 1 by default on purpose: a bucket that starts full with a whole second's
    quota can emit ~2x the documented requests inside one wall-clock second (e.g. 18 at once
    for a 10 req/sec endpoint), which is what the official "N req/sec" limit forbids
    (error 10005 / 10006). With capacity 1 the rate is paced and never bursted.
    """

    def __init__(self, rate_per_sec: float, capacity: float | None = None, safety: float = 0.9):
        self.rate = max(rate_per_sec * safety, 0.5)
        self.capacity = 1.0 if capacity is None else capacity
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) / self.rate)


class RateLimiter:
    """One bucket per endpoint, using SPEC['rate_limit'] (per endpoint, per uid/ip).

    A request whose key is not a spec endpoint is looked up by its path, so the
    `raw_request` tool still respects the documented rate of a documented endpoint;
    the generic bucket is only used for paths that are not in the official spec.
    """

    def __init__(self, spec: dict, safety: float = 0.9):
        self.buckets = {k: TokenBucket(v["rate_limit"]["per_sec"], safety=safety) for k, v in spec.items() if v.get("rate_limit")}
        self.by_path = {v["path"]: self.buckets[k] for k, v in spec.items() if v.get("rate_limit") and k in self.buckets}
        self.default = TokenBucket(5, safety=safety)

    async def acquire(self, key: str, path: str | None = None) -> None:
        bucket = self.buckets.get(key) or self.by_path.get(path or "") or self.default
        await bucket.acquire()
