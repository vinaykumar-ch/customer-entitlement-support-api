"""Resilient upstream calls: per-call timeout, bounded retries with exponential backoff + full
jitter (idempotent calls only), and a per-upstream circuit breaker.

Kept deliberately small and dependency-free so every line can be explained:

    CLOSED --(N consecutive failures)--> OPEN --(reset timeout elapsed)--> HALF_OPEN
       ^                                                                     |
       +----------------(trial call succeeds)--------------------------------+
                         (trial call fails) -> back to OPEN
"""
from __future__ import annotations

import asyncio
import random
import time
from typing import Any

import httpx

from .logging import correlation_id_var, get_logger

log = get_logger("app.resilience")


class UpstreamError(Exception):
    code = "upstream-unavailable"
    status = 503

    def __init__(self, upstream: str, detail: str) -> None:
        super().__init__(detail)
        self.upstream = upstream
        self.detail = detail


class UpstreamUnavailable(UpstreamError):
    pass


class UpstreamTimeout(UpstreamError):
    code = "upstream-timeout"
    status = 504


class UpstreamBadResponse(UpstreamError):
    code = "upstream-bad-response"
    status = 502


class CircuitBreaker:
    CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"

    def __init__(self, name: str, failure_threshold: int = 5, reset_timeout_s: float = 15.0, clock=time.monotonic):
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self.clock = clock
        self._state = self.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self) -> str:
        if self._state == self.OPEN and self.clock() - self._opened_at >= self.reset_timeout_s:
            self._state = self.HALF_OPEN
            self._trial_in_flight = False
        return self._state

    def allow(self) -> bool:
        s = self.state
        if s == self.CLOSED:
            return True
        if s == self.HALF_OPEN and not self._trial_in_flight:
            self._trial_in_flight = True  # let exactly one probe through
            return True
        return False

    def record_success(self) -> None:
        if self._state != self.CLOSED:
            log.info("circuit closed", fields={"upstream": self.name})
        self._state = self.CLOSED
        self._failures = 0
        self._trial_in_flight = False

    def record_failure(self) -> None:
        self._failures += 1
        if self._state == self.HALF_OPEN or self._failures >= self.failure_threshold:
            if self._state != self.OPEN:
                log.warning("circuit opened", fields={"upstream": self.name, "failures": self._failures})
            self._state = self.OPEN
            self._opened_at = self.clock()
            self._trial_in_flight = False

    def retry_after_s(self) -> int:
        return max(1, int(self.reset_timeout_s - (self.clock() - self._opened_at)))


class ResilientClient:
    """Wraps an httpx.AsyncClient for ONE upstream."""

    def __init__(
        self,
        name: str,
        client: httpx.AsyncClient,
        breaker: CircuitBreaker,
        *,
        timeout_s: float = 2.0,
        retries: int = 2,
        base_delay_s: float = 0.1,
    ) -> None:
        self.name = name
        self.client = client
        self.breaker = breaker
        self.timeout_s = timeout_s
        self.retries = retries
        self.base_delay_s = base_delay_s

    async def request(self, method: str, url: str, *, idempotent: bool, **kwargs: Any) -> httpx.Response:
        """Retries only when `idempotent` is True (GETs, read-only SQL, or writes carrying an
        idempotency key the upstream honours). 4xx responses are returned to the caller and do
        NOT count as breaker failures (they are the caller's problem, not upstream health)."""
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("X-Correlation-ID", correlation_id_var.get())
        attempts = 1 + (self.retries if idempotent else 0)
        last: UpstreamError | None = None

        for attempt in range(attempts):
            if not self.breaker.allow():
                raise UpstreamUnavailable(self.name, f"Upstream '{self.name}' is unavailable (circuit open)")
            started = time.perf_counter()
            try:
                resp = await self.client.request(method, url, headers=headers, timeout=self.timeout_s, **kwargs)
            except httpx.TimeoutException:
                self.breaker.record_failure()
                last = UpstreamTimeout(self.name, f"Upstream '{self.name}' timed out after {self.timeout_s}s")
            except httpx.TransportError as e:
                self.breaker.record_failure()
                last = UpstreamUnavailable(self.name, f"Upstream '{self.name}' connection error: {e.__class__.__name__}")
            else:
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                if resp.status_code >= 500 or resp.status_code == 429:
                    self.breaker.record_failure()
                    last = UpstreamUnavailable(self.name, f"Upstream '{self.name}' returned {resp.status_code}")
                else:
                    self.breaker.record_success()
                    log.info(
                        "upstream call",
                        fields={"upstream": self.name, "method": method, "url": url, "status": resp.status_code,
                                "ms": elapsed, "attempt": attempt + 1},
                    )
                    return resp

            log.warning(
                "upstream failure",
                fields={"upstream": self.name, "method": method, "url": url, "attempt": attempt + 1, "error": last.detail},
            )
            if attempt < attempts - 1:
                # exponential backoff with full jitter: sleep U(0, base * 2^attempt)
                await asyncio.sleep(random.uniform(0, self.base_delay_s * (2**attempt)))

        assert last is not None
        raise last
