"""Entitlement-system adapter: nightly CSV export (baseline) + XML change feed (fresher overrides).

* Whole export cached for ENTITLEMENT_CACHE_TTL_S (it's small, changes rarely, and every case
  listing needs it for enrichment).
* Last-known-good fallback: if the upstream is down and we have ANY previous copy, serve it and
  flag freshness='stale' rather than failing the request.
* XML parsed with defusedxml (no XXE / billion-laughs).
"""
from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass
from datetime import date

from defusedxml import ElementTree as SafeET

from ..logging import get_logger
from ..resilience import ResilientClient, UpstreamBadResponse, UpstreamError
from .common import normalize_account_id

log = get_logger("app.adapters.entitlements")

_TIERS = {"platinum": "Platinum", "gold": "Gold", "silver": "Silver", "bronze": "Bronze"}


@dataclass
class Entitlement:
    account_id: str
    name: str
    support_tier: str
    renewal_date: date
    arr_usd: int


class EntitlementAdapter:
    def __init__(self, client: ResilientClient, ttl_s: float = 60.0, clock=time.monotonic) -> None:
        self.c = client
        self.ttl_s = ttl_s
        self.clock = clock
        self._cache: dict[str, Entitlement] | None = None
        self._fetched_at = 0.0

    async def all(self) -> tuple[dict[str, Entitlement], str]:
        """Returns (entitlements by account id, freshness 'ok'|'stale'). Raises UpstreamError only
        when the upstream fails AND there is no cached copy."""
        if self._cache is not None and self.clock() - self._fetched_at < self.ttl_s:
            return self._cache, "ok"
        try:
            data = await self._fetch()
        except UpstreamError as e:
            if self._cache is not None:
                log.warning("entitlements: serving last-known-good copy", fields={"error": e.detail})
                return self._cache, "stale"
            raise
        self._cache, self._fetched_at = data, self.clock()
        return data, "ok"

    async def get(self, account_id: str) -> tuple[Entitlement | None, str]:
        data, freshness = await self.all()
        return data.get(account_id), freshness

    def invalidate(self) -> None:
        self._cache = None

    async def _fetch(self) -> dict[str, Entitlement]:
        r = await self.c.request("GET", "/entitlements/export.csv", idempotent=True)
        result: dict[str, Entitlement] = {}
        try:
            for row in csv.DictReader(io.StringIO(r.text)):
                acc = normalize_account_id(row["account_id"])
                result[acc] = Entitlement(
                    account_id=acc,
                    name=row["name"].strip(),
                    support_tier=_TIERS[row["support_tier"].strip().lower()],
                    renewal_date=date.fromisoformat(row["contract_end"].strip()),
                    arr_usd=int(float(row["arr_usd"])),
                )
        except (KeyError, ValueError) as e:
            raise UpstreamBadResponse("entitlements", f"Malformed entitlement CSV: {e}") from e

        # XML change feed is fresher: override tier/renewal. Optional - CSV alone is acceptable.
        try:
            x = await self.c.request("GET", "/entitlements/feed.xml", idempotent=True)
            root = SafeET.fromstring(x.content)
            for acc_el in root.iter("account"):
                acc = normalize_account_id(acc_el.get("id", ""))
                if acc not in result:
                    continue
                tier = (acc_el.findtext("tier") or "").strip().lower()
                renewal = (acc_el.findtext("renewal") or "").strip()
                if tier in _TIERS:
                    result[acc].support_tier = _TIERS[tier]
                if renewal:
                    result[acc].renewal_date = date.fromisoformat(renewal)
        except (UpstreamError, ValueError, SafeET.ParseError) as e:  # type: ignore[attr-defined]
            log.warning("entitlements: XML feed unavailable, using CSV only", fields={"error": str(e)})
        return result
