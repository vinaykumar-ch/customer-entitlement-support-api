import time
from datetime import datetime, timezone

import jwt
import pytest

from app.adapters.cases import normalize_case
from app.adapters.common import normalize_account_id
from app.auth import decode_token
from app.errors import ProblemException
from app.pagination import encode_cursor, keyset_page
from app.ratelimit import TokenBucket
from app.services.cases import check_escalation_rules
from app.signing import InvalidSignature, sign, verify
from mint_token import mint


# ---------------------------------------------------------------- normalisation (anti-corruption layer)
@pytest.mark.parametrize("raw,expected", [("ACC-77", "ACC-077"), ("acc-007", "ACC-007"), ("ACC7", "ACC-007"),
                                          ("ACC-1234", "ACC-1234")])
def test_normalize_account_id(raw, expected):
    assert normalize_account_id(raw) == expected


def test_normalize_case_handles_upstream_capitalised_keys():
    c = normalize_case({"id": "CS-1", "accountId": "ACC-7", "priority": "p1", "Status": "Open",
                        "openedAt": "2026-10-24T08:12:00Z", "subject": "x",
                        "Comments": [{"author": "jdoe", "body": "Investigating", "at": "2026-10-24T09:00:00Z"}]})
    assert (c.account_id, c.priority, c.status, len(c.comments)) == ("ACC-007", "P1", "open", 1)


# ---------------------------------------------------------------- cursor pagination
def test_keyset_pages_cover_everything_once():
    items = [{"id": f"CS-{i:03d}", "k": i % 4} for i in range(23)]
    seen, cursor = [], None
    while True:
        page, cursor = keyset_page(items, lambda x: x["k"], lambda x: x["id"], descending=True, limit=5,
                                   cursor=cursor, fhash="f")
        seen += [x["id"] for x in page]
        if not cursor:
            break
    assert sorted(seen) == sorted(x["id"] for x in items) and len(seen) == len(set(seen))


def test_cursor_rejected_when_filters_change():
    c = encode_cursor(1, "CS-001", "hashA")
    with pytest.raises(ProblemException) as e:
        keyset_page([], lambda x: x, lambda x: x, descending=False, limit=5, cursor=c, fhash="hashB")
    assert e.value.code == "invalid-cursor"


def test_garbage_cursor_rejected():
    with pytest.raises(ProblemException):
        keyset_page([], lambda x: x, lambda x: x, descending=False, limit=5, cursor="!!notbase64", fhash="h")


# ---------------------------------------------------------------- webhook signatures
def test_signature_roundtrip_and_tamper_detection():
    body = b'{"a":1}'
    now = int(time.time())
    sig = sign("s3cret", "evt_1", now, body)
    verify("s3cret", "evt_1", str(now), sig, body)
    with pytest.raises(InvalidSignature):
        verify("s3cret", "evt_1", str(now), sig, b'{"a":2}')
    with pytest.raises(InvalidSignature):
        verify("other", "evt_1", str(now), sig, body)


def test_signature_replay_window():
    old = int(time.time()) - 3600
    sig = sign("s", "evt", old, b"{}")
    with pytest.raises(InvalidSignature, match="tolerance"):
        verify("s", "evt", str(old), sig, b"{}")


def test_signature_rotation_accepts_any_listed_signature():
    now = int(time.time())
    header = sign("old", "e", now, b"x") + " " + sign("new", "e", now, b"x")
    verify("new", "e", str(now), header, b"x")


# ---------------------------------------------------------------- auth
def test_delegated_token_scopes_are_intersection_and_keep_human_subject():
    p = decode_token(mint("support_agent", "support-copilot"))
    assert p.sub == "jdoe" and p.agent == "support-copilot"
    assert "cases:escalate" in p.scopes


def test_agent_never_gets_financial_scope_even_for_finance_user():
    p = decode_token(mint("finance_analyst", "support-copilot"))
    assert "customers:financials:read" not in p.scopes and p.agent == "support-copilot"


def test_expired_and_wrong_audience_and_alg_none_rejected():
    with pytest.raises(ProblemException):
        decode_token(mint("support_agent", ttl=-120))
    bad_aud = jwt.encode({"sub": "x", "aud": "other", "iss": "https://idp.example.internal", "iat": 1,
                          "exp": 9999999999}, "dev-only-not-a-secret-change-me", algorithm="HS256")
    with pytest.raises(ProblemException):
        decode_token(bad_aud)
    none_tok = jwt.encode({"sub": "x"}, None, algorithm="none")
    with pytest.raises(ProblemException):
        decode_token(none_tok)


# ---------------------------------------------------------------- rate limit
def test_token_bucket_limits_and_refills():
    t = [0.0]
    b = TokenBucket(2, 1.0, clock=lambda: t[0])
    assert b.take().allowed and b.take().allowed
    d = b.take()
    assert not d.allowed and d.retry_after_s == 1
    t[0] = 1.0
    assert b.take().allowed


# ---------------------------------------------------------------- escalation rules
def _case(**kw):
    base = dict(id="CS-1", accountId="ACC-1", priority="P1", Status="open", openedAt="2026-11-01T00:00:00Z",
                subject="s", escalated=False, version=1, Comments=[])
    base.update(kw)
    return normalize_case(base)


@pytest.mark.parametrize("kw,code", [
    ({"Status": "closed"}, "invalid-state-transition"),
    ({"Status": "resolved"}, "invalid-state-transition"),
    ({"escalated": True}, "already-escalated"),
    ({"priority": "P3"}, "validation-error"),
])
def test_escalation_rules_reject(kw, code):
    with pytest.raises(ProblemException) as e:
        check_escalation_rules(_case(**kw), "customer_impact", None)
    assert e.value.code == code


def test_escalation_rules_accept_p3_with_justification():
    check_escalation_rules(_case(priority="P3"), "customer_impact", "Customer production restore blocked for 3 days")
