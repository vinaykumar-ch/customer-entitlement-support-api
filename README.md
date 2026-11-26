# Customer Entitlement & Support Case API

## What this is

A support team needs answers that are spread across three systems:

- **Case system** (like Salesforce): support cases and their comments. It speaks JSON over REST.
- **Entitlement system** (like NetSuite): which tier each customer is on and when their contract renews. It gives us a nightly CSV file plus an XML feed of recent changes.
- **Usage warehouse** (like Snowflake): how much data each customer protects. You query it with SQL.

This project is one API that sits in front of all three, so nobody has to call them one by one. It has two kinds of user:

1. **Integration tools and apps** (iPaaS tools such as MuleSoft, and internal apps) call it over normal REST. The contract is [`openapi.yaml`](openapi.yaml).
2. **An AI Support Copilot** (Claude) calls it through an MCP server in [`mcp/`](mcp/). MCP is the standard way to give an AI model a set of tools it can call. The Copilot can only do what the signed-in support person is allowed to do.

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

Here is what happens on a request, from left to right in the diagram:

1. The caller sends a token (a JWT).
2. The API checks who the caller is and what they're allowed to do, and applies a rate limit.
3. The API calls the upstream systems through small "adapter" classes. Each adapter cleans up one system's messy data format, and puts a timeout, retries and a circuit breaker around the call.
4. The API returns one clean answer, and says so honestly if part of the data was missing.

The real upstream systems are replaced by mocks running on port 9000. You can tell the mocks to go down or slow down, to show what happens when they fail.

When a case is escalated, the API sends a signed webhook (an HTTP POST to a URL that a subscriber registered). A small receiver on port 9100 checks the signature, to show how a subscriber would verify it.

## Run it (under 5 minutes)

You need Docker (signed in, if your organisation requires it), `make`, and `python3` (any version; it's only used to create dev tokens).

```bash
make run                                   # = docker compose up --build -d --wait mocks receiver api
TOKEN=$(make -s token)                     # support_agent; also: PERSONA=finance_analyst | cs_readonly | mulesoft
curl -s -H "Authorization: Bearer $TOKEN" localhost:8080/v1/customers/ACC-007 | jq
```

- Interactive API docs: http://localhost:8080/docs
- The contract itself: [`openapi.yaml`](openapi.yaml), also served at `/openapi.yaml`

Each persona gets a different token with different permissions. For example, `finance_analyst` can see ARR (annual recurring revenue) and `support_agent` can't.

### The Support Copilot question, asked over plain REST
The sample question is: "Which Platinum customers have P1 cases open for more than 48 hours and a renewal in the next 90 days?"

```bash
CUT=$(python3 -c "import datetime as d;print((d.datetime.now(d.timezone.utc)-d.timedelta(hours=48)).strftime('%Y-%m-%dT%H:%M:%SZ'))")
curl -s -H "Authorization: Bearer $TOKEN" \
 "localhost:8080/v1/cases?priority=P1&status=open,in_progress,pending_customer&customerTier=Platinum&renewalWithinDays=90&openedBefore=$CUT" | jq '.data[] | {id, customer: .customer.name, ageHours}'
```

The right answer is **Globex Industries (CS-10231)** and **Tyrell Robotics (CS-10240)**. When the mocks start, they shift all the seed dates relative to "now", so you get the same answer whenever you run it. The data also includes near-misses on purpose (wrong tier, too new, already resolved, and so on). [TESTEVALS.md](TESTEVALS.md) explains each one.

### See what happens when an upstream fails
```bash
curl -XPOST localhost:9000/admin/faults -d '{"usage":"down"}'      # down | slow | flaky | ok, per system
curl -s -H "Authorization: Bearer $TOKEN" localhost:8080/v1/customers/ACC-007 | jq '{degraded, degradedSources, usage}'
curl -XPOST localhost:9000/admin/faults -d '{"cases":"down"}'      # call /v1/cases 5x -> circuit opens -> fast 503
curl -s localhost:8080/health/ready                                 # breaker state per upstream
make reset                                                          # reset mock data + faults
```

With usage down, the customer call still works. It returns `degraded: true` and `usage: null` instead of failing.

With cases down, the calls start failing. After five failures in a row, the circuit breaker "opens": the API stops calling the case system for 15 seconds and returns 503 straight away, instead of waiting on a system it already knows is down.

### Escalate a case and watch the signed webhook arrive
```bash
ETAG=$(curl -si -H "Authorization: Bearer $TOKEN" localhost:8080/v1/cases/CS-10231 | awk -F': ' 'tolower($1)=="etag"{print $2}' | tr -d '\r')
curl -s -XPOST -H "Authorization: Bearer $TOKEN" -H "If-Match: $ETAG" -H 'Content-Type: application/json' \
  localhost:8080/v1/cases/CS-10231/escalate -d '{"reason":"renewal_risk"}' | jq '{escalated, etag}'
curl -s localhost:9100/received | jq      # receiver verified the HMAC signature + timestamp
```

The ETag works like a version stamp for the case. You read it first and send it back in `If-Match`. If someone else changed the case in between, the escalation is refused (412) instead of overwriting their change.

## Tests

| Command | What it does |
|---|---|
| `make test` | Unit, integration, contract and MCP eval tests. They all run in one process, so the stack doesn't need to be running. 80 tests. |
| `make contract` | Only the contract tests. These check that every response the API sends matches `openapi.yaml`. |
| `make fuzz` | Schemathesis generates lots of random and edge-case requests from the spec and fires them at the running API. |
| `make postman` | Runs the [Postman collection](postman/) from the command line with newman: 18 functional and 15 regression requests. |
| `make evals` | Only the MCP tool evals (see [TESTEVALS.md](TESTEVALS.md)). |
| `make mcp-smoke` | Starts the real MCP server over stdio with no AI involved, lists its tools, asks the sample question and checks that a write only returns a preview. Needs `make run` first. |

To use Postman directly, import `postman/collection.json` and `postman/environment.json`. The collection creates its own tokens and resets the mocks at the start, so you can run it again and again. `python3 scripts/build_postman.py` regenerates it.

## MCP demo with Claude Code

`.mcp.json` tells Claude Code how to start the server. To set it up:

1. Start the stack with `make run`.
2. Build the MCP image once: `docker compose --profile tools build mcp`.
3. Open Claude Code in this folder and approve the `support-copilot` server.
4. If it reports `EACCES`, run `chmod +x mcp/run_mcp.sh`. Some copy and zip tools drop the execute permission.

Then ask:
> Which Platinum customers have P1 cases open for more than 48 hours and a renewal in the next 90 days?

When Claude Code starts the server, `mcp/run_mcp.sh` creates a **delegated token**. It says "this is jdoe, acting through the support-copilot agent". The Copilot gets only the permissions that jdoe has *and* the agent is allowed. The server itself holds no credentials of its own.

To see the permissions change, start it as a different person with `PERSONA=finance_analyst` or `PERSONA=cs_readonly`. Every tool call is logged to `logs/mcp-audit.jsonl`. A recorded run, including a failure and its fix, is in [mcp/demo/transcript.md](mcp/demo/transcript.md).

## Where things are

| Path | What's in it |
|---|---|
| `openapi.yaml` | The Part A contract, plus design notes and why I chose REST over GraphQL or gRPC. |
| `src/app/` | The platform API:<br>• `routers/`: the HTTP endpoints;<br>• `services/`: the logic (joining the three systems, idempotency, escalation rules, webhooks and the outbox);<br>• `adapters/`: one per upstream system, each turning that system's format into ours;<br>• `resilience.py`: timeouts, retries and circuit breakers;<br>• `auth.py`: tokens, scopes and rate limits;<br>• `store/schema.sql`: the local database tables. |
| `src/mocks/` | Fake upstream systems, with seed data in JSON, CSV, XML and SQL. |
| `src/receiver/` | A sample webhook receiver that checks signatures. |
| `tests/` | `unit/`, `integration/` and `contract/` tests. |
| `mcp/` | The MCP server, its safety checks, its evals and the demo. |
| `postman/` | The Postman collection and environment. |
| [DECISIONS.md](DECISIONS.md) | Why I built it this way, what I assumed, and what I skipped. |
| [SECURITY.md](SECURITY.md) | How access, data and the AI agent are kept safe. |
| [TESTEVALS.md](TESTEVALS.md) | The test data and the AI eval scenarios. |
| [AI_USAGE.md](AI_USAGE.md) | How I used AI tools, and what they got wrong. |
