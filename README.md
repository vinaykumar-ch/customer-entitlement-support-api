# Customer Entitlement & Support Case API

A platform API that sits in front of three systems: a **Case system** (Salesforce-like, JSON REST), an **Entitlement system** (NetSuite-like, CSV export plus an XML change feed) and a **Usage warehouse** (Snowflake-like, SQL). It serves two kinds of consumer:
- iPaaS tools and apps, over **REST**, using `openapi.yaml`.
- An AI **Support Copilot**, over **MCP**, through the server in `mcp/`.

```
 iPaaS / apps ──REST + OAuth2 JWT──┐                 Claude Code / Desktop
                                   ▼                         │ stdio
                     ┌──── Platform API :8080 ────┐◄── mcp/support_copilot_server.py
                     │ auth · scopes · rate limit │    (user's delegated token, 2-phase
                     │ problem+json · correlation │     writes, redaction, audit)
                     │ resilient adapters (retry, │
                     │ timeout, circuit breaker)  │──► outbox ──► signed webhook ──► receiver :9100
                     │ SQLite: idempotency, audit,│
                     │ webhooks, outbox           │
                     └───┬──────────┬─────────┬───┘
                Case API (JSON)  Entitlements    Usage warehouse     (mocks :9000, fault injection)
                                 (CSV + XML)     (SQL statements API)
```

## Run it (under 5 minutes)

Prerequisites: Docker (signed in, if your organisation enforces it), `make`, and `python3` (any version) to mint dev tokens.

```bash
make run                                   # = docker compose up --build -d --wait mocks receiver api
TOKEN=$(make -s token)                     # support_agent; also: PERSONA=finance_analyst | cs_readonly | mulesoft
curl -s -H "Authorization: Bearer $TOKEN" localhost:8080/v1/customers/ACC-007 | jq
```

- API docs: http://localhost:8080/docs
- Contract of record: [`openapi.yaml`](openapi.yaml), also served at `/openapi.yaml`

### The Support Copilot question over REST
"Which Platinum customers have P1 cases open for more than 48 hours and a renewal in the next 90 days?"
```bash
CUT=$(python3 -c "import datetime as d;print((d.datetime.now(d.timezone.utc)-d.timedelta(hours=48)).strftime('%Y-%m-%dT%H:%M:%SZ'))")
curl -s -H "Authorization: Bearer $TOKEN" \
 "localhost:8080/v1/cases?priority=P1&status=open,in_progress,pending_customer&customerTier=Platinum&renewalWithinDays=90&openedBefore=$CUT" | jq '.data[] | {id, customer: .customer.name, ageHours}'
```
Expected answer: **Globex Industries (CS-10231)** and **Tyrell Robotics (CS-10240)**. The seed data is shifted relative to "now" at startup, so this answer stays stable. The data also contains deliberate distractors; see [TESTEVALS.md](TESTEVALS.md).

### Resilience drill
```bash
curl -XPOST localhost:9000/admin/faults -d '{"usage":"down"}'      # down | slow | flaky | ok, per system
curl -s -H "Authorization: Bearer $TOKEN" localhost:8080/v1/customers/ACC-007 | jq '{degraded, degradedSources, usage}'
curl -XPOST localhost:9000/admin/faults -d '{"cases":"down"}'      # call /v1/cases 5x -> circuit opens -> fast 503
curl -s localhost:8080/health/ready                                 # breaker state per upstream
make reset                                                          # reset mock data + faults
```

### Escalation, then a signed webhook
```bash
ETAG=$(curl -si -H "Authorization: Bearer $TOKEN" localhost:8080/v1/cases/CS-10231 | awk -F': ' 'tolower($1)=="etag"{print $2}' | tr -d '\r')
curl -s -XPOST -H "Authorization: Bearer $TOKEN" -H "If-Match: $ETAG" -H 'Content-Type: application/json' \
  localhost:8080/v1/cases/CS-10231/escalate -d '{"reason":"renewal_risk"}' | jq '{escalated, etag}'
curl -s localhost:9100/received | jq      # receiver verified the HMAC signature + timestamp
```

## Test

| Command | What it runs |
|---|---|
| `make test` | Unit, integration, **contract** and MCP eval suites, all in-process (no running stack needed). |
| `make contract` | Contract tests only. Every integration-test response is also validated against `openapi.yaml`. |
| `make fuzz` | Schemathesis property-based fuzzing against the running API. |
| `make postman` | [Postman collection](postman/) run headless with newman: 18 functional + 15 regression checks. |
| `make evals` | MCP tool-level evals (see [TESTEVALS.md](TESTEVALS.md)). |
| `make mcp-smoke` | Runs the MCP server over the **real stdio transport** with no LLM (needs `make run`): handshake, tool list, golden question, write-preview gate. |

Postman: import `postman/collection.json` and `postman/environment.json`. Tokens are minted in the collection pre-request script, and the run starts by resetting the mocks, so it can be repeated. To regenerate it, run `python3 scripts/build_postman.py`.

## MCP demo (Claude Code)
`.mcp.json` registers the server. Start the stack (`make run`) and build the MCP image once (`docker compose --profile tools build mcp`). Then open Claude Code in this folder and approve the `support-copilot` server. If it shows `EACCES`, run `chmod +x mcp/run_mcp.sh`, because some copy and zip tools drop the execute bit. Ask:
> Which Platinum customers have P1 cases open for more than 48 hours and a renewal in the next 90 days?

`mcp/run_mcp.sh` mints the **signed-in user's delegated token** (`sub=jdoe`, `act=support-copilot`) and starts the server over stdio in Docker. Use `PERSONA=finance_analyst` or `PERSONA=cs_readonly` to see authorization differ. The tool-call audit trail is written to `logs/mcp-audit.jsonl`. The demo transcript and failure case are in [mcp/demo/transcript.md](mcp/demo/transcript.md).

## Repository map
| Path | Contents |
|---|---|
| `openapi.yaml` | Part A contract: design notes, REST vs GraphQL/gRPC. |
| `src/app/` | Platform API: `routers/`, `services/` (aggregation, idempotency, escalation rules, webhooks/outbox), `adapters/` (anti-corruption layer per upstream), `resilience.py`, `auth.py`, `store/schema.sql`. |
| `src/mocks/` | Mock upstreams, with fixtures in JSON, CSV, XML and SQL. |
| `src/receiver/` | Reference webhook receiver (signature verification). |
| `tests/` | `unit/`, `integration/`, `contract/`. |
| `mcp/` | MCP server, guardrails, evals and demo. |
| `postman/` | Collection and environment. |
| [DECISIONS.md](DECISIONS.md) | Decisions, trade-offs and what was skipped. |
| [SECURITY.md](SECURITY.md) | Security and governance. |
| [TESTEVALS.md](TESTEVALS.md) | Eval scenarios. |
| [AI_USAGE.md](AI_USAGE.md) | How AI tools were used. |
