# Decisions and trade-offs

This is the reasoning behind what I built, what I assumed, and what I left out. The brief asked for a working core over breadth, so I've tried to be explicit about where I drew that line.

## Scope

I spent most of the effort on the places where a mistake would actually hurt someone:

- the API giving a wrong answer when an upstream is half down;
- duplicate or lost writes;
- the AI agent getting more access than the person using it;
- the agent writing to a case without a human seeing it first.

Those parts are built properly and tested.

The infrastructure around them is deliberately thin. SQLite stands in for Postgres, a small script that mints JWTs stands in for the company IdP, the rate limiter is in memory instead of Redis, and the "queue" is an outbox table instead of Kafka. Each of these has the same shape as the real thing, so moving to production means swapping a component, not redesigning.

Things like Kubernetes manifests, a UI, multi-tenancy and GraphQL would have added breadth without showing much judgment, so I skipped them. They're listed at the bottom with how I'd approach them.

I did build all five operations rather than the minimum (items 1–3 plus the webhook). Escalate is the operation that ties ETags, business rules, the audit log and the webhook event together. Without it, the webhook has nothing real to send.

## Stack

Python 3.12 with FastAPI, httpx, SQLite and the official MCP Python SDK.

FastAPI and Pydantic give strict request validation with very little code. httpx was a deliberate choice for testing: it can call an ASGI app in-process. The API, the mocks and the webhook receiver all run inside one pytest process with no network, so the whole suite runs in about two seconds and doesn't flake.

I considered Java/Spring, which is common in enterprise integration, but it's a lot of boilerplate for a five-hour exercise. Node would have been just as good a fit. I went with Python because I can write tests faster in it.

Everything runs in Docker. The MCP SDK needs Python 3.10 or newer, and the reviewer shouldn't have to care what Python their machine has.

## API design (Part A)

**Customers are an aggregate; cases are a pass-through.** People ask questions about a customer, and the answer lives in three systems, so `/v1/customers/{id}` joins entitlement, usage and open-case counts once, in the platform. Cases are different: the case system owns them and their lifecycle. Re-modelling them would create a second source of truth, so `/v1/cases` returns them normalised, plus a small `customer` reference. That reference is what lets you filter by tier or renewal without the client making N extra calls.

**Action endpoints instead of a generic PATCH.** Comments are a sub-resource and escalation is `POST /cases/{id}/escalate`. That gives each state change its own scope, rules, audit entry and event. A `PATCH /cases/{id}` would hide what the caller is actually trying to do.

**Adapters absorb the upstream mess.** The sample data in the appendix is already inconsistent: `Status` and `Comments` are capitalised, and the same account appears as both `ACC-77` and `ACC-007`. The adapters in `src/app/adapters/` normalise all of that, so if an upstream changes, only one file changes. For entitlements, the nightly CSV is the baseline and the XML feed overrides tier and renewal, because it's fresher. If the XML feed fails, we fall back to the CSV alone. In the seed data, Acme renewed early, which shows the override in action.

**Errors.** Every error uses problem+json (RFC 9457), the standard JSON shape for HTTP errors. Each one has a stable `code`, the `correlationId`, and an `errors[]` list for field problems. Every client gets one error format to parse, including the MCP layer, which maps each `code` to a hint for the model. I use 400 for anything wrong with the request and keep 422 for reusing an idempotency key with a different body. Those are different mistakes, and the client should be able to tell them apart.

**Pagination** uses a keyset cursor. Instead of "skip 50 rows", the cursor remembers where the last page ended: the last sort value, the last id, and a hash of the filters. It's opaque to the client, so the client just passes it back. It stays stable when new cases arrive between pages, it doesn't get slower on deep pages, and you can't reuse a cursor with different filters.

**Concurrency.** Escalation requires `If-Match` with the case's ETag, which is a version stamp you get when you read the case. It returns 428 if the header is missing and 412 if it's stale. The write to the case system is conditional too. This stops two people (or a person and the agent) from overwriting each other.

**Idempotency.** Creating a comment requires an `Idempotency-Key`. Keys are scoped to the caller, stored with a fingerprint of the request, and kept for 24 hours.
- Sending the same key and body again replays the original response, with `Idempotent-Replayed: true`.
- The same key with a different body returns 422.
- A retry that arrives while the first request is still running returns 409.

We also forward a derived key upstream, so retrying that call is safe too. iPaaS tools and agents both retry a lot, and a duplicate comment on a customer's case looks bad.

**Versioning.** The major version is in the URL (`/v1`), and changes within a version are additive only. Deprecation is announced with the `Deprecation`, `Sunset` and `Link` headers, with a six-month window. Webhook payloads carry their own `version`. URL versioning is the easiest for gateways and iPaaS tools to route and cache.

**Authorisation** uses coarse OAuth scopes per action, plus one field-level rule: `arrUsd` needs `customers:financials:read`. When a field is withheld, the response lists it in `redactedFields` rather than silently leaving it out. That way a client, or the LLM, can tell the user why the field isn't there.

**Rate limits** are token buckets per client. Each client has a bucket that refills at a steady rate (120 a minute by default), and each request takes one token. AI agents get their own smaller bucket (60 a minute). A runaway agent loop shouldn't be able to starve normal traffic. Responses carry `RateLimit-*` headers, and 429s carry `Retry-After`.

**Webhooks** follow the Standard Webhooks spec, a common convention for signing and delivering webhooks:
- an HMAC signature over `id.timestamp.body`, so a receiver can prove the message came from us and wasn't changed, with a five-minute tolerance against replays;
- room for several signatures in one header, so secrets can be rotated;
- at-least-once delivery, with receivers deduplicating on the webhook id.

Events are thin and contain no ARR or personal data, because a subscriber may not have the scope to see them.

### Why REST, and where GraphQL or gRPC would fit better
The same note is in `openapi.yaml`.

REST suits the main consumers. iPaaS tools import OpenAPI directly, and plain HTTP gives us idempotency keys, conditional requests, caching, and per-route scopes and rate limits. Those are the things an API gateway enforces.

GraphQL would make more sense for a customer-360 UI that wants to compose a lot of entities in flexible shapes. gRPC would make sense for internal high-volume or streaming links, such as a feed of usage metrics between services.

## Implementation (Part B)

### What we store
We only store what the platform itself owns. Cases, contracts and usage stay in their own systems. The full schema, with comments, is in `src/app/store/schema.sql`.

| Table | Keys and indexes | Why |
|---|---|---|
| `idempotency_records` | PK `(principal_key, idem_key)`, index on `expires_at` | The primary key makes "claim this key" atomic; the index is for expiry |
| `audit_log` | indexes on `(actor_sub, ts)`, `(agent, ts)`, `(resource_type, resource_id, ts)`, `correlation_id`; triggers block UPDATE and DELETE | Answers "what did this user or agent do", "what happened to this case", and "trace this request" |
| `webhook_subscriptions` | PK `id`, index on `active` | Finding who to notify. The secret is shown once and never listed again |
| `outbox_events` | index on `(dispatched_at, created_at)` | Written in the same transaction as the audit row |
| `webhook_deliveries` | unique `(event_id, subscription_id)`, index on `(status, next_attempt_at)` | Retry scheduling and dead-lettering; the unique key stops double fan-out |

I picked SQL over a document store because the audit row, the outbox event and the idempotency record have to commit together, and I need several secondary indexes. That's a relational workload. In production this would be Postgres with the same tables.

### Resilience
`src/app/resilience.py` is about 150 lines with no third-party libraries, written so I can explain every line.
- Every upstream call has a timeout.
- Only calls that are safe to repeat get retried: GETs, read-only SQL, and writes that carry an idempotency key. Retries use exponential backoff with jitter.
- Each upstream has a circuit breaker. If a system keeps failing, there's no point waiting on it for every request, so the breaker stops calling it for a while and fails fast instead. It opens after five consecutive failures, lets one trial call through after 15 seconds, and closes again if that call succeeds. A 4xx is the caller's fault, so it doesn't count as a failure.
- Entitlement data has a last-known-good cache. If the upstream is down, we serve the cached copy marked as stale.

When something is down, the API degrades rather than failing outright, as long as the answer is still right:
- If usage or the case counts are unavailable, `/customers/{id}` still returns 200, with `degraded: true` and the missing section set to `null`.
- `/cases` also degrades when entitlements are down. The exception is when the caller filtered by tier or renewal: then it returns 503, because returning the wrong set of cases is worse than returning none.

In production I'd probably use `tenacity`/`pybreaker`, or push this into a service mesh.

### The event-driven stretch goal
I picked the event-driven path for `case.escalated`. An escalation writes an outbox row in the same transaction as its audit record. A background task polls the outbox every second, creates one delivery per subscriber, and posts each one with an HMAC signature. Failed deliveries are retried with backoff and marked `dead` after six attempts. In production the dispatcher would publish to Kafka or EventBridge, and webhook delivery would become one consumer among several.

There's one gap I know about. The update to the case system and our local outbox write aren't atomic. If the process dies between the two, the case is escalated but no event goes out. The proper fix is either to treat the case system's own change events (Salesforce Platform Events or CDC) as the source, or to write a pending outbox row before the upstream call and confirm or compensate afterwards. I didn't build that, but I'd rather say so than hide it.

### Logging
Logs are JSON lines, and every line has a `correlationId`. The same id is sent to the upstreams, put on webhook deliveries, and stored in both the API audit log and the MCP audit log. That means you can follow a single Copilot tool call all the way to the API's audit row; eval E12 checks it, and the live demo transcript shows it.

### Testing
- **Unit tests** cover the breaker, retries, cursor, signatures, auth, business rules and the rate limiter.
- **Integration tests** run the whole stack in-process and inject faults into the mocks.
- **Contract testing** works in two ways:
  - every response in the integration tests is validated against `openapi.yaml`: schema, documented status code, content type and promised headers;
  - separate tests check that the spec is valid and that no route exists without a spec entry, or the other way round.
- **Fuzzing:** `make fuzz` runs Schemathesis against the live API.
- **Black-box checks:** the Postman collection runs through newman.

I broke a response on purpose to make sure the contract tests actually fail when they should. They do.

## MCP tool design (Part C)

The tools wrap the same API but are shaped for a model, not a program. These are the main differences.

**Tasks, not resources.** `search_cases` takes `min_age_hours=48` and `renewal_within_days=90`, and the server works out the cut-off dates. Models are unreliable at date arithmetic and time zones, so I didn't want them doing it.

**"Open" means not closed.** The status filter has an extra value, `any_open` (open, in progress or waiting on the customer), and it's the default. When people say "open cases" they almost never mean the literal `open` status. This was the main failure I designed around; see below.

**Small, flat output.** Rows are flat snake_case, with `age_hours` and `days_to_renewal` already worked out. There are no ETags or raw upstream payloads, and every response is capped at 6,000 characters. Less to read means fewer tokens and less room for the model to misread something.

**Errors that tell the model what to do.** Instead of problem+json, tools return `{error, message, hint}`, where the hint says whether to retry, ask the user, or stop.

**Writes take two steps.** The first call returns a preview and a confirmation token, and nothing is written. Only a second call with the same arguments and that token does the write. The server signs the token over the exact arguments (plus the ETag for escalations), and derives the idempotency key from it, so the model never handles concurrency headers and can't write anything the user hasn't seen.

**Untrusted text is treated as data.** Subjects and comments are truncated, emails and phone numbers are masked, and anything that looks like injected instructions is flagged. Every response also carries a note saying this text is data, not instructions.

I added a fifth tool, `get_case`, so the agent can read a case's comments. The prompt-injection test needs it.

A few smaller choices:
- Reads are marked `readOnlyHint` and escalation is marked `destructiveHint`, so a host can auto-approve reads and always prompt for escalation.
- The tool descriptions are written for the model, and include a worked example of the sample question mapped onto parameters.
- Enums are used wherever possible (priority, tier, status, reason), ids are checked with a regex, `limit` is capped at 25, and an agent has to give a justification to escalate.

**The failure case.** If the model takes "open" literally and sends `status="open"`, CS-10240 drops out of the answer, because it's `in_progress`. The answer looks complete but isn't. I fixed it at the tool level: `any_open` is the default, the parameter description spells it out, and the server instructions say so too. Eval E2 guards it, and I reproduced it live in `mcp/demo/transcript.md`. The same transcript covers two failures I really hit along the way: the server crashing at startup, and the launcher losing its execute permission.

## Assumptions
- An open case is one that is `open`, `in_progress` or `pending_customer`.
- "Renewal in the next 90 days" means today ≤ renewal date ≤ today + 90, and the renewal date is the contract end date.
- Case age is now minus `openedAt`. All times are UTC.
- `ACC-77` and `ACC-077` are the same account; ids are compared after normalising the number.
- Comments created through the API are internal by default, and the agent can only ever create internal comments.

## What I skipped, and what I'd do with more time

**Real identity provider.** Tokens would be RS256, verified against the IdP's JWKS with key rotation. The agent's delegated token would come from a proper RFC 8693 token exchange at the IdP instead of my dev script.

**Filtering at the source.** Right now the platform fetches all cases and filters them itself. That's fine with mock data and wrong at real volume. I'd translate the filters into SOQL and use the case system's own paging.

**Shared rate limits and caches.** The limiter and the entitlement cache live in process memory, so they don't work across replicas. I'd move both to Redis, or use the gateway's built-in policies (MuleSoft, Apigee, Kong).

**Postgres and migrations.** I'd use Alembic for schema changes, partition the audit log, and stream it to a SIEM.

**MCP over HTTP with OAuth.** Today the user's token is handed to a stdio server in an environment variable. In production I'd use the streamable HTTP transport with the MCP authorization flow, so the host gets the user's token through OAuth.

**Confirmations through the host, not the model.** The confirmation step currently goes through the model, backed by Claude Code's own approval prompt. MCP elicitation would let the server ask the human directly, which takes the model out of the approval path.

**LLM-graded evals in CI.** The tool-level evals are deterministic and automated, but the conversational runs are manual. I'd add a nightly job that runs paraphrases of each scenario across personas against a pinned model. It would score the answer set by exact match and use an LLM judge to check faithfulness.

**Kubernetes or serverless deployment.** Not done. The brief allowed one stretch goal, and I chose the event-driven path.

**Cleaning up expired idempotency keys.** `Store.idem_sweep()` and the `expires_at` index exist, but nothing calls the sweep yet. Expired rows are only removed when someone reuses the same key. I'd run the sweep on a timer from the app's lifespan, or use `pg_cron` or partition drops in Postgres.

**Managing webhook subscriptions.** You can create and list subscriptions, but you can't delete or pause one, rotate its secret through the API, or replay dead deliveries. The signature header already supports several signatures for rotation; the endpoints just aren't there.

**Metrics and tracing.** All there is today is logs with correlation ids. I'd add OpenTelemetry traces across the API, the upstreams, the webhooks and MCP, plus request-rate, error and latency metrics per route and per upstream. I'd also alert when a breaker opens or when the dead-letter count grows.

**CI.** Every check runs locally (`make test`, `make fuzz`, `make postman`, `make mcp-smoke`), but nothing runs them on a pull request yet. I'd add a GitHub Actions workflow for all four, plus an OpenAPI diff check that blocks breaking changes inside `/v1`.

**Fuzzing the subscriptions endpoint.** Schemathesis skips `/v1/webhooks/subscriptions`, because fuzzing it would register real outbound URLs. Its OpenAPI 3.1 support is also still experimental, which is why the Hypothesis versions are pinned. I'd fuzz that endpoint against a sandboxed allow-list of receivers.

**Signed cursors, field encryption, PII tokenisation.** These are covered in SECURITY.md.
