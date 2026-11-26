"""Runtime configuration (12-factor: everything from environment variables)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    # upstreams
    cases_url: str = field(default_factory=lambda: _env("CASES_URL", "http://localhost:9000"))
    entitlements_url: str = field(default_factory=lambda: _env("ENTITLEMENTS_URL", "http://localhost:9000"))
    warehouse_url: str = field(default_factory=lambda: _env("WAREHOUSE_URL", "http://localhost:9000"))

    # resilience
    upstream_timeout_s: float = field(default_factory=lambda: float(_env("UPSTREAM_TIMEOUT_S", "2.0")))
    upstream_retries: int = field(default_factory=lambda: int(_env("UPSTREAM_RETRIES", "2")))
    retry_base_delay_s: float = field(default_factory=lambda: float(_env("RETRY_BASE_DELAY_S", "0.1")))
    breaker_failure_threshold: int = field(default_factory=lambda: int(_env("BREAKER_FAILURE_THRESHOLD", "5")))
    breaker_reset_s: float = field(default_factory=lambda: float(_env("BREAKER_RESET_S", "15")))
    entitlement_cache_ttl_s: float = field(default_factory=lambda: float(_env("ENTITLEMENT_CACHE_TTL_S", "60")))

    # store
    db_path: str = field(default_factory=lambda: _env("DB_PATH", "./data/platform.db"))

    # auth (dev signer stands in for the OIDC IdP; prod = RS256 + JWKS)
    jwt_secret: str = field(default_factory=lambda: _env("JWT_SECRET", "dev-only-not-a-secret-change-me"))
    jwt_issuer: str = field(default_factory=lambda: _env("JWT_ISSUER", "https://idp.example.internal"))
    jwt_audience: str = field(default_factory=lambda: _env("JWT_AUDIENCE", "customer-platform-api"))

    # rate limiting (token bucket per client+agent)
    rate_limit_per_min: int = field(default_factory=lambda: int(_env("RATE_LIMIT_PER_MIN", "120")))
    agent_rate_limit_per_min: int = field(default_factory=lambda: int(_env("AGENT_RATE_LIMIT_PER_MIN", "60")))

    # webhooks
    webhook_seed_url: str = field(default_factory=lambda: _env("WEBHOOK_SEED_URL", ""))
    webhook_seed_secret: str = field(default_factory=lambda: _env("WEBHOOK_SEED_SECRET", ""))
    webhook_max_attempts: int = field(default_factory=lambda: int(_env("WEBHOOK_MAX_ATTEMPTS", "6")))
    outbox_poll_s: float = field(default_factory=lambda: float(_env("OUTBOX_POLL_S", "1.0")))
    allow_insecure_webhooks: bool = field(default_factory=lambda: _env("ALLOW_INSECURE_WEBHOOKS", "true") == "true")

    problem_base: str = "https://api.example.internal/problems/"


settings = Settings()
