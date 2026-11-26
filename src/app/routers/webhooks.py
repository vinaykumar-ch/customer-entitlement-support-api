from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ..auth import Principal, require_scopes
from ..logging import correlation_id_var
from ..services.webhooks import create_subscription

router = APIRouter(prefix="/v1/webhooks", tags=["Webhooks"])


class NewSubscription(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(..., max_length=2048)
    events: list[Literal["case.escalated"]] = Field(..., min_length=1)
    description: Optional[str] = Field(None, max_length=200)


@router.get("/subscriptions")
async def list_subscriptions(request: Request, principal: Principal = Depends(require_scopes("webhooks:manage"))):
    return {"data": request.app.state.deps.store.list_subscriptions()}


@router.post("/subscriptions", status_code=201)
async def create(request: Request, body: NewSubscription,
                 principal: Principal = Depends(require_scopes("webhooks:manage"))):
    store = request.app.state.deps.store
    sub = create_subscription(store, body.url, list(body.events), body.description, principal.sub)
    store.audit(actor_sub=principal.sub, agent=principal.agent, client_id=principal.client_id,
                action="webhook.subscription.create", resource_type="webhook_subscription", resource_id=sub["id"],
                outcome="success", correlation_id=correlation_id_var.get(), details={"url": body.url})
    return sub
