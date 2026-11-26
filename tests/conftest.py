"""Pytest fixtures (helpers live in harness.py so tests and MCP evals can share them)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from harness import (  # noqa: F401
    ContractCheckingClient, _HostRouter, auth, create_app, make_settings, mock_state, receiver_module,
)


@pytest.fixture(autouse=True)
def _reset_state():
    mock_state.reset()
    auth.rate_limiter.reset()
    receiver_module.received.clear()
    receiver_module.rejected.clear()
    yield


@pytest.fixture
def make_api(tmp_path):
    clients = []

    def _make(**overrides) -> ContractCheckingClient:
        transport = _HostRouter()
        app = create_app(make_settings(tmp_path, **overrides), upstream_transport=transport,
                         webhook_transport=transport, start_dispatcher=False)
        tc = TestClient(app)
        tc.__enter__()
        clients.append(tc)
        return ContractCheckingClient(tc)

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def api(make_api) -> ContractCheckingClient:
    return make_api()


@pytest.fixture
def faults():
    def _set(**kw):
        mock_state.faults.update(kw)
    return _set
