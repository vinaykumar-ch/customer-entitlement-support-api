from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request, Response

from ..adapters.common import normalize_account_id
from ..auth import Principal, require_scopes
from ..services.customers import get_customer

router = APIRouter(prefix="/v1/customers", tags=["Customers"])


@router.get("/{customerId}")
async def get_customer_route(
    request: Request,
    response: Response,
    customerId: str = Path(..., pattern=r"^ACC-[0-9]{1,6}$"),
    principal: Principal = Depends(require_scopes("customers:read")),
):
    body = await get_customer(request.app.state.deps, normalize_account_id(customerId), principal)
    response.headers["Cache-Control"] = "private, max-age=30"
    response.headers["Vary"] = "Authorization"
    return body
