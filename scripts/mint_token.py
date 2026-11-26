#!/usr/bin/env python3
"""Dev-only stand-in for the corporate OIDC IdP. Mints HS256 JWTs for demo personas.

Stdlib only (runs on the host with any Python 3.8+ and inside containers).

  python3 scripts/mint_token.py --persona support_agent
  python3 scripts/mint_token.py --persona support_agent --agent support-copilot   # delegated token

--agent simulates RFC 8693 token exchange: the resulting token keeps the HUMAN as `sub`, records
the agent in `act.sub`, and its scopes are the INTERSECTION of the user's scopes and the agent's
allowed scopes (the agent can never do more than the user, and never more than it is allowed).
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time

PERSONAS = {
    # Support engineer: reads cases/customers, can comment and escalate, NO financial data
    "support_agent": {"sub": "jdoe", "client_id": "support-console",
                      "scope": "cases:read cases:comment cases:escalate customers:read"},
    # Finance analyst: customer view incl. ARR, read-only cases
    "finance_analyst": {"sub": "fmiller", "client_id": "finance-portal",
                        "scope": "customers:read customers:financials:read cases:read"},
    # Customer success: read-only
    "cs_readonly": {"sub": "asmith", "client_id": "cs-dashboard", "scope": "cases:read customers:read"},
    # iPaaS integration (client-credentials): sync + webhook management
    "mulesoft": {"sub": "svc-mulesoft", "client_id": "mulesoft-sync",
                 "scope": "cases:read cases:comment customers:read webhooks:manage"},
    # contract fuzzing / admin (dev only)
    "fuzzer": {"sub": "svc-fuzzer", "client_id": "schemathesis",
               "scope": "cases:read cases:comment cases:escalate customers:read customers:financials:read webhooks:manage"},
}

# Ceiling of what each AI agent may ever be delegated (configured per agent in the IdP)
AGENT_ALLOWED = {
    "support-copilot": {"cases:read", "cases:comment", "cases:escalate", "customers:read"},
}


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def mint(persona: str, agent: str = None, ttl: int = 8 * 3600, secret: str = None) -> str:
    p = PERSONAS[persona]
    secret = secret or os.environ.get("JWT_SECRET", "dev-only-not-a-secret-change-me")
    now = int(time.time())
    scopes = set(p["scope"].split())
    claims = {
        "iss": "https://idp.example.internal",
        "aud": "customer-platform-api",
        "sub": p["sub"],
        "client_id": p["client_id"],
        "iat": now,
        "exp": now + ttl,
    }
    if agent:
        if agent not in AGENT_ALLOWED:
            raise SystemExit(f"unknown agent {agent}; known: {list(AGENT_ALLOWED)}")
        scopes &= AGENT_ALLOWED[agent]
        claims["act"] = {"sub": agent}
        claims["client_id"] = agent
    claims["scope"] = " ".join(sorted(scopes))
    header = {"alg": "HS256", "typ": "JWT"}
    signing_input = b64(json.dumps(header, separators=(",", ":")).encode()) + "." + \
        b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return signing_input + "." + b64(sig)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--persona", default="support_agent", choices=sorted(PERSONAS))
    ap.add_argument("--agent", default=None)
    ap.add_argument("--ttl", type=int, default=8 * 3600)
    a = ap.parse_args()
    sys.stdout.write(mint(a.persona, a.agent, a.ttl) + "\n")
