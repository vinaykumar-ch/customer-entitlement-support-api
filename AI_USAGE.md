# How I used AI on this assignment

I used Claude Code (Claude Opus, in VS Code) as a pair programmer for the whole thing. It did a lot of the typing. I decided what to build, reviewed what it produced, and ran everything to check it.

## What it did and what I did

I made three kinds of decision myself: the stack, the scope, and the business rules.

- **Stack:** Python and FastAPI in Docker, with Claude Code as the client for the MCP demo.
- **Scope:** what to build properly and what to leave out and write up in DECISIONS.md instead.
- **Business rules:** what the platform and the agent should and shouldn't do. For example:
  - an "open" case means anything not resolved or closed;
  - which cases can be escalated, and that escalation needs a justification;
  - ARR is only visible to Finance and never to the agent;
  - every write the agent makes needs a human to confirm it first.

I used the AI for:
- breaking the PDF down into a checklist and a build plan;
- drafting the OpenAPI contract;
- writing most of the code, tests and docs.

I reviewed the contract's naming, status codes and scopes. I checked the seed data case by case, so the sample question has exactly one right answer and every distractor fails for the reason it's meant to. I also edited the docs wherever they claimed more than the code did.

## What it got wrong

These are the mistakes I found, roughly in order of how much they'd have mattered.

1. **The MCP server couldn't start.** The AI added `from __future__ import annotations` to the server file out of habit. That turns type hints into strings, but FastMCP needs the actual types to build each tool's schema, so the server crashed while registering its first tool. Nobody noticed at first because my first laptop only had Python 3.9: the MCP code had been syntax-checked but never actually imported. Eval E13 caught it on the first real run in Docker (79 tests passed and that one failed). I removed the import and left a comment explaining why it has to stay out.

2. **`make fuzz` had never worked.** The Makefile was missing the flag Schemathesis needs for OpenAPI 3.1. Once I added it, the run crashed on a dependency conflict: a newer Hypothesis release had broken it. I bisected versions until I found a combination that works, and pinned them in `requirements-dev.txt`.

3. **The contract was too loose on `If-Match`.** It said "any string". The fuzzer sent values that uvicorn rejects before our code even runs, and those came back as plain text instead of our error format. I tightened the schema to the proper ETag format from RFC 9110, and the fuzzer then passed all 132 checks.

4. **It assumed a Python version.** Route signatures used `str | None`, which needs Python 3.10 or newer. Running the tests on my laptop's 3.9 failed. The runtime is now pinned to 3.12 in Docker.

5. **The Postman "tampered token" test sent two `Authorization` headers.** I spotted this in review and fixed the generator.

6. **The docs overstated things.** An early draft described the "open vs in_progress" failure as something "we hit in a live run", before any live run had happened. I reworded it. Eval E2 reproduces it, and it was later reproduced live in the demo transcript.

7. **It claimed a cleanup job that doesn't exist.** The schema comments mention a TTL sweep for idempotency keys, and the function is there, but nothing ever calls it. I found this going through the code before submitting, and listed it in DECISIONS.md as a gap with the fix.

8. **Its own test script had a bug.** The MCP smoke test read a field called `cases` when the tool returns `results`, so it reported FAIL against a working server. I read the raw output, saw the server was right, and fixed the script.

9. **A design gap.** The update to the case system and the local outbox write aren't atomic. This came up when I reviewed the design. It's written up in DECISIONS.md with how I'd fix it in production.

The main thing I took from this: "it compiles" and "the tests are green" aren't the same as "it works". The three most serious problems only showed up when things actually ran.

## How I checked its work

- **Contract tests:** every response in the integration tests is validated against `openapi.yaml`, and a separate test fails if a route and the spec ever disagree. To make sure those tests weren't passing vacuously, I broke a response on purpose and added an undocumented method; both were caught.
- **Fault injection:** the integration tests switch the mock upstreams off or slow them down. That covers the circuit breaker, degraded responses, the stale cache, and webhook retries and dead-lettering.
- **Full run in Docker on Python 3.12:**
  - `make test`: 80 passed, both on my machine and from a fresh clone of the GitHub repo;
  - `make postman`: 70 of 70 assertions passed;
  - `make fuzz`: 132 of 132 checks passed;
  - `make mcp-smoke`: passed over the real stdio transport.
- **Live demo:** I ran the demo with Claude Code connected to the MCP server and recorded it in `mcp/demo/transcript.md`. It includes the sample question, a comment that needed my approval, the prompt-injection case and an ARR request.
