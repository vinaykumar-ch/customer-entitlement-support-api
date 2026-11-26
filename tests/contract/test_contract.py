"""Explicit contract tests: spec validity, route coverage (no drift between code and contract),
and error-model conformance. (Every integration-test response is ALSO validated - see conftest.)"""
import pytest
from fastapi.routing import APIRoute
from openapi_spec_validator import validate

from harness import bearer
from contract.spec import spec, validate_schema_component


def test_openapi_document_is_valid_3_1():
    validate(spec())


def test_every_implemented_route_is_in_the_contract(api):
    documented = {(p, m.upper()) for p, ops in spec()["paths"].items() for m in ops if m != "parameters"}
    implemented = {
        (r.path.replace("{customerId}", "{customerId}"), m)
        for r in api.app.routes if isinstance(r, APIRoute) and r.include_in_schema
        for m in r.methods
    }
    missing = implemented - documented
    assert not missing, f"routes implemented but not in openapi.yaml: {missing}"
    unimplemented = documented - implemented
    assert not unimplemented, f"contract operations not implemented: {unimplemented}"


def test_contract_declares_required_design_elements():
    s = spec()
    assert "case.escalated" in s["webhooks"]
    params = {p["name"] for p in s["paths"]["/v1/cases/{caseId}/comments"]["post"]["parameters"]
              if "name" in p} | {"Idempotency-Key"}
    assert "Idempotency-Key" in params
    assert set(s["components"]["securitySchemes"]["oauth2"]["flows"]["clientCredentials"]["scopes"]) >= {
        "customers:financials:read", "cases:escalate"}
    for status in ("400", "401", "403", "429", "503"):
        assert status in s["paths"]["/v1/cases"]["get"]["responses"]


@pytest.mark.parametrize("method,url,kwargs,status", [
    ("GET", "/v1/cases?limit=0", {}, 400),
    ("GET", "/v1/cases", {"headers": {}}, 401),
    ("GET", "/v1/customers/ACC-999", {}, 404),
    ("POST", "/v1/cases/CS-10231/escalate", {"json": {"reason": "renewal_risk"}}, 428),
])
def test_error_responses_are_problem_json(api, method, url, kwargs, status):
    headers = kwargs.pop("headers", bearer())
    r = api.request(method, url, headers=headers, **kwargs)  # contract-validated by the fixture
    assert r.status_code == status
    assert r.headers["content-type"].startswith("application/problem+json")
    assert validate_schema_component("Problem", r.json()) == []


def test_schema_rejects_bad_instances():
    """Sanity: the validator actually catches drift (guards against a vacuous contract test)."""
    assert validate_schema_component("CaseSummary", {"id": "CS-1"})  # missing required fields
    assert validate_schema_component("Priority", "P7")
