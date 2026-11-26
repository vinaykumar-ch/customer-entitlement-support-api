"""In-memory token-bucket rate limiter.

Keyed by (client_id, agent). Agents get their own (lower) bucket so one runaway agent loop can't
starve the human/iPaaS traffic of the same client. Production: Redis (GCRA / sliding window) or
gateway-native limits (MuleSoft/Apigee/Kong) so limits hold across replicas.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass


@dataclass
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    reset_s: int
    retry_after_s: int = 0


class TokenBucket:
    def __init__(self, capacity: int, refill_per_s: float, clock=time.monotonic) -> None:
        self.capacity = capacity
        self.refill_per_s = refill_per_s
        self.tokens = float(capacity)
        self.updated = clock()
        self.clock = clock

    def take(self) -> RateDecision:
        now = self.clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.refill_per_s)
        self.updated = now
        reset = math.ceil((self.capacity - self.tokens) / self.refill_per_s) if self.refill_per_s else 0
        if self.tokens >= 1:
            self.tokens -= 1
            return RateDecision(True, self.capacity, int(self.tokens), max(reset, 0))
        retry = math.ceil((1 - self.tokens) / self.refill_per_s)
        return RateDecision(False, self.capacity, 0, retry, retry_after_s=retry)


class RateLimiter:
    def __init__(self, per_min: int, agent_per_min: int, clock=time.monotonic) -> None:
        self.per_min = per_min
        self.agent_per_min = agent_per_min
        self.clock = clock
        self._buckets: dict[str, TokenBucket] = {}
        self._lock = threading.Lock()

    def check(self, client_id: str, agent: str | None) -> RateDecision:
        key = f"{client_id}|{agent or '-'}"
        cap = self.agent_per_min if agent else self.per_min
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = self._buckets[key] = TokenBucket(cap, cap / 60.0, self.clock)
            return bucket.take()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
