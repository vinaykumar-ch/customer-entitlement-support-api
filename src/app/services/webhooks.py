"""Event-driven path for case.escalated: transactional outbox -> dispatcher -> signed webhook delivery.

1. Escalation writes the event to `outbox_events` in the same transaction as the audit record.
2. `dispatch_pending()` fans each new event out to one `webhook_deliveries` row per active
   subscription (in a transaction, marks the event dispatched).
3. `deliver_due()` POSTs due deliveries with an HMAC signature; on failure reschedules with
   exponential backoff; after max attempts marks `dead` (manual replay / alerting).

At-least-once delivery: receivers de-duplicate on `webhook-id`. Locally the "queue" is the outbox
table polled by an asyncio task; in production the dispatcher would publish to Kafka/EventBridge/SNS
and webhook delivery becomes one consumer among many.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import secrets
import time
import uuid
from datetime import timedelta
from urllib.parse import urlparse

import httpx

from ..config import settings
from ..errors import ProblemException
from ..logging import correlation_id_var, get_logger
from ..signing import sign
from ..store.db import Store, ts, utcnow

log = get_logger("app.webhooks")


def validate_webhook_url(url: str) -> None:
    """Basic SSRF guard. Prod: also resolve DNS and block private/link-local ranges at send time,
    send via an egress proxy with an allow-list."""
    p = urlparse(url)
    errs = []
    if p.scheme not in ("https", "http") or not p.hostname:
        errs.append("must be an absolute http(s) URL")
    elif p.scheme == "http" and not settings.allow_insecure_webhooks:
        errs.append("https is required")
    if p.hostname:
        try:
            ip = ipaddress.ip_address(p.hostname)
            if ip.is_link_local or ip.is_multicast or str(ip).startswith("169.254."):
                errs.append("link-local / metadata addresses are not allowed")
        except ValueError:
            pass
    if errs:
        raise ProblemException(400, "validation-error", "Invalid webhook URL",
                               errors=[{"location": "body.url", "message": e} for e in errs])


def create_subscription(store: Store, url: str, events: list[str], description: str | None, owner: str,
                        secret: str | None = None) -> dict:
    validate_webhook_url(url)
    secret = secret or "whsec_" + secrets.token_urlsafe(32)
    sub = store.create_subscription(id=f"whs_{uuid.uuid4().hex[:12]}", url=url, events=events, secret=secret,
                                    description=description, owner_sub=owner)
    return {**sub, "secret": secret}


class WebhookDispatcher:
    def __init__(self, store: Store, client: httpx.AsyncClient, max_attempts: int = 6, poll_s: float = 1.0):
        self.store = store
        self.client = client
        self.max_attempts = max_attempts
        self.poll_s = poll_s
        self._task: asyncio.Task | None = None

    # ---------------------------------------------------------------- stage 2: fan-out
    def dispatch_pending(self) -> int:
        n = 0
        with self.store.tx() as c:
            events = c.execute("SELECT id, type FROM outbox_events WHERE dispatched_at IS NULL ORDER BY created_at"
                               " LIMIT 100").fetchall()
            subs = c.execute("SELECT id, events FROM webhook_subscriptions WHERE active=1").fetchall()
            now = ts()
            for e in events:
                for s in subs:
                    if e["type"] in json.loads(s["events"]):
                        c.execute(
                            "INSERT OR IGNORE INTO webhook_deliveries (event_id, subscription_id, status, attempts,"
                            " next_attempt_at, updated_at) VALUES (?,?,'pending',0,?,?)",
                            (e["id"], s["id"], now, now),
                        )
                        n += 1
                c.execute("UPDATE outbox_events SET dispatched_at=? WHERE id=?", (now, e["id"]))
        return n

    # ---------------------------------------------------------------- stage 3: delivery
    async def deliver_due(self) -> int:
        rows = self.store.query(
            "SELECT d.id, d.event_id, d.attempts, s.url, s.secret, e.payload FROM webhook_deliveries d"
            " JOIN webhook_subscriptions s ON s.id = d.subscription_id"
            " JOIN outbox_events e ON e.id = d.event_id"
            " WHERE d.status='pending' AND d.next_attempt_at <= ? ORDER BY d.next_attempt_at LIMIT 50",
            (ts(),),
        )
        for r in rows:
            await self._deliver_one(r)
        return len(rows)

    async def _deliver_one(self, r) -> None:
        body = r["payload"].encode()
        stamp = int(time.time())
        event = json.loads(r["payload"])
        headers = {
            "content-type": "application/json",
            "webhook-id": r["event_id"],
            "webhook-timestamp": str(stamp),
            "webhook-signature": sign(r["secret"], r["event_id"], stamp, body),
            "X-Correlation-ID": event.get("correlationId", "-"),
            "user-agent": "customer-platform-webhooks/1.0",
        }
        attempts = r["attempts"] + 1
        status, error = None, None
        try:
            resp = await self.client.post(r["url"], content=body, headers=headers, timeout=5.0)
            status = resp.status_code
        except httpx.HTTPError as e:
            error = e.__class__.__name__

        if status is not None and 200 <= status < 300:
            new_status, next_at = "delivered", ts()
        elif (status is not None and 400 <= status < 500 and status not in (408, 429)) or attempts >= self.max_attempts:
            new_status, next_at = "dead", ts()
        else:
            new_status = "pending"
            next_at = ts(utcnow() + timedelta(seconds=min(2 ** attempts, 300)))
        with self.store.tx() as c:
            c.execute(
                "UPDATE webhook_deliveries SET status=?, attempts=?, next_attempt_at=?, last_status=?, last_error=?,"
                " updated_at=? WHERE id=?",
                (new_status, attempts, next_at, status, error, ts(), r["id"]),
            )
        log.info("webhook delivery", fields={"eventId": r["event_id"], "url": r["url"], "status": status,
                                             "attempt": attempts, "result": new_status, "error": error})

    async def run_once(self) -> None:
        self.dispatch_pending()
        await self.deliver_due()

    async def _loop(self) -> None:
        correlation_id_var.set("webhook-dispatcher")
        while True:
            try:
                await self.run_once()
            except Exception:  # never let the loop die
                log.exception("dispatcher iteration failed")
            await asyncio.sleep(self.poll_s)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
