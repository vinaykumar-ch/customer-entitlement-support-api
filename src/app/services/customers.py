"""Aggregated customer view with partial-failure handling and field-level authorization."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from ..auth import Principal
from ..errors import ProblemException
from ..logging import get_logger
from ..resilience import UpstreamError
from .common import Deps, upstream_problem

log = get_logger("app.services.customers")

OPEN_STATUSES = {"open", "in_progress", "pending_customer"}
FINANCIAL_FIELDS = {"arrUsd": "customers:financials:read"}


async def get_customer(deps: Deps, account_id: str, principal: Principal) -> dict:
    # Fan out to all three systems concurrently; only entitlement is mandatory.
    ent_res, usage_res, cases_res = await asyncio.gather(
        deps.entitlements.get(account_id),
        deps.usage.recent(account_id),
        deps.cases.list_cases(),
        return_exceptions=True,
    )

    if isinstance(ent_res, UpstreamError):
        raise upstream_problem(ent_res, deps.breakers)
    if isinstance(ent_res, BaseException):
        raise ent_res
    ent, freshness = ent_res
    if ent is None:
        raise ProblemException(404, "not-found", f"Customer {account_id} not found")

    degraded: list[str] = []
    sources = {"entitlement": freshness, "usage": "ok", "cases": "ok"}

    usage = None
    if isinstance(usage_res, BaseException):
        log.warning("usage unavailable, returning degraded customer view", fields={"error": str(usage_res)})
        sources["usage"] = "unavailable"
        degraded.append("usage")
    elif not usage_res:
        sources["usage"] = "no_data"
    else:
        latest = usage_res[0]
        prev = usage_res[1] if len(usage_res) > 1 else None
        change = round((latest.protected_tb - prev.protected_tb) / prev.protected_tb * 100, 1) if prev and prev.protected_tb else None
        usage = {
            "latestMonth": latest.month,
            "protectedTb": latest.protected_tb,
            "apiCalls": latest.api_calls,
            "activeUsers": latest.active_users,
            "protectedTbChangePct": change,
            "monthsAvailable": len(usage_res),
        }

    case_summary = None
    if isinstance(cases_res, BaseException):
        log.warning("case system unavailable, returning degraded customer view", fields={"error": str(cases_res)})
        sources["cases"] = "unavailable"
        degraded.append("cases")
    else:
        by_p = {"P1": 0, "P2": 0, "P3": 0, "P4": 0}
        for c in cases_res:
            if c.account_id == account_id and c.status in OPEN_STATUSES:
                by_p[c.priority] = by_p.get(c.priority, 0) + 1
        case_summary = {"openTotal": sum(by_p.values()), "openByPriority": by_p}

    today = datetime.now(timezone.utc).date()
    body: dict = {
        "id": ent.account_id,
        "name": ent.name,
        "supportTier": ent.support_tier,
        "contract": {"renewalDate": ent.renewal_date.isoformat(), "daysToRenewal": (ent.renewal_date - today).days},
        "arrUsd": ent.arr_usd,
        "usage": usage,
        "caseSummary": case_summary,
        "sources": sources,
        "degraded": bool(degraded) or freshness == "stale",
        "degradedSources": degraded + (["entitlement"] if freshness == "stale" else []),
    }
    # field-level authorization: drop fields the caller is not entitled to and say so
    redacted = [f for f, scope in FINANCIAL_FIELDS.items() if not principal.has(scope)]
    for f in redacted:
        body.pop(f, None)
    body["redactedFields"] = redacted
    return body
