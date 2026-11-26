#!/usr/bin/env python3
"""Generates postman/collection.json + postman/environment.json (functional + regression checks).

Run: python3 scripts/build_postman.py      Execute: make postman (newman) or import into Postman.
"""
import json
import uuid
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "postman"

# Collection-level pre-request: mint dev JWTs for each persona (stand-in for the IdP's token endpoint).
MINT = r"""
function b64url(wordArrayOrString) {
  const wa = typeof wordArrayOrString === 'string' ? CryptoJS.enc.Utf8.parse(wordArrayOrString) : wordArrayOrString;
  return CryptoJS.enc.Base64.stringify(wa).replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');
}
function mint(sub, clientId, scope, agent) {
  const now = Math.floor(Date.now() / 1000);
  const claims = {iss: 'https://idp.example.internal', aud: 'customer-platform-api', sub: sub,
                  client_id: clientId, scope: scope, iat: now, exp: now + 3600};
  if (agent) { claims.act = {sub: agent}; }
  const input = b64url(JSON.stringify({alg: 'HS256', typ: 'JWT'})) + '.' + b64url(JSON.stringify(claims));
  return input + '.' + b64url(CryptoJS.HmacSHA256(input, pm.environment.get('jwtSecret')));
}
pm.variables.set('token_support', mint('jdoe', 'support-console', 'cases:read cases:comment cases:escalate customers:read'));
pm.variables.set('token_finance', mint('fmiller', 'finance-portal', 'customers:read customers:financials:read cases:read'));
pm.variables.set('token_readonly', mint('asmith', 'cs-dashboard', 'cases:read customers:read'));
pm.variables.set('token_copilot', mint('jdoe', 'support-copilot', 'cases:read cases:comment cases:escalate customers:read', 'support-copilot'));
"""

PROBLEM_CHECK = """
pm.test('problem+json error model', () => {
  pm.expect(pm.response.headers.get('Content-Type')).to.include('application/problem+json');
  const p = pm.response.json();
  ['type','title','status','code','correlationId'].forEach(k => pm.expect(p).to.have.property(k));
  pm.expect(p.status).to.eql(pm.response.code);
});
"""


def req(name, method, path, *, token="token_support", headers=None, body=None, tests="", pre="", base="baseUrl"):
    h = [{"key": "Authorization", "value": "Bearer {{%s}}" % token}] if token else []
    for k, v in (headers or {}).items():
        h.append({"key": k, "value": v})
    item = {
        "name": name,
        "request": {"method": method, "header": h, "url": "{{%s}}%s" % (base, path)},
        "event": [],
    }
    if body is not None:
        item["request"]["body"] = {"mode": "raw", "raw": json.dumps(body, indent=2),
                                   "options": {"raw": {"language": "json"}}}
        h.append({"key": "Content-Type", "value": "application/json"})
    if pre:
        item["event"].append({"listen": "prerequest", "script": {"type": "text/javascript", "exec": pre.strip().split("\n")}})
    if tests:
        item["event"].append({"listen": "test", "script": {"type": "text/javascript", "exec": tests.strip().split("\n")}})
    return item


def status(code):
    return f"pm.test('status {code}', () => pm.response.to.have.status({code}));\n"


functional = [
    req("Reset mock upstreams (makes the run repeatable)", "POST", "/admin/reset", token=None, base="mocksUrl",
        tests=status(200)),
    req("Readiness incl. circuit breakers", "GET", "/health/ready", token=None,
        tests=status(200) + "pm.test('breakers closed', () => pm.expect(pm.response.json().upstreams.cases).to.eql('closed'));"),
    req("Customer 360 as Support - ARR redacted", "GET", "/v1/customers/ACC-007",
        tests=status(200) + """
const b = pm.response.json();
pm.test('aggregated view', () => { pm.expect(b.supportTier).to.eql('Platinum'); pm.expect(b.usage.latestMonth).to.eql('2026-10'); });
pm.test('ARR redacted for support', () => { pm.expect(b).to.not.have.property('arrUsd'); pm.expect(b.redactedFields).to.include('arrUsd'); });
pm.test('rate-limit headers', () => pm.expect(pm.response.headers.has('RateLimit-Remaining')).to.be.true);
pm.test('correlation id', () => pm.expect(pm.response.headers.has('X-Correlation-ID')).to.be.true);
"""),
    req("Customer 360 as Finance - ARR visible", "GET", "/v1/customers/ACC-007", token="token_finance",
        tests=status(200) + "pm.test('ARR visible to finance', () => pm.expect(pm.response.json().arrUsd).to.eql(920000));"),
    req("Account id normalisation + XML feed override (ACC-77)", "GET", "/v1/customers/ACC-77",
        tests=status(200) + """
const b = pm.response.json();
pm.test('normalised id', () => pm.expect(b.id).to.eql('ACC-077'));
pm.test('XML renewal overrides CSV', () => pm.expect(b.contract.daysToRenewal).to.be.above(200));
"""),
    req("GOLDEN: Platinum, P1 open > 48h, renewal <= 90d", "GET",
        "/v1/cases?priority=P1&status=open,in_progress,pending_customer&customerTier=Platinum&renewalWithinDays=90&openedBefore={{cutoff48h}}",
        pre="pm.variables.set('cutoff48h', new Date(Date.now() - 48*3600*1000).toISOString().replace(/\\.\\d+Z$/, 'Z'));",
        tests=status(200) + """
const ids = pm.response.json().data.map(c => c.id).sort();
pm.test('exactly the expected cases', () => pm.expect(ids).to.eql(['CS-10231', 'CS-10240']));
"""),
    req("Cases page 1 (limit=5, sort=priority)", "GET", "/v1/cases?limit=5&sort=priority",
        tests=status(200) + """
const b = pm.response.json();
pm.test('5 items + cursor', () => { pm.expect(b.data.length).to.eql(5); pm.expect(b.page.hasMore).to.be.true; });
pm.collectionVariables.set('cursor', b.page.nextCursor);
pm.collectionVariables.set('page1', JSON.stringify(b.data.map(c => c.id)));
"""),
    req("Cases page 2 via cursor (no overlap)", "GET", "/v1/cases?limit=5&sort=priority&cursor={{cursor}}",
        tests=status(200) + """
const p1 = JSON.parse(pm.collectionVariables.get('page1'));
const p2 = pm.response.json().data.map(c => c.id);
pm.test('no duplicates across pages', () => p2.forEach(id => pm.expect(p1).to.not.include(id)));
"""),
    req("Get case (ETag)", "GET", "/v1/cases/CS-10231",
        tests=status(200) + "pm.test('has ETag', () => pm.expect(pm.response.headers.get('ETag')).to.match(/^\"v\\d+\"$/));\n"
                            "pm.collectionVariables.set('etag', pm.response.headers.get('ETag'));"),
    req("Add comment (idempotent create)", "POST", "/v1/cases/CS-10231/comments",
        headers={"Idempotency-Key": "{{idemKey}}"}, body={"body": "Engaged storage engineering; next update in 2h."},
        pre="pm.collectionVariables.set('idemKey', 'pm-' + Date.now() + '-' + Math.floor(Math.random()*1e6));",
        tests=status(201) + """
const c = pm.response.json();
pm.test('author from token, not body', () => pm.expect(c.author).to.eql('jdoe'));
pm.collectionVariables.set('commentId', c.id);
"""),
    req("Replay same Idempotency-Key -> same comment, no duplicate", "POST", "/v1/cases/CS-10231/comments",
        headers={"Idempotency-Key": "{{idemKey}}"}, body={"body": "Engaged storage engineering; next update in 2h."},
        tests=status(201) + """
pm.test('replayed', () => pm.expect(pm.response.headers.get('Idempotent-Replayed')).to.eql('true'));
pm.test('same comment id', () => pm.expect(pm.response.json().id).to.eql(pm.collectionVariables.get('commentId')));
"""),
    req("Agent (delegated token) comment records via", "POST", "/v1/cases/CS-10231/comments", token="token_copilot",
        headers={"Idempotency-Key": "{{idemKey2}}"}, body={"body": "Drafted by Support Copilot, approved by jdoe"},
        pre="pm.collectionVariables.set('idemKey2', 'pm-agent-' + Date.now());",
        tests=status(201) + "pm.test('on behalf of user, via agent', () => { const c = pm.response.json(); "
                            "pm.expect(c.author).to.eql('jdoe'); pm.expect(c.via).to.eql('support-copilot'); });"),
    req("Escalate without If-Match -> 428", "POST", "/v1/cases/CS-10231/escalate", body={"reason": "renewal_risk"},
        tests=status(428) + PROBLEM_CHECK),
    req("Escalate with stale ETag -> 412", "POST", "/v1/cases/CS-10231/escalate", headers={"If-Match": '"v1"'},
        body={"reason": "renewal_risk"}, tests=status(412) + PROBLEM_CHECK),
    req("Get case (fresh ETag after comments)", "GET", "/v1/cases/CS-10231",
        tests=status(200) + "pm.collectionVariables.set('etag', pm.response.headers.get('ETag'));"),
    req("Escalate with current ETag -> 200", "POST", "/v1/cases/CS-10231/escalate", headers={"If-Match": "{{etag}}"},
        body={"reason": "renewal_risk", "justification": "Platinum, P1 open 72h, renewal within 90 days"},
        tests=status(200) + """
pm.test('escalated', () => pm.expect(pm.response.json().escalated).to.be.true);
pm.test('new ETag', () => pm.expect(pm.response.headers.get('ETag')).to.not.eql(pm.collectionVariables.get('etag')));
pm.collectionVariables.set('etag', pm.response.headers.get('ETag'));
"""),
    req("Escalate again -> 409 already-escalated", "POST", "/v1/cases/CS-10231/escalate",
        headers={"If-Match": "{{etag}}"}, body={"reason": "renewal_risk"},
        tests=status(409) + PROBLEM_CHECK + "pm.test('code', () => pm.expect(pm.response.json().code).to.eql('already-escalated'));"),
    req("Webhook received + signature verified by receiver", "GET", "/received", token=None, base="receiverUrl",
        pre="setTimeout(() => {}, 2500);  // dispatcher polls the outbox every 1s",
        tests=status(200) + """
const r = pm.response.json();
pm.test('case.escalated delivered', () => pm.expect(r.received.map(e => e.data.caseId)).to.include('CS-10231'));
pm.test('no signature rejections', () => pm.expect(r.rejected.length).to.eql(0));
pm.test('thin event: no ARR', () => pm.expect(JSON.stringify(r.received)).to.not.include('arr'));
"""),
]

regression = [
    req("401 without token", "GET", "/v1/cases", token=None, tests=status(401) + PROBLEM_CHECK),
    req("401 with alg=none token", "GET", "/v1/cases", token=None,
        headers={"Authorization": "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0."}, tests=status(401)),
    req("403 read-only user cannot escalate", "POST", "/v1/cases/CS-10240/escalate", token="token_readonly",
        headers={"If-Match": '"v5"'}, body={"reason": "customer_impact"}, tests=status(403) + PROBLEM_CHECK),
    req("400 invalid enum, field-level error", "GET", "/v1/cases?priority=P9", tests=status(400) + PROBLEM_CHECK +
        "pm.test('location', () => pm.expect(pm.response.json().errors[0].location).to.eql('query.priority'));"),
    req("400 limit out of range", "GET", "/v1/cases?limit=1000", tests=status(400) + PROBLEM_CHECK),
    req("400 cursor replayed with other filters", "GET", "/v1/cases?limit=5&sort=priority&priority=P1&cursor={{cursor}}",
        tests=status(400) + "pm.test('invalid-cursor', () => pm.expect(pm.response.json().code).to.eql('invalid-cursor'));"),
    req("400 missing Idempotency-Key", "POST", "/v1/cases/CS-10231/comments", body={"body": "x"},
        tests=status(400) + PROBLEM_CHECK),
    req("422 Idempotency-Key reused with different body", "POST", "/v1/cases/CS-10231/comments",
        headers={"Idempotency-Key": "{{idemKey}}"}, body={"body": "DIFFERENT body"},
        tests=status(422) + PROBLEM_CHECK),
    req("400 unknown body field (author spoofing) rejected", "POST", "/v1/cases/CS-10231/comments",
        headers={"Idempotency-Key": "pm-spoof-" + uuid.uuid4().hex[:8]}, body={"body": "x", "author": "ceo"},
        tests=status(400)),
    req("409 cannot escalate closed case", "POST", "/v1/cases/CS-10283/escalate", headers={"If-Match": '"v4"'},
        body={"reason": "customer_impact"},
        tests=status(409) + "pm.test('invalid-state-transition', () => pm.expect(pm.response.json().code).to.eql('invalid-state-transition'));"),
    req("404 unknown customer", "GET", "/v1/customers/ACC-555", tests=status(404) + PROBLEM_CHECK),
    req("Correlation id echoed into problem", "GET", "/v1/customers/ACC-555",
        headers={"X-Correlation-ID": "postman-trace-1"},
        tests="pm.test('echoed', () => { pm.expect(pm.response.headers.get('X-Correlation-ID')).to.eql('postman-trace-1'); "
              "pm.expect(pm.response.json().correlationId).to.eql('postman-trace-1'); });"),
    req("Inject fault: usage warehouse down", "POST", "/admin/faults", token=None, base="mocksUrl",
        body={"usage": "down"}, tests=status(200)),
    req("Degraded customer view (usage down) still 200", "GET", "/v1/customers/ACC-007",
        tests=status(200) + """
const b = pm.response.json();
pm.test('degraded flag', () => { pm.expect(b.degraded).to.be.true; pm.expect(b.degradedSources).to.include('usage'); });
pm.test('entitlement still served', () => pm.expect(b.supportTier).to.eql('Platinum'));
"""),
    req("Clear faults", "POST", "/admin/faults", token=None, base="mocksUrl", body={"usage": "ok"},
        tests=status(200)),
]

collection = {
    "info": {"_postman_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "customer-platform-api")),
             "name": "Customer Entitlement & Support Case API",
             "description": "Functional + regression checks. Generated by scripts/build_postman.py. "
                            "Run with `make postman` (newman) against `make run`.",
             "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
    "event": [{"listen": "prerequest", "script": {"type": "text/javascript", "exec": MINT.strip().split("\n")}}],
    "variable": [{"key": "cursor", "value": ""}, {"key": "etag", "value": ""}, {"key": "idemKey", "value": ""}],
    "item": [{"name": "1. Functional flow", "item": functional},
             {"name": "2. Regression / negative & resilience", "item": regression}],
}
environment = {
    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "customer-platform-local")),
    "name": "local (docker compose)",
    "values": [
        {"key": "baseUrl", "value": "http://localhost:8080", "enabled": True},
        {"key": "mocksUrl", "value": "http://localhost:9000", "enabled": True},
        {"key": "receiverUrl", "value": "http://localhost:9100", "enabled": True},
        {"key": "jwtSecret", "value": "dev-only-not-a-secret-change-me", "enabled": True},
    ],
}
OUT.mkdir(exist_ok=True)
(OUT / "collection.json").write_text(json.dumps(collection, indent=2) + "\n")
(OUT / "environment.json").write_text(json.dumps(environment, indent=2) + "\n")
print(f"wrote {OUT/'collection.json'} ({len(functional)} functional + {len(regression)} regression requests)")
