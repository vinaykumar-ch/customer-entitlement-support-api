# AI usage

**Tool:** Claude Code (Claude Opus models, in the VS Code extension), used as the pair programmer for the whole assignment.

## What I used it for
| Area | What AI did | What I did |
|---|---|---|
| Planning | Turned the PDF into a requirements checklist, architecture and build order | Chose the stack (Python/FastAPI) and the demo client (Claude Code); approved the plan |
| Contract | First draft of `openapi.yaml`: error catalogue, scopes, design notes | Reviewed naming, status codes and scopes |
| Code | Adapters, resilience, services, store, MCP server and guardrails | Reviewed it; ran it for real |
| Seed data | Fixtures that give the golden question one known answer, plus a distractor for each filter | Checked each distractor against the table in TESTEVALS.md |
| Tests and docs | Unit, integration, contract and MCP evals; Postman generator; `.md` drafts | Edited the docs for accuracy |

## What it got wrong, and what caught it
| # | Mistake | Caught by | Fix |
|---|---|---|---|
| 1 | **MCP server crashed on startup.** It added `from __future__ import annotations`, which turns type hints into strings; FastMCP needs the real types to build tool schemas. The code had only been syntax-checked, because the first laptop had no Python ≥ 3.10. | Eval E13, on the first real run in Docker (79 tests passed, this one failed) | Removed the import and left a comment explaining why |
| 2 | **`make fuzz` never worked as written.** The OpenAPI 3.1 flag was missing; then an unpinned Hypothesis release broke schemathesis. | Running it instead of trusting it | Added the flag; bisected versions and pinned `hypothesis` + `hypothesis-jsonschema` |
| 3 | **Contract too loose on `If-Match`** (a bare `string`). Some generated values were rejected by uvicorn before the app ran, returning `text/plain` instead of problem+json. | Schemathesis | The schema now uses the RFC 9110 entity-tag grammar; fuzzing then passed 132/132 |
| 4 | **Python version assumption:** `str \| None` in route signatures needs Python ≥ 3.10. | Running the tests on the host's 3.9 | Pinned the runtime to 3.12 in Docker |
| 5 | **Postman "tampered token" request** sent two `Authorization` headers. | My review | Sent that request without the persona token |
| 6 | **Overstated docs:** the `status="open"` failure was described as "hit in a live run" before any live run existed. | My review | Reworded; eval E2 reproduces it deterministically |
| 7 | **Idempotency TTL sweep claimed but never scheduled:** `idem_sweep()` exists, but nothing calls it. | Pre-submission review | Documented as a gap in DECISIONS.md §6 with the fix |
| 8 | **Bug in its own smoke script:** it read `cases` instead of `results`, so it reported FAIL on a correct server. | Reading the raw output | Fixed the script, not the server |
| 9 | **Dual-write gap:** the upstream case update and the local outbox write are not atomic. | Self-review of the design | Documented in DECISIONS.md with the production fix |

**Main lesson:** "it compiles" and "the tests are green" are claims to verify. The serious bugs (1–3) only appeared once things actually ran.

## How I verified the output
- **Contract:** every integration-test response is validated against `openapi.yaml`. A drift test fails if a route and the spec disagree in either direction. A mutation check confirmed these tests can fail: an injected bad enum and an undocumented method were both caught. Schemathesis fuzzes the running API.
- **Behaviour:** integration tests with fault injection (breaker opening, degraded mode, stale cache, webhook retry and dead-letter).
- **Results of the full run in Docker (Python 3.12):**
  - `make test`: 80 passed.
  - `make postman`: 70/70 assertions.
  - `make fuzz`: 132/132 checks.
  - `make mcp-smoke`: pass over the real stdio transport.
- **Live:** Claude Code connected to the MCP server answered the sample question; see `mcp/demo/transcript.md`.

## Decisions that were mine, not the AI's
- **Stack:** Python + FastAPI in Docker, with Claude Code as the demo client.
- **Scope:** what to build and what to leave out. A working core first; gaps are documented instead of built (DECISIONS.md §0 and §6).
- **Business rules:** what the platform and the agent should and should not do. Examples:
  - an "open" case means any non-closed status;
  - which cases can be escalated, and that escalation needs a justification;
  - ARR is visible only with Finance permission and never to the agent;
  - every agent write needs human confirmation.

The AI proposed implementations of these choices; I reviewed them and kept or changed them.
