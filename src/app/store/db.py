"""Thin SQLite data-access layer for platform-owned data."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ts(dt: datetime | None = None) -> str:
    return (dt or utcnow()).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # single shared connection + lock: simple and correct for one process.
        # Prod: Postgres with a pool; same SQL.
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ---------------------------------------------------------------- idempotency
    def idem_begin(self, principal_key: str, key: str, request_hash: str, ttl_h: int = 24) -> sqlite3.Row | None:
        """Atomically claim a key. Returns None if newly claimed, else the existing row."""
        now = utcnow()
        with self.tx() as c:
            c.execute("DELETE FROM idempotency_records WHERE principal_key=? AND idem_key=? AND expires_at < ?",
                      (principal_key, key, ts(now)))
            row = c.execute("SELECT * FROM idempotency_records WHERE principal_key=? AND idem_key=?",
                            (principal_key, key)).fetchone()
            if row is not None:
                return row
            c.execute(
                "INSERT INTO idempotency_records (principal_key, idem_key, request_hash, state, created_at, expires_at)"
                " VALUES (?,?,?,?,?,?)",
                (principal_key, key, request_hash, "in_progress", ts(now), ts(now + timedelta(hours=ttl_h))),
            )
            return None

    def idem_complete(self, principal_key: str, key: str, status: int, body: dict) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE idempotency_records SET state='completed', response_status=?, response_body=?"
                " WHERE principal_key=? AND idem_key=?",
                (status, json.dumps(body), principal_key, key),
            )

    def idem_release(self, principal_key: str, key: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM idempotency_records WHERE principal_key=? AND idem_key=?", (principal_key, key))

    def idem_sweep(self) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM idempotency_records WHERE expires_at < ?", (ts(),)).rowcount

    # ---------------------------------------------------------------- audit
    @staticmethod
    def audit_insert(c: sqlite3.Connection, *, actor_sub: str, agent: str | None, client_id: str, action: str,
                     resource_type: str, resource_id: str, outcome: str, correlation_id: str,
                     details: dict | None = None) -> None:
        c.execute(
            "INSERT INTO audit_log (ts, actor_sub, agent, client_id, action, resource_type, resource_id, outcome,"
            " correlation_id, details) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts(), actor_sub, agent, client_id, action, resource_type, resource_id, outcome, correlation_id,
             json.dumps(details or {})),
        )

    def audit(self, **kw: Any) -> None:
        with self.tx() as c:
            self.audit_insert(c, **kw)

    # ---------------------------------------------------------------- webhooks
    def create_subscription(self, *, id: str, url: str, events: list[str], secret: str, description: str | None,
                            owner_sub: str) -> dict:
        now = ts()
        with self.tx() as c:
            c.execute(
                "INSERT INTO webhook_subscriptions (id, url, events, secret, active, description, owner_sub, created_at)"
                " VALUES (?,?,?,?,1,?,?,?)",
                (id, url, json.dumps(events), secret, description, owner_sub, now),
            )
        return {"id": id, "url": url, "events": events, "active": True, "description": description, "createdAt": now}

    def list_subscriptions(self) -> list[dict]:
        rows = self.query("SELECT * FROM webhook_subscriptions ORDER BY created_at")
        return [
            {"id": r["id"], "url": r["url"], "events": json.loads(r["events"]), "active": bool(r["active"]),
             "description": r["description"], "createdAt": r["created_at"]}
            for r in rows
        ]

    @staticmethod
    def outbox_insert(c: sqlite3.Connection, event_id: str, type_: str, payload: dict) -> None:
        c.execute("INSERT INTO outbox_events (id, type, payload, created_at) VALUES (?,?,?,?)",
                  (event_id, type_, json.dumps(payload), ts()))
