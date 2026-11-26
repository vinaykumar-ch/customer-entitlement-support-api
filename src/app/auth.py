"""OAuth2 bearer-JWT authentication, scope checks, delegated (agent) identity, rate limiting.

Locally tokens are HS256-signed by scripts/mint_token.py (stand-in for the OIDC IdP).
Production: RS256/ES256 verified against the IdP JWKS (kid rotation), same claim checks.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import jwt
from fastapi import Depends, Request

from .config import settings
from .errors import ProblemException
from .ratelimit import RateLimiter

ALL_SCOPES = {
    "cases:read",
    "cases:comment",
    "cases:escalate",
    "customers:read",
    "customers:financials:read",
    "webhooks:manage",
}

rate_limiter = RateLimiter(settings.rate_limit_per_min, settings.agent_rate_limit_per_min)


@dataclass(frozen=True)
class Principal:
    sub: str                    # the human user (or service client for client-credentials)
    client_id: str              # OAuth client that obtained the token
    scopes: frozenset[str] = field(default_factory=frozenset)
    agent: str | None = None    # act.sub - AI agent acting on behalf of `sub` (RFC 8693)

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def _unauthorized(detail: str) -> ProblemException:
    return ProblemException(
        401, "unauthorized", detail, headers={"WWW-Authenticate": 'Bearer realm="customer-platform-api"'}
    )


def decode_token(token: str) -> Principal:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=["HS256"],  # never accept "none" / alg confusion
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            leeway=30,
        )
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Token expired")
    except jwt.PyJWTError as e:
        raise _unauthorized(f"Invalid token: {e.__class__.__name__}")
    scopes = frozenset(str(claims.get("scope", "")).split()) & ALL_SCOPES
    act = claims.get("act") or {}
    return Principal(
        sub=str(claims["sub"]),
        client_id=str(claims.get("client_id") or claims.get("azp") or "unknown"),
        scopes=scopes,
        agent=act.get("sub") if isinstance(act, dict) else None,
    )


def authenticate(request: Request) -> Principal:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized("Missing bearer token")
    principal = decode_token(token.strip())
    request.state.principal = principal

    decision = rate_limiter.check(principal.client_id, principal.agent)
    request.state.rate = decision
    if not decision.allowed:
        raise ProblemException(
            429,
            "rate-limited",
            f"Rate limit of {decision.limit}/min exceeded for {'agent ' + principal.agent if principal.agent else 'client'}",
            headers={
                "Retry-After": str(decision.retry_after_s),
                "RateLimit-Limit": str(decision.limit),
                "RateLimit-Remaining": "0",
                "RateLimit-Reset": str(decision.reset_s),
            },
        )
    return principal


def require_scopes(*required: str):
    def dep(principal: Principal = Depends(authenticate)) -> Principal:
        missing = [s for s in required if not principal.has(s)]
        if missing:
            raise ProblemException(403, "forbidden", f"Missing required scope(s): {', '.join(missing)}")
        return principal

    return dep
