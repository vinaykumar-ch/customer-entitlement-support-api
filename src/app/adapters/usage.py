"""Usage-warehouse adapter (Snowflake SQL-API style). Always parameterised SQL - never string
formatting with caller input."""
from __future__ import annotations

from dataclasses import dataclass

from ..resilience import ResilientClient, UpstreamBadResponse

_SQL = (
    "SELECT account_id, month, protected_tb, api_calls, active_users "
    "FROM usage_monthly WHERE account_id = ? ORDER BY month DESC LIMIT 3"
)


@dataclass
class UsageRow:
    month: str
    protected_tb: float
    api_calls: int
    active_users: int


class UsageAdapter:
    def __init__(self, client: ResilientClient) -> None:
        self.c = client

    async def recent(self, account_id: str) -> list[UsageRow]:
        # POST but read-only => safe to retry (idempotent=True)
        r = await self.c.request(
            "POST", "/warehouse/v1/statements", idempotent=True, json={"statement": _SQL, "bindings": [account_id]}
        )
        try:
            body = r.json()
            cols = body["columns"]
            rows = [dict(zip(cols, row)) for row in body["data"]]
            return [
                UsageRow(month=x["month"], protected_tb=float(x["protected_tb"]), api_calls=int(x["api_calls"]),
                         active_users=int(x["active_users"]))
                for x in rows
            ]
        except (KeyError, ValueError, TypeError) as e:
            raise UpstreamBadResponse("usage", f"Malformed warehouse response: {e}") from e
