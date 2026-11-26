"""Platform API application factory."""
from __future__ import annotations

import re
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request

from .adapters.cases import CaseAdapter
from .adapters.entitlements import EntitlementAdapter
from .adapters.usage import UsageAdapter
from .config import Settings, settings as default_settings
from .errors import ProblemException, install_error_handlers, problem_response
from .logging import configure_logging, correlation_id_var, get_logger
from .resilience import CircuitBreaker, ResilientClient
from .routers import cases, customers, webhooks
from .services.common import Deps
from .services.webhooks import WebhookDispatcher, create_subscription
from .store.db import Store

log = get_logger("app.access")
_CID = re.compile(r"^[A-Za-z0-9_\-.:]{1,128}$")


def create_app(
    settings: Settings = default_settings,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
    start_dispatcher: bool = True,
) -> FastAPI:
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        breakers: dict[str, CircuitBreaker] = {}
        clients: list[httpx.AsyncClient] = []

        def resilient(name: str, base_url: str) -> ResilientClient:
            client = httpx.AsyncClient(base_url=base_url, transport=upstream_transport)
            clients.append(client)
            breakers[name] = CircuitBreaker(name, settings.breaker_failure_threshold, settings.breaker_reset_s)
            return ResilientClient(name, client, breakers[name], timeout_s=settings.upstream_timeout_s,
                                   retries=settings.upstream_retries, base_delay_s=settings.retry_base_delay_s)

        store = Store(settings.db_path)
        deps = Deps(
            cases=CaseAdapter(resilient("cases", settings.cases_url)),
            entitlements=EntitlementAdapter(resilient("entitlements", settings.entitlements_url),
                                            ttl_s=settings.entitlement_cache_ttl_s),
            usage=UsageAdapter(resilient("usage", settings.warehouse_url)),
            store=store,
            breakers=breakers,
        )
        app.state.deps = deps

        if settings.webhook_seed_url and not any(
            s["url"] == settings.webhook_seed_url for s in store.list_subscriptions()
        ):
            create_subscription(store, settings.webhook_seed_url, ["case.escalated"], "seeded demo receiver",
                                "system", secret=settings.webhook_seed_secret or None)

        wh_client = httpx.AsyncClient(transport=webhook_transport)
        clients.append(wh_client)
        dispatcher = WebhookDispatcher(store, wh_client, settings.webhook_max_attempts, settings.outbox_poll_s)
        app.state.dispatcher = dispatcher
        if start_dispatcher:
            dispatcher.start()
        try:
            yield
        finally:
            await dispatcher.stop()
            for c in clients:
                await c.aclose()

    app = FastAPI(
        title="Customer Entitlement & Support Case API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs",
        openapi_url="/openapi-generated.json",  # the contract of record is /openapi.yaml (contract-first)
    )
    install_error_handlers(app)

    @app.middleware("http")
    async def correlation_and_access_log(request: Request, call_next):
        incoming = request.headers.get("x-correlation-id", "")
        cid = incoming if _CID.match(incoming) else uuid.uuid4().hex
        token = correlation_id_var.set(cid)
        started = time.perf_counter()
        try:
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled error")
                response = problem_response(request, ProblemException(500, "internal-error", "Unexpected error"))
            response.headers["X-Correlation-ID"] = cid
            rate = getattr(request.state, "rate", None)
            if rate is not None and "RateLimit-Limit" not in response.headers:
                response.headers["RateLimit-Limit"] = str(rate.limit)
                response.headers["RateLimit-Remaining"] = str(rate.remaining)
                response.headers["RateLimit-Reset"] = str(rate.reset_s)
            principal = getattr(request.state, "principal", None)
            log.info(
                "request",
                fields={
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "ms": round((time.perf_counter() - started) * 1000, 1),
                    "sub": principal.sub if principal else None,
                    "agent": principal.agent if principal else None,
                    "clientId": principal.client_id if principal else None,
                },
            )
            return response
        finally:
            correlation_id_var.reset(token)

    app.include_router(customers.router)
    app.include_router(cases.router)
    app.include_router(webhooks.router)

    @app.get("/health/live", tags=["Health"])
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready", tags=["Health"])
    async def ready(request: Request):
        breakers = request.app.state.deps.breakers
        return {"status": "ok", "upstreams": {k: b.state for k, b in breakers.items()}}

    @app.get("/openapi.yaml", include_in_schema=False)
    async def contract():
        from pathlib import Path

        from fastapi.responses import FileResponse

        for p in (Path("/app/openapi.yaml"), Path(__file__).resolve().parents[2] / "openapi.yaml"):
            if p.exists():
                return FileResponse(p, media_type="application/yaml")
        raise ProblemException(404, "not-found", "contract not bundled")

    return app


app = create_app()
