import asyncio

import httpx
import pytest

from app.resilience import CircuitBreaker, ResilientClient, UpstreamTimeout, UpstreamUnavailable


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_breaker_opens_after_threshold_and_half_opens_after_timeout():
    clock = FakeClock()
    b = CircuitBreaker("x", failure_threshold=3, reset_timeout_s=10, clock=clock)
    for _ in range(3):
        assert b.allow()
        b.record_failure()
    assert b.state == "open"
    assert not b.allow()
    clock.t = 10
    assert b.state == "half_open"
    assert b.allow()          # exactly one probe
    assert not b.allow()      # second concurrent probe rejected
    b.record_success()
    assert b.state == "closed"


def test_half_open_failure_reopens():
    clock = FakeClock()
    b = CircuitBreaker("x", failure_threshold=1, reset_timeout_s=5, clock=clock)
    b.record_failure()
    clock.t = 5
    assert b.allow()
    b.record_failure()
    assert b.state == "open"


def _client(handler, *, retries=2, threshold=10):
    c = httpx.AsyncClient(base_url="http://up", transport=httpx.MockTransport(handler))
    return ResilientClient("up", c, CircuitBreaker("up", threshold, 30), retries=retries, base_delay_s=0)


def test_retries_idempotent_call_then_succeeds():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503 if len(calls) < 3 else 200, json={"ok": True})

    r = asyncio.run(_client(handler).request("GET", "/x", idempotent=True))
    assert r.status_code == 200 and len(calls) == 3


def test_non_idempotent_call_is_not_retried():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500)

    with pytest.raises(UpstreamUnavailable):
        asyncio.run(_client(handler).request("POST", "/x", idempotent=False))
    assert len(calls) == 1


def test_timeout_maps_to_upstream_timeout():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(UpstreamTimeout):
        asyncio.run(_client(handler, retries=0).request("GET", "/x", idempotent=True))


def test_4xx_is_returned_and_not_a_breaker_failure():
    rc = _client(lambda req: httpx.Response(404), threshold=1)
    r = asyncio.run(rc.request("GET", "/x", idempotent=True))
    assert r.status_code == 404 and rc.breaker.state == "closed"


def test_open_breaker_fails_fast_without_calling_upstream():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(500)

    rc = _client(handler, retries=0, threshold=2)
    for _ in range(2):
        with pytest.raises(UpstreamUnavailable):
            asyncio.run(rc.request("GET", "/x", idempotent=True))
    with pytest.raises(UpstreamUnavailable, match="circuit open"):
        asyncio.run(rc.request("GET", "/x", idempotent=True))
    assert len(calls) == 2


def test_correlation_id_is_propagated():
    seen = {}

    def handler(req):
        seen["cid"] = req.headers.get("x-correlation-id")
        return httpx.Response(200)

    from app.logging import correlation_id_var

    async def go():
        correlation_id_var.set("abc-123")
        await _client(handler).request("GET", "/x", idempotent=True)

    asyncio.run(go())
    assert seen["cid"] == "abc-123"
