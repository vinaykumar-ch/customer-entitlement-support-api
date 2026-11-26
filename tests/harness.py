"""Shared test harness: the whole system in-process.

platform API --(httpx.ASGITransport)--> mock upstreams app
dispatcher   --(httpx.ASGITransport)--> reference webhook receiver app

No sockets, no docker, deterministic. Every response obtained through the `api` fixture is
validated against openapi.yaml (contract test on every call).
"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "scripts", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from app import auth  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from contract.spec import assert_response_conforms  # noqa: E402
from mint_token import mint  # noqa: E402
from mocks.app import app as mocks_app, state as mock_state  # noqa: E402
from receiver import app as receiver_module  # noqa: E402

RECEIVER_URL = "http://receiver/webhooks/case-escalated"


class _HostRouter(httpx.AsyncBaseTransport):
    """Route by host: receiver host -> receiver app, everything else -> mocks app."""

    def __init__(self):
        self.mocks = httpx.ASGITransport(app=mocks_app)
        self.receiver = httpx.ASGITransport(app=receiver_module.app)

    async def handle_async_request(self, request):
        target = self.receiver if request.url.host == "receiver" else self.mocks
        return await target.handle_async_request(request)


def make_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        cases_url="http://mocks", entitlements_url="http://mocks", warehouse_url="http://mocks",
        db_path=str(tmp_path / "platform.db"),
        upstream_retries=1, retry_base_delay_s=0.0,
        breaker_failure_threshold=4, breaker_reset_s=60,
        entitlement_cache_ttl_s=0,  # always refetch so fault injection is visible
        webhook_seed_url=RECEIVER_URL, webhook_seed_secret="whsec_dev_receiver_secret",
        rate_limit_per_min=1000, agent_rate_limit_per_min=1000,
    )
    base.update(overrides)
    return Settings(**base)


class ContractCheckingClient:
    """TestClient wrapper that validates every response against the OpenAPI contract."""

    def __init__(self, client: TestClient, validate: bool = True):
        self.client = client
        self.validate = validate

    def request(self, method, url, **kw):
        r = self.client.request(method, url, **kw)
        if self.validate:
            assert_response_conforms(method, httpx.URL(url).path, r.status_code, r.headers, r.content)
        return r

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    @property
    def app(self):
        return self.client.app


def bearer(persona: str = "support_agent", agent: str | None = None, **kw) -> dict:
    return {"Authorization": f"Bearer {mint(persona, agent, **kw)}"}
