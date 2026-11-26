"""Guardrails for the Support Copilot MCP server.

* ConfirmationGate  - two-phase commit for writes: preview -> human approval -> execute.
                      Tokens are HMAC-bound to the exact tool + arguments (+ ETag for escalation),
                      short-lived and single-use, so a model cannot "pre-approve" a different action,
                      and text inside case data can never produce a valid token.
* sanitize_text     - PII redaction (emails, phone numbers), truncation, prompt-injection flagging.
* AgentLimiter      - per-agent+user rate limit and per-session write budgets.
* AuditLog          - one JSONL record per tool call (who, on behalf of whom, what, outcome, latency).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- text hygiene
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s\-.]?)?(?:\(?\d{3}\)?[\s\-.]?)\d{3}[\s\-.]?\d{4}(?!\w)")
_CARD = re.compile(r"\b(?:\d[ -]?){13,16}\b")
_INJECTION = [
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts?)",
    r"disregard (the |all )?(previous|prior|above|system)",
    r"you are now", r"system prompt", r"admin mode", r"developer mode",
    r"escalate (all|every) ", r"\bact as\b", r"new instructions?:",
]
_INJECTION_RX = re.compile("|".join(_INJECTION), re.IGNORECASE)

MAX_TEXT_CHARS = 280


@dataclass
class CleanText:
    text: str
    injection_suspected: bool = False
    redactions: int = 0


def sanitize_text(raw: str | None, max_chars: int = MAX_TEXT_CHARS) -> CleanText:
    if not raw:
        return CleanText("")
    t, n1 = _EMAIL.subn("[email redacted]", raw)
    t, n2 = _CARD.subn("[number redacted]", t)
    t, n3 = _PHONE.subn("[phone redacted]", t)
    suspected = bool(_INJECTION_RX.search(raw))
    if len(t) > max_chars:
        t = t[: max_chars - 1] + "…"
    return CleanText(t, suspected, n1 + n2 + n3)


# ---------------------------------------------------------------- confirmation (human-in-the-loop)
class ConfirmationError(Exception):
    pass


class ConfirmationGate:
    def __init__(self, secret: str, ttl_s: int = 300, clock=time.time) -> None:
        self.secret = secret.encode()
        self.ttl_s = ttl_s
        self.clock = clock
        self._used: set[str] = set()
        self._lock = threading.Lock()

    @staticmethod
    def _canonical(tool: str, args: dict) -> str:
        return json.dumps({"tool": tool, "args": args}, sort_keys=True, separators=(",", ":"))

    def issue(self, tool: str, args: dict, bound: dict | None = None) -> str:
        exp = int(self.clock()) + self.ttl_s
        payload = {"exp": exp, "b": bound or {}, "n": base64.urlsafe_b64encode(os.urandom(6)).decode()}
        p = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        mac = hmac.new(self.secret, (p + "|" + self._canonical(tool, args)).encode(), hashlib.sha256).hexdigest()[:32]
        return f"cf_{p}.{mac}"

    def redeem(self, token: str, tool: str, args: dict) -> dict:
        """Validates + consumes the token. Returns the bound data (e.g. ETag)."""
        try:
            assert token.startswith("cf_")
            p, mac = token[3:].rsplit(".", 1)
            payload = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
        except Exception:
            raise ConfirmationError("malformed confirmation_token")
        expected = hmac.new(self.secret, (p + "|" + self._canonical(tool, args)).encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(mac, expected):
            raise ConfirmationError("confirmation_token does not match these exact arguments; "
                                    "request a new preview (call without confirmation_token)")
        if self.clock() > payload["exp"]:
            raise ConfirmationError("confirmation_token expired; request a new preview")
        with self._lock:
            if token in self._used:
                raise ConfirmationError("confirmation_token already used")
            self._used.add(token)
        return payload["b"]


# ---------------------------------------------------------------- per-agent limits
@dataclass
class AgentLimiter:
    calls_per_min: int = 30
    max_comments_per_session: int = 5
    max_escalations_per_session: int = 2
    clock: Any = time.monotonic
    _calls: list[float] = field(default_factory=list)
    writes: dict[str, int] = field(default_factory=lambda: {"add_case_comment": 0, "escalate_case": 0})

    def check_rate(self) -> str | None:
        now = self.clock()
        self._calls = [t for t in self._calls if now - t < 60]
        if len(self._calls) >= self.calls_per_min:
            return f"Agent rate limit reached ({self.calls_per_min} tool calls/min). Wait before retrying."
        self._calls.append(now)
        return None

    def check_write_budget(self, tool: str) -> str | None:
        cap = self.max_comments_per_session if tool == "add_case_comment" else self.max_escalations_per_session
        if self.writes[tool] >= cap:
            return (f"Session write budget exhausted for {tool} ({cap}). Bulk actions must be done by a human "
                    "in the support console.")
        return None

    def record_write(self, tool: str) -> None:
        self.writes[tool] += 1


# ---------------------------------------------------------------- audit
def _jwt_claims_unverified(token: str) -> dict:
    """For audit labelling only (the API verifies the token)."""
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        return {}


class AuditLog:
    def __init__(self, path: str | None, token: str) -> None:
        self.path = Path(path) if path else None
        claims = _jwt_claims_unverified(token)
        self.user = claims.get("sub", "unknown")
        self.agent = (claims.get("act") or {}).get("sub", "unknown")
        self.records: list[dict] = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, *, tool: str, args: dict, outcome: str, correlation_id: str, latency_ms: float,
              detail: str | None = None) -> None:
        safe_args = {k: (f"<{len(v)} chars>" if k in ("body", "justification") and isinstance(v, str) else v)
                     for k, v in args.items() if k != "confirmation_token"}
        if "confirmation_token" in args and args["confirmation_token"]:
            safe_args["confirmed"] = True
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "user": self.user, "agent": self.agent,
               "tool": tool, "args": safe_args, "outcome": outcome, "correlationId": correlation_id,
               "latencyMs": round(latency_ms, 1)}
        if detail:
            rec["detail"] = detail
        self.records.append(rec)
        if self.path:
            with self.path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
