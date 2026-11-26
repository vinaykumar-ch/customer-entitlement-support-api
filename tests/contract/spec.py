"""Contract validation helpers: validate real responses against openapi.yaml (the contract of record).

Used two ways:
  * every call made through the `api` fixture in integration tests is validated automatically;
  * explicit contract tests in tests/contract/test_contract.py.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

SPEC_PATH = Path(__file__).resolve().parents[2] / "openapi.yaml"
URN = "urn:contract"


@lru_cache
def spec() -> dict:
    return yaml.safe_load(SPEC_PATH.read_text())


@lru_cache
def _registry_and_spec() -> tuple[Registry, dict]:
    # rewrite local refs to an absolute URN so sub-schemas can be validated standalone
    s = json.loads(json.dumps(spec()).replace('"#/components/', f'"{URN}#/components/'))
    registry = Registry().with_resource(URN, Resource.from_contents(s, default_specification=DRAFT202012))
    return registry, s


def _resolve(obj: dict) -> dict:
    while "$ref" in obj:
        ref = obj["$ref"].split("#/", 1)[1]
        node = spec()
        for part in ref.split("/"):
            node = node[part]
        obj = node
    return obj


@lru_cache
def _path_patterns() -> list[tuple[re.Pattern, str]]:
    out = []
    for p in spec()["paths"]:
        rx = "^" + re.sub(r"\{[^/]+\}", r"[^/]+", p) + "$"
        out.append((re.compile(rx), p))
    return out


def match_path(concrete: str) -> str | None:
    for rx, template in _path_patterns():
        if rx.match(concrete):
            return template
    return None


def validate_instance(schema_ref_or_schema: dict, instance) -> list[str]:
    registry, s = _registry_and_spec()
    schema = json.loads(json.dumps(schema_ref_or_schema).replace('"#/components/', f'"{URN}#/components/'))
    v = Draft202012Validator(schema, registry=registry)
    return [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in v.iter_errors(instance)]


def validate_schema_component(name: str, instance) -> list[str]:
    return validate_instance({"$ref": f"#/components/schemas/{name}"}, instance)


class ContractViolation(AssertionError):
    pass


def assert_response_conforms(method: str, url_path: str, status: int, headers, body_bytes: bytes) -> None:
    template = match_path(url_path)
    if template is None:
        raise ContractViolation(f"{method} {url_path}: path not in contract")
    op = spec()["paths"][template].get(method.lower())
    if op is None:
        raise ContractViolation(f"{method} {template}: operation not in contract")
    responses = op["responses"]
    resp_def = responses.get(str(status)) or responses.get(f"{str(status)[0]}XX") or responses.get("default")
    if resp_def is None:
        raise ContractViolation(f"{method} {template}: status {status} not documented (documented: {list(responses)})")
    resp_def = _resolve(resp_def)
    content = resp_def.get("content")
    if not content:
        return
    ctype = (headers.get("content-type") or "").split(";")[0].strip()
    if ctype not in content:
        raise ContractViolation(f"{method} {template} {status}: content-type {ctype!r} not in {list(content)}")
    schema = content[ctype].get("schema")
    if schema is None:
        return
    errors = validate_instance(schema, json.loads(body_bytes))
    if errors:
        raise ContractViolation(f"{method} {template} {status}: body violates contract:\n  " + "\n  ".join(errors[:10]))
    # declared headers that we promise on success
    for h in (resp_def.get("headers") or {}):
        if h in ("ETag", "X-Correlation-ID", "Retry-After") and h.lower() not in {k.lower() for k in headers}:
            raise ContractViolation(f"{method} {template} {status}: missing documented header {h}")
