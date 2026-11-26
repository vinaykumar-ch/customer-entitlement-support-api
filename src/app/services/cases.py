"""Case listing (filter/sort/cursor + enrichment), comments (idempotent) and escalation (rules + ETag)."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..adapters.cases import Case, VersionConflict
from ..adapters.common import iso
from ..adapters.entitlements import Entitlement
from ..auth import Principal
from ..errors import ProblemException
from ..logging import correlation_id_var, get_logger
from ..pagination import filter_hash, keyset_page
from ..resilience import UpstreamError
from .common import Deps, upstream_problem

log = get_logger("app.services.cases")

PRIORITY_RANK = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}
ESCALATABLE = {"open", "in_progress", "pending_customer"}


# ------------------------------------------------------------------ representations
def _customer_ref(ent: Entitlement | None) -> dict | None:
    if ent is None:
        return None
    return {"name": ent.name, "supportTier": ent.support_tier, "renewalDate": ent.renewal_date.isoformat()}


def case_summary(c: Case, ent: Entitlement | None, now: datetime) -> dict:
    return {
        "id": c.id,
        "accountId": c.account_id,
        "priority": c.priority,
        "status": c.status,
        "escalated": c.escalated,
        "subject": c.subject,
        "openedAt": iso(c.opened_at),
        "ageHours": round((now - c.opened_at).total_seconds() / 3600, 1),
        "commentCount": len(c.comments),
        "customer": _customer_ref(ent),
    }


def comment_dict(case_id: str, cm) -> dict:
    return {"id": cm.id, "caseId": case_id, "author": cm.author, "via": cm.via, "body": cm.body,
            "visibility": cm.visibility, "createdAt": iso(cm.created_at)}


def case_detail(c: Case, ent: Entitlement | None, now: datetime) -> dict:
    d = case_summary(c, ent, now)
    d["etag"] = c.etag
    d["escalation"] = c.escalation
    d["comments"] = [comment_dict(c.id, cm) for cm in c.comments]
    return d


# ------------------------------------------------------------------ list
@dataclass
class CaseFilters:
    status: list[str] | None = None
    priority: list[str] | None = None
    account_id: str | None = None
    escalated: bool | None = None
    opened_before: datetime | None = None
    opened_after: datetime | None = None
    customer_tier: list[str] | None = None
    renewal_within_days: int | None = None

    @property
    def needs_customer(self) -> bool:
        return bool(self.customer_tier) or self.renewal_within_days is not None


async def list_cases(deps: Deps, f: CaseFilters, sort: str, limit: int, cursor: str | None) -> dict:
    try:
        cases = await deps.cases.list_cases()
    except UpstreamError as e:
        raise upstream_problem(e, deps.breakers)

    degraded: list[str] = []
    ents: dict[str, Entitlement] = {}
    try:
        ents, freshness = await deps.entitlements.all()
        if freshness == "stale":
            degraded.append("entitlement")
    except UpstreamError as e:
        if f.needs_customer:  # cannot evaluate the filter honestly -> fail loudly, never return wrong data
            raise upstream_problem(e, deps.breakers)
        degraded.append("entitlement")

    now = datetime.now(timezone.utc)
    today = now.date()

    def keep(c: Case) -> bool:
        if f.status and c.status not in f.status:
            return False
        if f.priority and c.priority not in f.priority:
            return False
        if f.account_id and c.account_id != f.account_id:
            return False
        if f.escalated is not None and c.escalated != f.escalated:
            return False
        if f.opened_before and not c.opened_at < f.opened_before:
            return False
        if f.opened_after and not c.opened_at > f.opened_after:
            return False
        if f.needs_customer:
            ent = ents.get(c.account_id)
            if ent is None:
                return False
            if f.customer_tier and ent.support_tier not in f.customer_tier:
                return False
            if f.renewal_within_days is not None and not (
                today <= ent.renewal_date <= today + timedelta(days=f.renewal_within_days)
            ):
                return False
        return True

    matched = [c for c in cases if keep(c)]
    field = sort.lstrip("-")
    descending = sort.startswith("-")
    key_fn = (lambda c: iso(c.opened_at)) if field == "openedAt" else (lambda c: PRIORITY_RANK.get(c.priority, 9))
    fhash = filter_hash({**f.__dict__, "sort": sort})
    page, next_cursor = keyset_page(matched, key_fn, lambda c: c.id, descending=descending, limit=limit,
                                    cursor=cursor, fhash=fhash)
    return {
        "data": [case_summary(c, ents.get(c.account_id), now) for c in page],
        "page": {"limit": limit, "hasMore": next_cursor is not None, "nextCursor": next_cursor},
        "meta": {"degraded": bool(degraded), "degradedSources": degraded},
    }


async def _load_case(deps: Deps, case_id: str) -> Case:
    try:
        c = await deps.cases.get_case(case_id)
    except UpstreamError as e:
        raise upstream_problem(e, deps.breakers)
    if c is None:
        raise ProblemException(404, "not-found", f"Case {case_id} not found")
    return c


async def _entitlement_or_none(deps: Deps, account_id: str) -> Entitlement | None:
    try:
        ent, _ = await deps.entitlements.get(account_id)
        return ent
    except UpstreamError:
        return None


async def get_case(deps: Deps, case_id: str) -> dict:
    c = await _load_case(deps, case_id)
    return case_detail(c, await _entitlement_or_none(deps, c.account_id), datetime.now(timezone.utc))


# ------------------------------------------------------------------ comments (idempotent)
def _fingerprint(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


async def add_comment(deps: Deps, principal: Principal, case_id: str, idem_key: str, body: str,
                      visibility: str) -> tuple[dict, bool]:
    """Returns (comment, replayed)."""
    pkey = f"{principal.client_id}:{principal.sub}"
    fp = _fingerprint("POST", f"/v1/cases/{case_id}/comments", body, visibility)
    existing = deps.store.idem_begin(pkey, idem_key, fp)
    if existing is not None:
        if existing["request_hash"] != fp:
            raise ProblemException(422, "idempotency-key-reuse",
                                   "This Idempotency-Key was already used with a different request body")
        if existing["state"] == "in_progress":
            raise ProblemException(409, "idempotency-in-progress",
                                   "A request with this Idempotency-Key is still being processed; retry later",
                                   headers={"Retry-After": "1"})
        return json.loads(existing["response_body"]), True

    try:
        # Upstream key is derived from (principal, client key) so it is unique per caller.
        upstream_key = hashlib.sha256(f"{pkey}:{idem_key}".encode()).hexdigest()[:32]
        cm = await deps.cases.add_comment(case_id, author=principal.sub, via=principal.agent, body=body,
                                          visibility=visibility, idempotency_key=upstream_key)
        if cm is None:
            raise ProblemException(404, "not-found", f"Case {case_id} not found")
    except UpstreamError as e:
        deps.store.idem_release(pkey, idem_key)  # safe: upstream dedupes on the same derived key
        raise upstream_problem(e, deps.breakers)
    except BaseException:
        deps.store.idem_release(pkey, idem_key)
        raise

    result = comment_dict(case_id, cm)
    with deps.store.tx() as c:
        c.execute(
            "UPDATE idempotency_records SET state='completed', response_status=?, response_body=?"
            " WHERE principal_key=? AND idem_key=?",
            (201, json.dumps(result), pkey, idem_key),
        )
        deps.store.audit_insert(
            c, actor_sub=principal.sub, agent=principal.agent, client_id=principal.client_id,
            action="case.comment.create", resource_type="case", resource_id=case_id, outcome="success",
            correlation_id=correlation_id_var.get(),
            details={"commentId": cm.id, "visibility": visibility, "bodyLength": len(body)},
        )
    return result, False


# ------------------------------------------------------------------ escalation (state transition)
def _strip_etag(v: str) -> str:
    v = v.strip()
    if v.startswith("W/"):
        v = v[2:]
    return v.strip('"')


def check_escalation_rules(c: Case, reason: str, justification: str | None) -> None:
    if c.status not in ESCALATABLE:
        raise ProblemException(409, "invalid-state-transition",
                               f"Case {c.id} is '{c.status}'; only {sorted(ESCALATABLE)} cases can be escalated")
    if c.escalated:
        raise ProblemException(409, "already-escalated", f"Case {c.id} is already escalated")
    if c.priority in ("P3", "P4") and not (justification and len(justification.strip()) >= 20):
        raise ProblemException(
            400, "validation-error", f"{c.priority} cases require a justification (min 20 chars) to escalate",
            errors=[{"location": "body.justification", "message": "required for P3/P4 cases (min 20 chars)"}],
        )


def _audit_denied(deps: Deps, principal: Principal, case_id: str, code: str) -> None:
    deps.store.audit(actor_sub=principal.sub, agent=principal.agent, client_id=principal.client_id,
                     action="case.escalate", resource_type="case", resource_id=case_id, outcome="denied",
                     correlation_id=correlation_id_var.get(), details={"code": code})


async def escalate(deps: Deps, principal: Principal, case_id: str, if_match: str | None, reason: str,
                   justification: str | None) -> dict:
    c = await _load_case(deps, case_id)
    try:
        if not if_match:
            raise ProblemException(428, "precondition-required",
                                   "If-Match header with the case ETag is required to escalate",
                                   errors=[{"location": "header.If-Match", "message": "required"}])
        if _strip_etag(if_match) != _strip_etag(c.etag):
            raise ProblemException(412, "precondition-failed",
                                   f"Case changed since you read it (current ETag {c.etag}); re-read and retry",
                                   currentEtag=c.etag)
        check_escalation_rules(c, reason, justification)
    except ProblemException as pe:
        _audit_denied(deps, principal, case_id, pe.code)
        raise

    escalation = {"reason": reason, "escalatedBy": principal.sub, "via": principal.agent,
                  "at": iso(datetime.now(timezone.utc))}
    try:
        updated = await deps.cases.mark_escalated(case_id, c.version, escalation)
    except VersionConflict:
        _audit_denied(deps, principal, case_id, "precondition-failed")
        raise ProblemException(412, "precondition-failed", "Case was modified concurrently; re-read and retry")
    except UpstreamError as e:
        raise upstream_problem(e, deps.breakers)

    event_id = f"evt_{uuid.uuid4().hex}"
    event = {
        "id": event_id,
        "type": "case.escalated",
        "version": "1",
        "occurredAt": escalation["at"],
        "correlationId": correlation_id_var.get(),
        "data": {"caseId": c.id, "accountId": c.account_id, "priority": c.priority, "reason": reason,
                 "escalatedBy": principal.sub, "via": principal.agent},
    }
    # audit + outbox in ONE local transaction: if we record the escalation we also publish it.
    with deps.store.tx() as conn:
        deps.store.audit_insert(
            conn, actor_sub=principal.sub, agent=principal.agent, client_id=principal.client_id,
            action="case.escalate", resource_type="case", resource_id=case_id, outcome="success",
            correlation_id=correlation_id_var.get(),
            details={"reason": reason, "fromVersion": c.version, "toVersion": updated.version, "eventId": event_id},
        )
        deps.store.outbox_insert(conn, event_id, "case.escalated", event)
    log.info("case escalated", fields={"caseId": case_id, "eventId": event_id, "agent": principal.agent})
    return case_detail(updated, await _entitlement_or_none(deps, updated.account_id), datetime.now(timezone.utc))

