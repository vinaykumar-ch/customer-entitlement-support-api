from __future__ import annotations

from dataclasses import dataclass

from ..adapters.cases import CaseAdapter
from ..adapters.entitlements import EntitlementAdapter
from ..adapters.usage import UsageAdapter
from ..errors import ProblemException
from ..resilience import CircuitBreaker, UpstreamError
from ..store.db import Store


@dataclass
class Deps:
    cases: CaseAdapter
    entitlements: EntitlementAdapter
    usage: UsageAdapter
    store: Store
    breakers: dict[str, CircuitBreaker]


def upstream_problem(e: UpstreamError, breakers: dict[str, CircuitBreaker] | None = None) -> ProblemException:
    headers = {}
    if e.status == 503:
        br = (breakers or {}).get(e.upstream)
        headers["Retry-After"] = str(br.retry_after_s() if br and br.state == "open" else 5)
    return ProblemException(e.status, e.code, e.detail, upstream=e.upstream, headers=headers)
