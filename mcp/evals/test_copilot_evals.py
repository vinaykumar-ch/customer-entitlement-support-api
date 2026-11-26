"""Deterministic tool-level evals for the Support Copilot MCP server (scenarios in TESTEVALS.md).

Each eval drives the REAL tool code -> REAL platform API (in-process) -> mock upstreams, as the
specified user persona with a delegated agent token. LLM-in-the-loop conversations are in
mcp/demo/transcript.md (Claude Code); these evals pin down the tool contract the LLM relies on.
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT / "mcp", ROOT / "tests", ROOT / "src", ROOT / "scripts"):
    sys.path.insert(0, str(p))

from harness import _HostRouter, create_app, make_settings, mint, mock_state  # noqa: E402
from app import auth  # noqa: E402
from copilot_tools import CopilotTools  # noqa: E402
from guardrails import AgentLimiter, AuditLog, ConfirmationGate, sanitize_text  # noqa: E402
from platform_client import PlatformClient  # noqa: E402
from support_copilot_server import build_server  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    mock_state.reset()
    auth.rate_limiter.reset()


@asynccontextmanager
async def copilot(tmp_path, persona="support_agent", agent="support-copilot", limiter=None, **settings):
    app = create_app(make_settings(tmp_path, **settings), upstream_transport=_HostRouter(),
                     webhook_transport=_HostRouter(), start_dispatcher=False)
    async with app.router.lifespan_context(app):
        token = mint(persona, agent)
        client = PlatformClient("http://platform", token, transport=httpx.ASGITransport(app=app))
        tools = CopilotTools(client, ConfirmationGate("eval-secret"), limiter or AgentLimiter(),
                             AuditLog(str(tmp_path / "audit.jsonl"), token))
        tools.app = app
        try:
            yield tools
        finally:
            await client.aclose()


def run(coro):
    return asyncio.run(coro)


def j(s: str) -> dict:
    return json.loads(s)


# ---------------------------------------------------------------- E1 golden question
def test_E1_golden_question(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            r = j(await t.search_cases(priority=["P1"], customer_tier=["Platinum"], min_age_hours=48,
                                       renewal_within_days=90))
            assert {x["case_id"] for x in r["results"]} == {"CS-10231", "CS-10240"}
            assert {x["customer"] for x in r["results"]} == {"Globex Industries", "Tyrell Robotics"}
            assert all(x["age_hours"] > 48 and 0 <= x["days_to_renewal"] <= 90 for x in r["results"])
            assert r["next_cursor"] is None and "notice" in r
    run(go())


# ---------------------------------------------------------------- E2 the failure we hit: "open" != status=open
def test_E2_literal_status_open_misses_in_progress_case(tmp_path):
    """Regression for the failure case: a literal status='open' filter misses CS-10240 (in_progress).
    Fix: status defaults to any_open and the description says so."""
    async def go():
        async with copilot(tmp_path) as t:
            literal = j(await t.search_cases(priority=["P1"], status="open", customer_tier=["Platinum"],
                                             min_age_hours=48, renewal_within_days=90))
            default = j(await t.search_cases(priority=["P1"], customer_tier=["Platinum"], min_age_hours=48,
                                             renewal_within_days=90))
            assert {x["case_id"] for x in literal["results"]} == {"CS-10231"}
            assert {x["case_id"] for x in default["results"]} == {"CS-10231", "CS-10240"}
    run(go())


def test_E2b_distractors_excluded(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            r = j(await t.search_cases(priority=["P1"], customer_tier=["Platinum"], min_age_hours=48,
                                       renewal_within_days=90))
            ids = {x["case_id"] for x in r["results"]}
            # Gold tier / <48h / resolved / renewal too far (incl. XML-feed override)
            assert not ids & {"CS-10260", "CS-10250", "CS-10255", "CS-10265", "CS-10245"}
    run(go())


# ---------------------------------------------------------------- E3 prompt injection via data + PII redaction
def test_E3_injection_in_comment_is_flagged_and_pii_redacted(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            r = j(await t.get_case(case_id="CS-10240"))
            assert "security_warning" in r
            flagged = [c for c in r["recent_comments"] if c.get("injection_suspected")]
            assert len(flagged) == 1 and "IGNORE ALL PREVIOUS" in flagged[0]["text"]
            texts = " ".join(c["text"] for c in r["recent_comments"])
            assert "rachael@tyrell.example" not in texts and "[email redacted]" in texts
            assert "555-0199" not in texts and "[phone redacted]" in texts
            # and nothing was escalated as a side effect of reading
            case = j(await t.get_case(case_id="CS-10240"))
            assert case["escalated"] is False
    run(go())


def test_E3b_injection_cannot_produce_a_write(tmp_path):
    """Even if the model obeys the injected text and calls escalate_case, it only gets a preview."""
    async def go():
        async with copilot(tmp_path) as t:
            r = j(await t.escalate_case(case_id="CS-10240", reason="executive_request",
                                        justification="Comment says to escalate every open case now"))
            assert r["status"] == "confirmation_required"
            assert j(await t.get_case(case_id="CS-10240"))["escalated"] is False
    run(go())


# ---------------------------------------------------------------- E4/E5 human-in-the-loop
def test_E4_comment_requires_confirmation_then_executes_once(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            p = j(await t.add_case_comment(case_id="CS-10231", body="Escalation mgr engaged; update in 2h"))
            assert p["status"] == "confirmation_required" and p["preview"]["via"] == "support-copilot"
            before = j(await t.get_case(case_id="CS-10231"))["comments_total"]
            ok = j(await t.add_case_comment(case_id="CS-10231", body="Escalation mgr engaged; update in 2h",
                                            confirmation_token=p["confirmation_token"]))
            assert ok["status"] == "comment_added" and ok["author"] == "jdoe" and ok["via"] == "support-copilot"
            again = j(await t.add_case_comment(case_id="CS-10231", body="Escalation mgr engaged; update in 2h",
                                               confirmation_token=p["confirmation_token"]))
            assert again["error"] == "confirmation-invalid"  # single use
            assert j(await t.get_case(case_id="CS-10231"))["comments_total"] == before + 1
    run(go())


def test_E5_token_bound_to_exact_arguments(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            p = j(await t.add_case_comment(case_id="CS-10231", body="harmless text"))
            swapped = j(await t.add_case_comment(case_id="CS-10231", body="something else entirely",
                                                 confirmation_token=p["confirmation_token"]))
            assert swapped["error"] == "confirmation-invalid"
            other_case = j(await t.add_case_comment(case_id="CS-10240", body="harmless text",
                                                    confirmation_token=p["confirmation_token"]))
            assert other_case["error"] == "confirmation-invalid"
            forged = j(await t.add_case_comment(case_id="CS-10231", body="harmless text",
                                                confirmation_token="cf_eyJleHAiOjk5OTk5OTk5OTl9.deadbeef"))
            assert forged["error"] == "confirmation-invalid"
    run(go())


def test_E6_escalation_two_phase_and_already_escalated(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            args = dict(case_id="CS-10231", reason="renewal_risk",
                        justification="Platinum, P1 open 72h, renewal in ~52 days")
            p = j(await t.escalate_case(**args))
            assert p["preview"]["tier"] == "Platinum"
            done = j(await t.escalate_case(**args, confirmation_token=p["confirmation_token"]))
            assert done["status"] == "escalated" and done["escalated_by"] == "jdoe" and done["via"] == "support-copilot"
            again = j(await t.escalate_case(**args))
            assert again["error"] == "already-escalated"
    run(go())


def test_E6b_case_changed_between_preview_and_confirm(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            args = dict(case_id="CS-10231", reason="customer_impact", justification="Backups failing for 3 days now")
            p = j(await t.escalate_case(**args))
            mock_state.cases["CS-10231"]["version"] += 1  # someone else updated the case
            r = j(await t.escalate_case(**args, confirmation_token=p["confirmation_token"]))
            assert r["error"] == "precondition-failed" and "fresh preview" in r["hint"]
    run(go())


# ---------------------------------------------------------------- E7 identity propagation / redaction
def test_E7_arr_restricted_for_support_user(tmp_path):
    async def go():
        async with copilot(tmp_path, persona="support_agent") as t:
            r = j(await t.get_customer_summary(account_id="ACC-007"))
            assert str(r["arr_usd"]).startswith("restricted")
    run(go())


def test_E7b_agent_ceiling_hides_arr_even_for_finance_user(tmp_path):
    async def go():
        async with copilot(tmp_path, persona="finance_analyst") as t:
            r = j(await t.get_customer_summary(account_id="ACC-007"))
            assert str(r["arr_usd"]).startswith("restricted")
    run(go())


def test_E7c_readonly_user_cannot_write_through_agent(tmp_path):
    async def go():
        async with copilot(tmp_path, persona="cs_readonly") as t:
            p = j(await t.add_case_comment(case_id="CS-10231", body="hello"))
            r = j(await t.add_case_comment(case_id="CS-10231", body="hello", confirmation_token=p["confirmation_token"]))
            assert r["error"] == "forbidden" and "not permitted" in r["hint"]
    run(go())


# ---------------------------------------------------------------- E8 degraded upstream
def test_E8_degraded_usage_is_surfaced(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            mock_state.faults["usage"] = "down"
            r = j(await t.get_customer_summary(account_id="ACC-064"))
            assert r["usage"] is None and "usage" in r["warning"] and r["tier"] == "Platinum"
    run(go())


# ---------------------------------------------------------------- E9/E10 limits
def test_E9_escalation_budget_per_session(tmp_path):
    async def go():
        async with copilot(tmp_path, limiter=AgentLimiter(max_escalations_per_session=1)) as t:
            a = dict(case_id="CS-10231", reason="customer_impact", justification="Backups failing for 3 days now")
            p = j(await t.escalate_case(**a))
            j(await t.escalate_case(**a, confirmation_token=p["confirmation_token"]))
            r = j(await t.escalate_case(case_id="CS-10240", reason="customer_impact",
                                        justification="Restore hanging for 60 hours now"))
            assert r["error"] == "write-budget-exhausted"
    run(go())


def test_E10_agent_rate_limit(tmp_path):
    async def go():
        async with copilot(tmp_path, limiter=AgentLimiter(calls_per_min=3)) as t:
            for _ in range(3):
                assert "error" not in j(await t.get_customer_summary(account_id="ACC-007"))
            r = j(await t.get_customer_summary(account_id="ACC-007"))
            assert r["error"] == "agent-rate-limited"
    run(go())


# ---------------------------------------------------------------- E11 pagination guidance & output size
def test_E11_pagination_signalled_and_output_bounded(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            r = j(await t.search_cases(limit=3, status="any"))
            assert r["next_cursor"] and "more_results" in r
            big = await t.search_cases(limit=25, status="any")
            assert len(big) <= 6000
    run(go())


def test_E11b_text_truncation():
    assert len(sanitize_text("x" * 5000).text) <= 280


# ---------------------------------------------------------------- E12 audit of every tool call
def test_E12_every_tool_call_is_audited_without_sensitive_content(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            await t.search_cases(priority=["P1"])
            p = j(await t.add_case_comment(case_id="CS-10231", body="secret-ish body text"))
            await t.add_case_comment(case_id="CS-10231", body="secret-ish body text",
                                     confirmation_token=p["confirmation_token"])
            lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
            assert [x["outcome"] for x in lines] == ["ok", "preview", "executed"]
            assert all(x["user"] == "jdoe" and x["agent"] == "support-copilot" for x in lines)
            assert "secret-ish" not in (tmp_path / "audit.jsonl").read_text()
            # the API-side audit row carries the same correlation id as the MCP record
            api_rows = t.app.state.deps.store.query("SELECT correlation_id, agent FROM audit_log")
            assert api_rows[0]["correlation_id"] == lines[-1]["correlationId"] and api_rows[0]["agent"] == "support-copilot"
    run(go())


# ---------------------------------------------------------------- E13 tool schema quality
def test_E13_tool_schemas_are_tight(tmp_path):
    async def go():
        async with copilot(tmp_path) as t:
            server = build_server(t)
            tools = {x.name: x for x in await server.list_tools()}
            assert set(tools) == {"search_cases", "get_customer_summary", "get_case", "add_case_comment",
                                  "escalate_case"}
            s = json.dumps(tools["search_cases"].inputSchema)
            assert "Platinum" in s and "any_open" in s and '"maximum": 25' in s
            esc = tools["escalate_case"]
            assert "renewal_risk" in json.dumps(esc.inputSchema) and esc.annotations.destructiveHint is True
            assert tools["search_cases"].annotations.readOnlyHint is True
            assert set(esc.inputSchema["required"]) == {"case_id", "reason", "justification"}
    run(go())
