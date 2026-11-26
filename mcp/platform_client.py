"""HTTP client for the Platform API used by the MCP server.

The MCP server holds NO privileged credentials of its own: it forwards the *user's delegated
token* (sub = human, act.sub = support-copilot). Whatever the user can't do, the agent can't do.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class ApiResult:
    status: int
    body: Any
    headers: dict

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def problem_code(self) -> str | None:
        return self.body.get("code") if isinstance(self.body, dict) and not self.ok else None


class PlatformClient:
    def __init__(self, base_url: str, token: str, transport: httpx.AsyncBaseTransport | None = None,
                 timeout_s: float = 10.0) -> None:
        self.token = token
        self._client = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=timeout_s)

    async def _call(self, method: str, path: str, correlation_id: str, **kw) -> ApiResult:
        headers = {"Authorization": f"Bearer {self.token}", "X-Correlation-ID": correlation_id,
                   "User-Agent": "support-copilot-mcp/1.0", **kw.pop("headers", {})}
        try:
            r = await self._client.request(method, path, headers=headers, **kw)
        except httpx.HTTPError as e:
            return ApiResult(503, {"code": "upstream-unavailable", "detail": f"Platform API unreachable: {e}"}, {})
        try:
            body = r.json()
        except ValueError:
            body = {"detail": r.text[:200]}
        return ApiResult(r.status_code, body, dict(r.headers))

    async def search_cases(self, params: dict, cid: str) -> ApiResult:
        return await self._call("GET", "/v1/cases", cid, params=params)

    async def get_customer(self, account_id: str, cid: str) -> ApiResult:
        return await self._call("GET", f"/v1/customers/{account_id}", cid)

    async def get_case(self, case_id: str, cid: str) -> ApiResult:
        return await self._call("GET", f"/v1/cases/{case_id}", cid)

    async def add_comment(self, case_id: str, body: str, idem_key: str, cid: str) -> ApiResult:
        return await self._call("POST", f"/v1/cases/{case_id}/comments", cid,
                                headers={"Idempotency-Key": idem_key}, json={"body": body, "visibility": "internal"})

    async def escalate(self, case_id: str, etag: str, reason: str, justification: str, cid: str) -> ApiResult:
        return await self._call("POST", f"/v1/cases/{case_id}/escalate", cid, headers={"If-Match": etag},
                                json={"reason": reason, "justification": justification})

    async def aclose(self) -> None:
        await self._client.aclose()


def new_correlation_id() -> str:
    return "mcp-" + uuid.uuid4().hex[:16]
