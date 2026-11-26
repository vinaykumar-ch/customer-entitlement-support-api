# Decisions, trade-offs and assumptions

## 0. Scope: what I prioritised and what I left out
The brief says to favour a working core over breadth. This is how I drew the line:

- **Built deeply:** the parts where getting it wrong causes real damage.
  - Correct answers under partial failure (degraded flags; fail closed on tier/renewal filters).
  - No duplicate or lost writes (idempotency, ETags, transactional outbox).
  - Identity and scopes that the AI agent cannot escape.
  - Writes that need a human-visible confirmation.
  - Tests that hold the code to the contract.
- **Built thinly on purpose:**
  - Every "production" component is a local stand-in with the same shape as the real thing: SQLite instead of Postgres, a dev token minter instead of an IdP, an in-memory rate limiter instead of Redis, an outbox table instead of Kafka.
  - Each one is a swap, not a redesign. Section 6 lists them.
- **Not built:** anything that adds breadth without proving judgment, such as Kubernetes manifests, a UI, multi-tenancy or GraphQL. These are listed in section 6 with how I would do them.
- **Why all five operations and not the minimum (items 1–3 + webhook):** escalate is the operation that exercises ETags, business rules, audit and the outbox event. Without it the webhook would have nothing real to announce.

## 1. Stack
**Python 3.12, FastAPI, httpx, SQLite, and the official MCP Python SDK.**
- FastAPI and Pydantic give strict request validation with very little code.
- `httpx` supports in-process ASGI transports. The whole system (API, mocks, webhook receiver) therefore runs inside one pytest process with no sockets, which makes the tests deterministic and fast (about 2 seconds).
- The MCP SDK is the reference implementation of the protocol.

**Rejected alternatives**
- **Java/Spring:** familiar to enterprises, but too much boilerplate for a 5-hour time box.
- **Node:** an equally good fit. Python won only on how fast tests can be written.

## 2. API design (Part A)

| Decision | Choice | Why |
|---|---|---|
| Aggregate vs expose | `customers` = **aggregate** of entitlement + usage + case counts. `cases` = **normalized pass-through** of the system of record, enriched with a small `customer` ref. | Consumers think in "customer", not "NetSuite row". The case system owns the case lifecycle, so we don't re-model it; enrichment avoids N+1 calls for tier/renewal filters. |
| Writes | Sub-resource (`/comments`) and **action endpoints** (`/escalate`) rather than generic `PATCH /cases/{id}`. | Each state transition gets its own scope, business rules, audit action and event. A generic PATCH would hide the intent. |
| Anti-corruption layer | `src/app/adapters/*` normalize upstream quirks: `Status`/`Comments` capitalisation, `ACC-77` vs `ACC-077`, CSV + XML precedence. | Upstream changes stay contained in one file. The appendix's own inconsistent shapes motivated this. |
| CSV vs XML entitlements | CSV export = baseline; the XML change feed **overrides** tier/renewal. If XML fails, CSV alone is used. | The feed is fresher (Acme renewed early in the seed data, which shows the override). |
| Error model | RFC 9457 problem+json everywhere, with a stable `code` enum, `correlationId`, and `errors[]` holding `location` + `message`. | One parser for every consumer, including the LLM: the MCP layer maps `code` to a hint. |
| Validation status | 400 for syntactic and semantic validation; 422 reserved for idempotency-key reuse. | Distinguishes "fix your request" from "you reused a key". |
| Pagination | Opaque keyset cursor (`sortKey`, `id`, filter hash). | Stable under inserts, no deep-offset cost, and it can't be replayed with different filters. |
| Concurrency | `ETag` + mandatory `If-Match` on escalate: 428 if missing, 412 if stale. The upstream write is also conditional (`If-Version`). | Prevents lost updates when two humans, or a human and an agent, act on the same case. |
| Idempotency | `Idempotency-Key` required on comment creation. Scoped to `(client_id, sub)`, fingerprinted, 24h TTL. Replay returns `Idempotent-Replayed: true`; reuse with a different body → 422; still in flight → 409. A derived key is forwarded upstream, so the upstream call can also be retried safely. | iPaaS and agents retry; duplicates in a customer case are visible and embarrassing. |
| Versioning | URI major (`/v1`), additive-only within a major, `Deprecation`/`Sunset`/`Link` headers, 6-month window. Webhook payloads carry `version`. | URI versioning is the most gateway- and iPaaS-friendly choice. Header versioning is harder to route and cache. |
| AuthZ | Coarse OAuth scopes per action, plus **field-level** authz (`arrUsd` needs `customers:financials:read`) with `redactedFields` telling the caller what was withheld. | Explicit is better than silently missing data: clients and LLMs can tell the user *why*. |
| Rate limits | Token bucket per `(client, agent)`, with `RateLimit-*` headers and `Retry-After`. Agents get a separate, lower bucket. | A runaway agent loop can't starve human or iPaaS traffic. |
| Webhook | Standard-Webhooks-style HMAC (`id.timestamp.body`), 5-minute tolerance, multiple signatures during rotation, **thin events** (no ARR/PII), at-least-once delivery with consumer dedupe. | Industry convention; thin events avoid leaking data to subscribers who lack the scope. |

### Why REST, and where GraphQL or gRPC would be better
This note also appears in `openapi.yaml` `info.description`.
- **REST** fits the main consumers: iPaaS tools import OpenAPI directly, and HTTP gives us idempotency keys, conditional requests, caching, and per-route scopes and rate limits. Those are exactly the governance hooks an API gateway enforces.
- **GraphQL** would be better for a customer-360 UI that composes many entities with flexible shapes.
- **gRPC** would be better for internal, high-throughput, streaming service-to-service paths, such as a usage-metrics feed.

## 3. Implementation (Part B)

**Data model (SQLite → Postgres in production).** We persist only what the platform owns. Full DDL with comments: [`src/app/store/schema.sql`](src/app/store/schema.sql).

| Table | Key / indexes | Rationale |
|---|---|---|
| `idempotency_records` | PK `(principal_key, idem_key)`; `ix(expires_at)` | Atomic claim via the PK; replay; TTL sweep. |
| `audit_log` | `ix(actor_sub, ts)`, `ix(agent, ts)`, `ix(resource_type, resource_id, ts)`, `ix(correlation_id)`; **append-only triggers** | Answers "what did user X / agent Y do", "what happened to case Z", and "trace this request". |
| `webhook_subscriptions` | PK `id`; `ix(active)` | Fan-out lookup. The secret is shown once and never listed. |
| `outbox_events` | `ix(dispatched_at, created_at)` | Transactional outbox: written in the **same transaction** as the audit record. |
| `webhook_deliveries` | `UNIQUE(event_id, subscription_id)`; `ix(status, next_attempt_at)` | Retries with exponential backoff, then a `dead` dead-letter status. The unique constraint makes fan-out idempotent. |

**Why SQL over NoSQL.** We need multi-row atomicity across idempotency, audit and outbox, plus several secondary indexes. That is a relational workload.

**Resilience** (`src/app/resilience.py`, about 150 lines and dependency-free on purpose, so it is explainable):
- Per-upstream timeout.
- Retries only for idempotent calls (GETs, read-only SQL, or writes carrying a forwarded idempotency key), with exponential backoff and full jitter.
- Circuit breaker: closed → open → half-open with a single probe. 4xx responses are **not** breaker failures.
- Last-known-good entitlement cache, flagged `stale`.
- Partial failure:
  - `/customers` with usage or cases down → 200, `degraded: true`, the failed section set to `null`.
  - `/cases` with entitlement down → 200 + `meta.degraded` *unless* a customer filter was requested. In that case it returns 503, because we refuse to return a wrong answer.
- Production alternative: `tenacity` / `pybreaker`, or a service mesh such as Envoy outlier detection.

**Event-driven stretch** (the one stretch goal chosen): escalate → outbox row (same transaction as audit) → dispatcher task → signed delivery. The "queue" is the outbox table polled every second. In production the dispatcher would publish to Kafka or EventBridge, and webhook delivery would become one consumer among many.

**Known gap (dual write).** The upstream case update and our local outbox write are not atomic. If the process dies between them, the escalation exists but no event is sent. The production fix is either:
- consume the case system's own change events (Salesforce Platform Events / CDC) as the source of truth; or
- write a `pending` outbox row *before* the upstream call and confirm or compensate after it.

The gap is documented rather than hidden.

**Logging.** JSON lines with `correlationId` on every log line. The ID is propagated to upstream calls, webhook deliveries, the audit log and MCP audit records. One ID lets you follow a Copilot tool call through to the API audit row; eval E12 asserts this.

**Testing pyramid.**
- **Unit:** breaker, retries, cursor, signatures, auth, rules, rate limiter.
- **Integration:** the full stack in-process with fault injection.
- **Contract:** two layers.
  - (a) *Every* integration-test response is validated against `openapi.yaml` (schema, documented status code, content type, promised headers).
  - (b) Explicit tests for spec validity, route ↔ contract drift in both directions, and the problem+json shape.
  - The contract check was mutation-tested: an injected wrong enum and an undocumented operation are both caught.
- **Schemathesis** (`make fuzz`) for property-based fuzzing of the running service.
- **Postman/newman** for black-box functional and regression checks.

## 4. MCP tool design (Part C) and how it differs from REST

| | REST | MCP tool | Why it differs |
|---|---|---|---|
| Shape | Resource-oriented (`GET /v1/cases?openedBefore=…`) | Task-oriented (`search_cases(min_age_hours=48, renewal_within_days=90)`) | LLMs are bad at date arithmetic and time zones; the server computes cut-offs. |
| Status | Exact enum | Adds `any_open` (the default) | In natural language "open" means "not resolved/closed". See the failure case below. |
| Output | Complete, camelCase, nested, with ETags and metadata | Flat snake_case rows with **pre-computed** `age_hours` and `days_to_renewal`; no ETags or raw payloads; capped at 6,000 characters | Token efficiency and less room for misreading. |
| Errors | problem+json | `{error, message, hint}`, where the hint tells the model what to do next (retry? ask the user? stop?) | Problem codes are for programs; hints steer the agent. |
| Writes | Idempotency-Key / If-Match supplied by the client | **Two-phase**: preview + `confirmation_token`, then execute. The server derives the Idempotency-Key from the token and binds the ETag inside it. | The model never handles concurrency tokens, and cannot write without a human-visible preview. |
| Untrusted text | Returned verbatim | Sanitized: PII masked, truncated, `injection_suspected` flags, plus a standing `notice` that the text is data | Prompt-injection defence in depth. |
| Extra tool | — | `get_case` (read), added so the agent can read comments; the injection demo needs it | — |

Other choices:
- **Annotations:** `readOnlyHint` / `destructiveHint` are set, so hosts can auto-approve reads and always prompt for `escalate_case`.
- **Descriptions:** written for an LLM, including a worked example mapping the golden question onto parameters.
- **Schemas:** enums instead of free text everywhere (priority, tier, status, reason). Regex-validated IDs. Bounded integers (`limit ≤ 25`). `justification` is required for escalations made by an agent.

**Demo failure case.** Reproduced by eval E2; the live LLM run is recorded in `mcp/demo/transcript.md`. A literal `status="open"` filter silently drops CS-10240, which is `in_progress`, and so returns an incomplete answer.
- **Fix:** an `any_open` default, an explicit description, and server instructions that say "open = any_open".

## 5. Assumptions
- "Open case" = `open`, `in_progress` or `pending_customer`.
- "Renewal in the next 90 days" = `today ≤ renewal_date ≤ today + 90`, where renewal = contract end.
- Case age = now − `openedAt`.
- Times are in UTC.
- Account IDs are equal after numeric normalization (`ACC-77` = `ACC-077`).
- Comments created through the API are `internal` by default. Agents can **only** create internal comments.

## 6. Skipped, and how I'd do it with more time

| Skipped | With more time |
|---|---|
| Real IdP / JWKS | RS256 tokens via OIDC discovery and JWKS with `kid` rotation. Token exchange (RFC 8693) at the IdP for agent delegation, instead of the dev minter. |
| Pushing filters down to the case system | Translate filters to SOQL and use upstream paging. Today we fetch all cases and filter in the platform, which is fine for mocks and wrong at scale. |
| Distributed rate limits and caches | Redis (GCRA) or gateway-native policies (MuleSoft/Apigee/Kong), and a Redis entitlement cache. |
| Postgres + migrations | Alembic migrations, and a partitioned `audit_log` streamed to a SIEM. |
| MCP over HTTP with OAuth | Streamable HTTP transport with the MCP authorization spec (the agent obtains a user token via OAuth), instead of a token passed through the environment. |
| MCP elicitation for confirmations | Route write confirmations to the human through the host UI, so the model is never in the approval path. Today the human gate is the host's tool-approval prompt plus our server-side token. |
| LLM-graded conversational evals in CI | A nightly harness running N paraphrases × personas against a pinned model, scored by exact-match on the answer set plus an LLM judge for faithfulness. |
| Kubernetes / serverless snippet | Not done; I chose the event-driven stretch instead. |
| Scheduled idempotency cleanup | `Store.idem_sweep()` and the `expires_at` index exist, but no job calls the sweep yet. Expired keys are removed lazily when the same key is reused, so the table only grows by unique keys. Fix: a periodic task in the app lifespan (or `pg_cron` / partition drops in Postgres). |
| Webhook subscription lifecycle | Only create and list exist. Missing: delete or deactivate, secret rotation via the API (the signature format already supports several signatures at once), and an endpoint to replay `dead` deliveries. |
| Observability beyond logs | Only JSON logs plus correlation IDs. Would add OpenTelemetry traces across API → upstreams → webhooks → MCP, RED metrics per route and per upstream, and alerts on breaker-open and on the dead-letter count. |
| CI pipeline | Every check runs locally (`make test`, `fuzz`, `postman`, `mcp-smoke`), but no pipeline runs them yet. Would add GitHub Actions running all four on each PR, plus `openapi` diff checks that block breaking changes inside `/v1`. |
| Fuzzing coverage | Schemathesis skips `/v1/webhooks/subscriptions`, which creates real outbound targets, and its OpenAPI 3.1 support is still experimental, hence the pinned Hypothesis versions. Would add a sandboxed receiver allow-list so that path can be fuzzed too. |
| Cursor HMAC, field-level encryption, PII tokenisation | See SECURITY.md. |
