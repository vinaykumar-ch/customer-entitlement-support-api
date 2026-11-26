from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..adapters.common import normalize_account_id
from ..auth import Principal, require_scopes
from ..errors import ProblemException
from ..services import cases as svc

router = APIRouter(prefix="/v1/cases", tags=["Cases"])

STATUSES = {"open", "in_progress", "pending_customer", "resolved", "closed"}
PRIORITIES = {"P1", "P2", "P3", "P4"}
TIERS = {"Platinum", "Gold", "Silver", "Bronze"}
CASE_ID = r"^CS-[0-9]{3,10}$"


class NewComment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(..., min_length=1, max_length=4000)
    visibility: Literal["internal", "public"] = "internal"


class EscalationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Literal["customer_impact", "sla_breach_risk", "renewal_risk", "security_incident", "executive_request"]
    justification: Optional[str] = Field(None, min_length=20, max_length=1000)


def _multi(name: str, values: list[str] | None, allowed: set[str]) -> list[str] | None:
    """Accept both `?status=open,in_progress` and `?status=open&status=in_progress`."""
    if not values:
        return None
    flat = [v.strip() for raw in values for v in raw.split(",") if v.strip()]
    bad = [v for v in flat if v not in allowed]
    if bad:
        raise ProblemException(400, "validation-error", f"Invalid value(s) for {name}",
                               errors=[{"location": f"query.{name}",
                                        "message": f"{v!r} is not one of {sorted(allowed)}"} for v in bad])
    return flat


@router.get("")
async def list_cases(
    request: Request,
    status: Optional[list[str]] = Query(None),
    priority: Optional[list[str]] = Query(None),
    accountId: Optional[str] = Query(None, pattern=r"^ACC-[0-9]{1,6}$"),
    escalated: Optional[bool] = Query(None),
    openedBefore: Optional[datetime] = Query(None),
    openedAfter: Optional[datetime] = Query(None),
    customerTier: Optional[list[str]] = Query(None),
    renewalWithinDays: Optional[int] = Query(None, ge=0, le=730),
    sort: Literal["openedAt", "-openedAt", "priority", "-priority"] = Query("-openedAt"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None, max_length=512),
    principal: Principal = Depends(require_scopes("cases:read")),
):
    for name, dt in (("openedBefore", openedBefore), ("openedAfter", openedAfter)):
        if dt is not None and dt.tzinfo is None:
            raise ProblemException(400, "validation-error", f"{name} must include a timezone",
                                   errors=[{"location": f"query.{name}", "message": "timezone offset required"}])
    f = svc.CaseFilters(
        status=_multi("status", status, STATUSES),
        priority=_multi("priority", priority, PRIORITIES),
        account_id=normalize_account_id(accountId) if accountId else None,
        escalated=escalated,
        opened_before=openedBefore,
        opened_after=openedAfter,
        customer_tier=_multi("customerTier", customerTier, TIERS),
        renewal_within_days=renewalWithinDays,
    )
    return await svc.list_cases(request.app.state.deps, f, sort, limit, cursor)


@router.get("/{caseId}")
async def get_case(
    request: Request,
    response: Response,
    caseId: str = Path(..., pattern=CASE_ID),
    principal: Principal = Depends(require_scopes("cases:read")),
):
    body = await svc.get_case(request.app.state.deps, caseId)
    response.headers["ETag"] = body["etag"]
    return body


@router.post("/{caseId}/comments", status_code=201)
async def add_comment(
    request: Request,
    response: Response,
    payload: NewComment,
    caseId: str = Path(..., pattern=CASE_ID),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=128,
                                  pattern=r"^[A-Za-z0-9_\-:.]+$"),
    principal: Principal = Depends(require_scopes("cases:comment")),
):
    comment, replayed = await svc.add_comment(request.app.state.deps, principal, caseId, idempotency_key,
                                              payload.body, payload.visibility)
    response.headers["Location"] = f"/v1/cases/{caseId}"
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return comment


@router.post("/{caseId}/escalate")
async def escalate(
    request: Request,
    response: Response,
    payload: EscalationRequest,
    caseId: str = Path(..., pattern=CASE_ID),
    if_match: Optional[str] = Header(None, alias="If-Match"),
    principal: Principal = Depends(require_scopes("cases:escalate")),
):
    body = await svc.escalate(request.app.state.deps, principal, caseId, if_match, payload.reason,
                              payload.justification)
    response.headers["ETag"] = body["etag"]
    return body
