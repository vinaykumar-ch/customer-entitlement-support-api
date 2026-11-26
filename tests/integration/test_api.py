"""Functional + resilience + security tests through the real HTTP stack (every response is also
contract-validated by the `api` fixture)."""
import asyncio
from datetime import datetime, timedelta, timezone

from harness import bearer

OPEN = "open,in_progress,pending_customer"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ====================================================================== customers
def test_customer_aggregate_redacts_arr_for_support(api):
    r = api.get("/v1/customers/ACC-007", headers=bearer("support_agent"))
    assert r.status_code == 200
    b = r.json()
    assert b["name"] == "Globex Industries" and b["supportTier"] == "Platinum"
    assert "arrUsd" not in b and b["redactedFields"] == ["arrUsd"]
    assert b["usage"]["latestMonth"] == "2026-10" and b["usage"]["protectedTbChangePct"] == 4.3
    assert b["caseSummary"]["openByPriority"]["P1"] == 1
    assert b["degraded"] is False
    assert r.headers["Cache-Control"].startswith("private")


def test_customer_arr_visible_to_finance(api):
    b = api.get("/v1/customers/ACC-007", headers=bearer("finance_analyst")).json()
    assert b["arrUsd"] == 920000 and b["redactedFields"] == []


def test_customer_id_normalisation_and_xml_override(api):
    b = api.get("/v1/customers/ACC-77", headers=bearer()).json()  # CSV has ACC-77, cases use ACC-077
    assert b["id"] == "ACC-077" and b["name"] == "Acme Corp"
    assert b["contract"]["daysToRenewal"] > 200  # XML feed renewal overrides the CSV export


def test_customer_degraded_when_usage_down(api, faults):
    faults(usage="down")
    r = api.get("/v1/customers/ACC-007", headers=bearer())
    b = r.json()
    assert r.status_code == 200 and b["degraded"] is True and b["degradedSources"] == ["usage"]
    assert b["usage"] is None and b["sources"]["usage"] == "unavailable"
    assert b["supportTier"] == "Platinum"  # entitlement data still served


def test_customer_503_problem_when_entitlement_down(api, faults):
    faults(entitlements="down")
    r = api.get("/v1/customers/ACC-007", headers=bearer())
    assert r.status_code == 503
    assert r.headers["content-type"].startswith("application/problem+json")
    p = r.json()
    assert p["code"] == "upstream-unavailable" and p["upstream"] == "entitlements" and "Retry-After" in r.headers


def test_customer_served_stale_from_last_known_good(make_api, faults):
    api = make_api(entitlement_cache_ttl_s=0)
    api.get("/v1/customers/ACC-007", headers=bearer())  # warm cache
    faults(entitlements="down")
    b = api.get("/v1/customers/ACC-007", headers=bearer()).json()
    assert b["sources"]["entitlement"] == "stale" and b["degraded"] is True


def test_customer_not_found_and_validation(api):
    assert api.get("/v1/customers/ACC-555", headers=bearer()).json()["code"] == "not-found"
    r = api.get("/v1/customers/NOPE", headers=bearer())
    assert r.status_code == 400 and r.json()["errors"][0]["location"] == "path.customerId"


def test_auth_errors(api):
    r = api.get("/v1/customers/ACC-007")
    assert r.status_code == 401 and "WWW-Authenticate" in r.headers
    r = api.get("/v1/customers/ACC-007", headers={"Authorization": "Bearer not.a.jwt"})
    assert r.status_code == 401
    r = api.post("/v1/cases/CS-10231/escalate", headers={**bearer("cs_readonly"), "If-Match": '"v3"'},
                 json={"reason": "customer_impact"})
    assert r.status_code == 403 and "cases:escalate" in r.json()["detail"]


# ====================================================================== cases list
def test_golden_question_platinum_p1_open_48h_renewal_90d(api):
    """'Which Platinum customers have P1 cases open for more than 48 hours and a renewal in the next 90 days?'"""
    cutoff = iso(datetime.now(timezone.utc) - timedelta(hours=48))
    r = api.get(f"/v1/cases?priority=P1&status={OPEN}&customerTier=Platinum&renewalWithinDays=90"
                f"&openedBefore={cutoff}", headers=bearer())
    assert r.status_code == 200
    ids = {c["id"] for c in r.json()["data"]}
    assert ids == {"CS-10231", "CS-10240"}
    names = {c["customer"]["name"] for c in r.json()["data"]}
    assert names == {"Globex Industries", "Tyrell Robotics"}


def test_cursor_pagination_walks_all_pages_without_duplicates(api):
    seen, cursor, pages = [], None, 0
    while True:
        url = "/v1/cases?limit=5&sort=priority" + (f"&cursor={cursor}" if cursor else "")
        b = api.get(url, headers=bearer()).json()
        seen += [c["id"] for c in b["data"]]
        pages += 1
        cursor = b["page"]["nextCursor"]
        if not cursor:
            break
    assert len(seen) == 18 and len(set(seen)) == 18 and pages == 4
    assert [c for c in seen[:7]] and seen[0] in {"CS-10231", "CS-10240", "CS-10245", "CS-10250", "CS-10255",
                                                 "CS-10260", "CS-10265"}


def test_cursor_cannot_be_reused_with_other_filters(api):
    cur = api.get("/v1/cases?limit=2", headers=bearer()).json()["page"]["nextCursor"]
    r = api.get(f"/v1/cases?limit=2&priority=P1&cursor={cur}", headers=bearer())
    assert r.status_code == 400 and r.json()["code"] == "invalid-cursor"


def test_list_validation_errors(api):
    r = api.get("/v1/cases?priority=P9&limit=1000", headers=bearer())
    assert r.status_code == 400
    r = api.get("/v1/cases?priority=P9", headers=bearer())
    assert r.json()["errors"][0]["location"] == "query.priority"


def test_list_degrades_without_customer_filter_and_fails_with_it(api, faults):
    faults(entitlements="down")
    r = api.get("/v1/cases?priority=P1", headers=bearer())
    assert r.status_code == 200 and r.json()["meta"]["degraded"] is True
    assert all(c["customer"] is None for c in r.json()["data"])
    r = api.get("/v1/cases?customerTier=Platinum", headers=bearer())
    assert r.status_code == 503


def test_breaker_opens_and_fails_fast(make_api, faults):
    api = make_api(breaker_failure_threshold=2, upstream_retries=0)
    faults(cases="down")
    for _ in range(2):
        assert api.get("/v1/cases", headers=bearer()).status_code == 503
    from mocks.app import state

    calls_before = state.calls["cases"]
    r = api.get("/v1/cases", headers=bearer())
    assert r.status_code == 503 and "circuit open" in r.json()["detail"]
    assert state.calls["cases"] == calls_before  # no upstream call made
    assert api.get("/health/ready").json()["upstreams"]["cases"] == "open"


# ====================================================================== comments (idempotency)
def test_comment_idempotent_replay(api):
    h = {**bearer(), "Idempotency-Key": "key-0001-abcdef"}
    r1 = api.post("/v1/cases/CS-10231/comments", headers=h, json={"body": "Engaged storage team"})
    r2 = api.post("/v1/cases/CS-10231/comments", headers=h, json={"body": "Engaged storage team"})
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"] and r2.headers["Idempotent-Replayed"] == "true"
    assert r1.json()["author"] == "jdoe"
    case = api.get("/v1/cases/CS-10231", headers=bearer()).json()
    assert sum(1 for c in case["comments"] if c["body"] == "Engaged storage team") == 1


def test_comment_key_reuse_with_different_body_is_422(api):
    h = {**bearer(), "Idempotency-Key": "key-0002-abcdef"}
    api.post("/v1/cases/CS-10231/comments", headers=h, json={"body": "first"})
    r = api.post("/v1/cases/CS-10231/comments", headers=h, json={"body": "second"})
    assert r.status_code == 422 and r.json()["code"] == "idempotency-key-reuse"


def test_comment_keys_are_scoped_per_principal(api):
    body = {"body": "same text"}
    a = api.post("/v1/cases/CS-10231/comments", headers={**bearer("support_agent"), "Idempotency-Key": "shared-key-1"},
                 json=body)
    b = api.post("/v1/cases/CS-10231/comments", headers={**bearer("mulesoft"), "Idempotency-Key": "shared-key-1"},
                 json=body)
    assert a.json()["id"] != b.json()["id"]


def test_comment_validation_and_404(api):
    r = api.post("/v1/cases/CS-10231/comments", headers=bearer(), json={"body": "x"})
    assert r.status_code == 400 and r.json()["errors"][0]["location"] == "header.Idempotency-Key"
    r = api.post("/v1/cases/CS-10231/comments", headers={**bearer(), "Idempotency-Key": "k-12345678"},
                 json={"body": "x", "author": "ceo"})  # author cannot be spoofed
    assert r.status_code == 400
    r = api.post("/v1/cases/CS-99999/comments", headers={**bearer(), "Idempotency-Key": "k-87654321"},
                 json={"body": "x"})
    assert r.status_code == 404


def test_agent_comment_records_via(api):
    r = api.post("/v1/cases/CS-10231/comments",
                 headers={**bearer("support_agent", "support-copilot"), "Idempotency-Key": "agent-key-1"},
                 json={"body": "Drafted by copilot, approved by jdoe"})
    assert r.json()["author"] == "jdoe" and r.json()["via"] == "support-copilot"
    rows = api.app.state.deps.store.query("SELECT actor_sub, agent, action FROM audit_log")
    assert [tuple(x) for x in rows] == [("jdoe", "support-copilot", "case.comment.create")]


# ====================================================================== escalation + webhook
def test_escalation_flow_with_etag_and_signed_webhook(api):
    case = api.get("/v1/cases/CS-10231", headers=bearer())
    etag = case.headers["ETag"]
    body = {"reason": "renewal_risk"}

    r = api.post("/v1/cases/CS-10231/escalate", headers=bearer(), json=body)
    assert r.status_code == 428

    r = api.post("/v1/cases/CS-10231/escalate", headers={**bearer(), "If-Match": '"v1"'}, json=body)
    assert r.status_code == 412 and r.json()["code"] == "precondition-failed"

    r = api.post("/v1/cases/CS-10231/escalate", headers={**bearer(), "If-Match": etag}, json=body)
    assert r.status_code == 200 and r.json()["escalated"] is True
    assert r.headers["ETag"] != etag and r.json()["escalation"]["reason"] == "renewal_risk"

    r = api.post("/v1/cases/CS-10231/escalate", headers={**bearer(), "If-Match": r.headers["ETag"]}, json=body)
    assert r.status_code == 409 and r.json()["code"] == "already-escalated"

    # event-driven path: outbox -> dispatcher -> signed webhook -> receiver verifies signature
    asyncio.run(api.app.state.dispatcher.run_once())
    from receiver.app import received, rejected

    assert len(received) == 1 and not rejected
    evt = next(iter(received.values()))
    assert evt["type"] == "case.escalated" and evt["data"]["caseId"] == "CS-10231"
    assert "arrUsd" not in str(evt)
    from contract.spec import validate_schema_component

    assert validate_schema_component("CaseEscalatedEvent", evt) == []

    actions = [tuple(x) for x in api.app.state.deps.store.query("SELECT action, outcome FROM audit_log ORDER BY id")]
    assert ("case.escalate", "success") in actions and ("case.escalate", "denied") in actions


def test_escalation_business_rules(api):
    def esc(case_id, body):
        etag = api.get(f"/v1/cases/{case_id}", headers=bearer()).headers["ETag"]
        return api.post(f"/v1/cases/{case_id}/escalate", headers={**bearer(), "If-Match": etag}, json=body)

    assert esc("CS-10283", {"reason": "customer_impact"}).json()["code"] == "invalid-state-transition"  # closed
    assert esc("CS-10275", {"reason": "customer_impact"}).json()["code"] == "already-escalated"
    r = esc("CS-10232", {"reason": "customer_impact"})  # P3 needs justification
    assert r.status_code == 400 and r.json()["errors"][0]["location"] == "body.justification"
    assert esc("CS-10232", {"reason": "customer_impact",
                            "justification": "Blocks customer go-live scheduled this week"}).status_code == 200
    assert esc("CS-10231", {"reason": "not_a_reason"}).status_code == 400


def test_webhook_retries_then_dead_letters(make_api):
    api = make_api(webhook_max_attempts=2)
    store = api.app.state.deps.store
    from app.services.webhooks import create_subscription

    create_subscription(store, "http://receiver/does-not-exist", ["case.escalated"], None, "test")
    etag = api.get("/v1/cases/CS-10231", headers=bearer()).headers["ETag"]
    api.post("/v1/cases/CS-10231/escalate", headers={**bearer(), "If-Match": etag}, json={"reason": "customer_impact"})
    asyncio.run(api.app.state.dispatcher.run_once())
    rows = {r["url"]: r["status"] for r in store.query(
        "SELECT s.url, d.status FROM webhook_deliveries d JOIN webhook_subscriptions s ON s.id=d.subscription_id")}
    assert rows["http://receiver/webhooks/case-escalated"] == "delivered"
    assert rows["http://receiver/does-not-exist"] == "dead"  # 404 is non-retryable


def test_webhook_subscription_api_hides_secret(api):
    h = bearer("mulesoft")
    r = api.post("/v1/webhooks/subscriptions", headers=h,
                 json={"url": "https://hooks.example.internal/esc", "events": ["case.escalated"]})
    assert r.status_code == 201 and r.json()["secret"].startswith("whsec_")
    listed = api.get("/v1/webhooks/subscriptions", headers=h).json()["data"]
    assert all("secret" not in s for s in listed)
    r = api.post("/v1/webhooks/subscriptions", headers=h,
                 json={"url": "http://169.254.169.254/latest", "events": ["case.escalated"]})
    assert r.status_code == 400


# ====================================================================== cross-cutting
def test_correlation_id_echoed_and_in_problem(api):
    r = api.get("/v1/customers/ACC-555", headers={**bearer(), "X-Correlation-ID": "trace-42"})
    assert r.headers["X-Correlation-ID"] == "trace-42" and r.json()["correlationId"] == "trace-42"


def test_rate_limit_headers_and_429(make_api):
    api = make_api()
    from app import auth
    from app.ratelimit import RateLimiter

    auth.rate_limiter.__init__(per_min=3, agent_per_min=2)
    try:
        h = bearer("support_agent", "support-copilot")
        r1 = api.get("/v1/cases?limit=1", headers=h)
        assert r1.headers["RateLimit-Limit"] == "2"
        api.get("/v1/cases?limit=1", headers=h)
        r = api.get("/v1/cases?limit=1", headers=h)
        assert r.status_code == 429 and r.json()["code"] == "rate-limited" and int(r.headers["Retry-After"]) >= 1
        # human traffic of the same user is a separate bucket
        assert api.get("/v1/cases?limit=1", headers=bearer("support_agent")).status_code == 200
    finally:
        auth.rate_limiter.__init__(per_min=1000, agent_per_min=1000)
        assert isinstance(auth.rate_limiter, RateLimiter)
