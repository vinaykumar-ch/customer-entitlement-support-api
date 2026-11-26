"""Mock upstream systems (one process, three "systems").

* Case system (Salesforce-like)       -> /cases...            JSON REST, raw upstream shape
* Entitlement system (NetSuite-like)  -> /entitlements/...    CSV nightly export + XML change feed
* Usage warehouse (Snowflake-like)    -> /warehouse/v1/statements   SQL statements API over SQLite

Fixture timestamps are authored relative to SEED_ANCHOR and shifted to "now" at startup so the
demo question always has the same answer whenever you run it.

Fault injection: POST /admin/faults {"usage": "down"|"slow"|"flaky"|"ok", ...}
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

FIXTURES = Path(__file__).parent / "fixtures"
SEED_ANCHOR = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)
SYSTEMS = ("cases", "entitlements", "usage")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class MockState:
    def __init__(self, now: datetime | None = None) -> None:
        self.lock = threading.Lock()
        self.reset(now)

    def reset(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        self.shift = now - SEED_ANCHOR
        self.day_shift = timedelta(days=self.shift.days)
        self.faults: dict[str, str] = {s: "ok" for s in SYSTEMS}
        self.calls: dict[str, int] = {s: 0 for s in SYSTEMS}
        self.idem: dict[str, dict] = {}
        self.comment_seq = 1000

        raw = json.loads((FIXTURES / "cases.json").read_text())
        for c in raw:
            c["openedAt"] = _iso(_parse(c["openedAt"]) + self.shift)
            for cm in c["Comments"]:
                cm["at"] = _iso(_parse(cm["at"]) + self.shift)
        self.cases: dict[str, dict] = {c["id"]: c for c in raw}

        # entitlement CSV / XML with dates shifted by whole days
        self.csv_text = self._shift_dates((FIXTURES / "entitlements.csv").read_text())
        self.xml_text = self._shift_dates((FIXTURES / "entitlements.xml").read_text())

        # usage warehouse: in-memory SQLite
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.executescript((FIXTURES / "usage.sql").read_text())

    def _shift_dates(self, text: str) -> str:
        def repl(m: re.Match) -> str:
            d = date.fromisoformat(m.group(0)) + self.day_shift
            return d.isoformat()

        return re.sub(r"\b\d{4}-\d{2}-\d{2}\b(?!T)", repl, text)


state = MockState()
app = FastAPI(title="Mock upstreams (Case / Entitlement / Usage)")


async def _apply_fault(system: str) -> None:
    state.calls[system] += 1
    mode = state.faults.get(system, "ok")
    if mode == "down":
        raise HTTPException(503, f"{system} unavailable (injected)")
    if mode == "slow":
        await asyncio.sleep(5)
    if mode == "flaky" and random.random() < 0.5:
        raise HTTPException(500, f"{system} flaky error (injected)")


# ---------------------------------------------------------------- admin
@app.get("/admin/faults")
def get_faults() -> dict:
    return {"faults": state.faults, "calls": state.calls}


@app.post("/admin/faults")
async def set_faults(request: Request) -> dict:
    body = await request.json()
    for k, v in body.items():
        if k not in SYSTEMS or v not in ("ok", "down", "slow", "flaky"):
            raise HTTPException(400, f"invalid fault {k}={v}")
        state.faults[k] = v
    return {"faults": state.faults}


@app.post("/admin/reset")
def reset() -> dict:
    state.reset()
    return {"status": "reset"}


# ---------------------------------------------------------------- case system
@app.get("/cases")
async def list_cases() -> list[dict]:
    await _apply_fault("cases")
    with state.lock:
        return [copy.deepcopy(c) for c in state.cases.values()]


@app.get("/cases/{case_id}")
async def get_case(case_id: str) -> dict:
    await _apply_fault("cases")
    c = state.cases.get(case_id)
    if not c:
        raise HTTPException(404, "case not found")
    return copy.deepcopy(c)


@app.post("/cases/{case_id}/comments", status_code=201)
async def add_comment(case_id: str, request: Request, idempotency_key: str | None = Header(None)) -> dict:
    await _apply_fault("cases")
    body = await request.json()
    with state.lock:
        if idempotency_key and idempotency_key in state.idem:
            return state.idem[idempotency_key]
        c = state.cases.get(case_id)
        if not c:
            raise HTTPException(404, "case not found")
        state.comment_seq += 1
        cm = {
            "id": f"CM-{state.comment_seq}",
            "author": body["author"],
            "via": body.get("via"),
            "body": body["body"],
            "visibility": body.get("visibility", "internal"),
            "at": _iso(datetime.now(timezone.utc)),
        }
        c["Comments"].append(cm)
        c["version"] += 1
        if idempotency_key:
            state.idem[idempotency_key] = cm
        return cm


@app.patch("/cases/{case_id}")
async def patch_case(case_id: str, request: Request, if_version: int | None = Header(None)) -> Any:
    """Upstream also has optimistic concurrency (If-Version header) - like Salesforce If-Unmodified-Since."""
    await _apply_fault("cases")
    body = await request.json()
    with state.lock:
        c = state.cases.get(case_id)
        if not c:
            raise HTTPException(404, "case not found")
        if if_version is not None and if_version != c["version"]:
            return JSONResponse({"error": "version_conflict", "current": c["version"]}, status_code=409)
        for k in ("escalated", "Status", "escalation"):
            if k in body:
                c[k] = body[k]
        c["version"] += 1
        return copy.deepcopy(c)


# ---------------------------------------------------------------- entitlement system
@app.get("/entitlements/export.csv")
async def export_csv() -> Response:
    await _apply_fault("entitlements")
    return PlainTextResponse(state.csv_text, media_type="text/csv")


@app.get("/entitlements/feed.xml")
async def feed_xml() -> Response:
    await _apply_fault("entitlements")
    return Response(state.xml_text, media_type="application/xml")


# ---------------------------------------------------------------- usage warehouse
_ALLOWED_SQL = re.compile(r"^\s*SELECT\b", re.IGNORECASE)


@app.post("/warehouse/v1/statements")
async def run_statement(request: Request) -> dict:
    """Snowflake SQL-API-like: {"statement": "...", "bindings": [...]} -> {"columns": [...], "data": [[...]]}"""
    await _apply_fault("usage")
    body = await request.json()
    stmt = body.get("statement", "")
    if not _ALLOWED_SQL.match(stmt) or ";" in stmt:
        raise HTTPException(400, "only single read-only SELECT statements are allowed")
    with state.lock:
        cur = state.db.execute(stmt, body.get("bindings", []))
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    return {"columns": cols, "data": [list(r) for r in rows]}


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
