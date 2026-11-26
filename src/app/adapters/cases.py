"""Case-system adapter (anti-corruption layer).

The upstream shape is inconsistent (e.g. `Status` / `Comments` capitalised, un-padded account ids).
Everything is normalised here so the rest of the platform only sees one canonical model.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..resilience import ResilientClient, UpstreamBadResponse
from .common import normalize_account_id, parse_ts

_STATUS_MAP = {
    "open": "open", "new": "open",
    "in_progress": "in_progress", "working": "in_progress", "in progress": "in_progress",
    "pending_customer": "pending_customer", "waiting on customer": "pending_customer",
    "resolved": "resolved", "closed": "closed",
}


@dataclass
class Comment:
    id: str
    author: str
    body: str
    created_at: datetime
    visibility: str = "internal"
    via: str | None = None


@dataclass
class Case:
    id: str
    account_id: str
    priority: str
    status: str
    opened_at: datetime
    subject: str
    escalated: bool
    version: int
    comments: list[Comment] = field(default_factory=list)
    escalation: dict | None = None

    @property
    def etag(self) -> str:
        return f'"v{self.version}"'


class VersionConflict(Exception):
    pass


def _get(d: dict, *keys, default=None):
    for k in keys:
        if k in d:
            return d[k]
    return default


def normalize_case(raw: dict) -> Case:
    try:
        status_raw = str(_get(raw, "status", "Status")).strip().lower()
        comments_raw = _get(raw, "comments", "Comments", default=[]) or []
        return Case(
            id=raw["id"],
            account_id=normalize_account_id(_get(raw, "accountId", "AccountId", "account_id")),
            priority=str(raw["priority"]).upper(),
            status=_STATUS_MAP.get(status_raw, status_raw),
            opened_at=parse_ts(_get(raw, "openedAt", "OpenedAt", "created_at")),
            subject=str(_get(raw, "subject", "Subject", default="")),
            escalated=bool(raw.get("escalated", False)),
            version=int(raw.get("version", 1)),
            escalation=raw.get("escalation"),
            comments=[
                Comment(
                    id=str(c.get("id", "")),
                    author=str(_get(c, "author", "Author")),
                    body=str(_get(c, "body", "Body")),
                    created_at=parse_ts(_get(c, "at", "createdAt")),
                    visibility=c.get("visibility", "internal"),
                    via=c.get("via"),
                )
                for c in comments_raw
            ],
        )
    except (KeyError, ValueError, TypeError) as e:
        raise UpstreamBadResponse("cases", f"Malformed case record from upstream: {e}") from e


class CaseAdapter:
    def __init__(self, client: ResilientClient) -> None:
        self.c = client

    async def list_cases(self) -> list[Case]:
        # Production: push filters down (SOQL WHERE / server-side paging) instead of fetching all.
        r = await self.c.request("GET", "/cases", idempotent=True)
        return [normalize_case(x) for x in r.json()]

    async def get_case(self, case_id: str) -> Case | None:
        r = await self.c.request("GET", f"/cases/{case_id}", idempotent=True)
        if r.status_code == 404:
            return None
        return normalize_case(r.json())

    async def add_comment(
        self, case_id: str, *, author: str, via: str | None, body: str, visibility: str, idempotency_key: str
    ) -> Comment | None:
        # Safe to retry ONLY because the idempotency key is forwarded and honoured upstream.
        r = await self.c.request(
            "POST",
            f"/cases/{case_id}/comments",
            idempotent=True,
            headers={"Idempotency-Key": idempotency_key},
            json={"author": author, "via": via, "body": body, "visibility": visibility},
        )
        if r.status_code == 404:
            return None
        c = r.json()
        return Comment(id=c["id"], author=c["author"], body=c["body"], created_at=parse_ts(c["at"]),
                       visibility=c.get("visibility", "internal"), via=c.get("via"))

    async def mark_escalated(self, case_id: str, expected_version: int, escalation: dict) -> Case:
        # Not retried: a conditional write; a retry after an ambiguous timeout would hit a version conflict anyway.
        r = await self.c.request(
            "PATCH",
            f"/cases/{case_id}",
            idempotent=False,
            headers={"If-Version": str(expected_version)},
            json={"escalated": True, "escalation": escalation},
        )
        if r.status_code == 409:
            raise VersionConflict()
        return normalize_case(r.json())
