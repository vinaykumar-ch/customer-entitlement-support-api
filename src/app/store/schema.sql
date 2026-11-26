-- Platform-owned data only. Cases / entitlements / usage stay in their systems of record;
-- we persist what the PLATFORM is responsible for: idempotency, audit, webhooks + outbox.
-- SQLite locally (WAL mode); the same DDL maps 1:1 to Postgres in production.

-- 1) Idempotency records ------------------------------------------------------------------
-- Scope = (principal_key, idem_key): principal_key = client_id + ':' + sub, so two users of the
-- same OAuth client (e.g. the Copilot) can never collide on, or replay, each other's keys.
-- request_hash detects key reuse with a different payload (-> 422).
-- state: in_progress | completed. TTL sweep via expires_at index.
CREATE TABLE IF NOT EXISTS idempotency_records (
  principal_key   TEXT    NOT NULL,
  idem_key        TEXT    NOT NULL,
  request_hash    TEXT    NOT NULL,
  state           TEXT    NOT NULL CHECK (state IN ('in_progress','completed')),
  response_status INTEGER,
  response_body   TEXT,
  created_at      TEXT    NOT NULL,
  expires_at      TEXT    NOT NULL,
  PRIMARY KEY (principal_key, idem_key)
);
CREATE INDEX IF NOT EXISTS ix_idem_expires ON idempotency_records (expires_at);

-- 2) Audit log (append-only) --------------------------------------------------------------
-- Every write (and every denied write) by every principal; agent recorded separately from the
-- human it acts for. Indexed for the three questions auditors ask:
--   "what did user X / agent Y do?"  "what happened to case Z?"  "trace this request".
CREATE TABLE IF NOT EXISTS audit_log (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  ts             TEXT NOT NULL,
  actor_sub      TEXT NOT NULL,
  agent          TEXT,
  client_id      TEXT NOT NULL,
  action         TEXT NOT NULL,          -- e.g. case.comment.create, case.escalate
  resource_type  TEXT NOT NULL,
  resource_id    TEXT NOT NULL,
  outcome        TEXT NOT NULL,          -- success | denied | conflict | error
  correlation_id TEXT NOT NULL,
  details        TEXT                     -- JSON, never contains secrets / ARR / comment bodies
);
CREATE INDEX IF NOT EXISTS ix_audit_actor    ON audit_log (actor_sub, ts);
CREATE INDEX IF NOT EXISTS ix_audit_agent    ON audit_log (agent, ts);
CREATE INDEX IF NOT EXISTS ix_audit_resource ON audit_log (resource_type, resource_id, ts);
CREATE INDEX IF NOT EXISTS ix_audit_corr     ON audit_log (correlation_id);
-- append-only enforcement
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

-- 3) Webhook subscriptions ----------------------------------------------------------------
CREATE TABLE IF NOT EXISTS webhook_subscriptions (
  id          TEXT PRIMARY KEY,
  url         TEXT NOT NULL,
  events      TEXT NOT NULL,             -- JSON array
  secret      TEXT NOT NULL,             -- prod: stored in a secrets manager / envelope-encrypted
  active      INTEGER NOT NULL DEFAULT 1,
  description TEXT,
  owner_sub   TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_wh_sub_active ON webhook_subscriptions (active);

-- 4) Transactional outbox + deliveries ------------------------------------------------------
-- outbox_events is written in the SAME transaction as the audit record of the state change;
-- a background dispatcher fans each event out into one delivery per subscription.
CREATE TABLE IF NOT EXISTS outbox_events (
  id             TEXT PRIMARY KEY,       -- event id == webhook-id header
  type           TEXT NOT NULL,
  payload        TEXT NOT NULL,          -- JSON event body
  created_at     TEXT NOT NULL,
  dispatched_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_outbox_pending ON outbox_events (dispatched_at, created_at);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id        TEXT NOT NULL REFERENCES outbox_events(id),
  subscription_id TEXT NOT NULL REFERENCES webhook_subscriptions(id),
  status          TEXT NOT NULL CHECK (status IN ('pending','delivered','dead')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  last_error      TEXT,
  last_status     INTEGER,
  updated_at      TEXT NOT NULL,
  UNIQUE (event_id, subscription_id)
);
CREATE INDEX IF NOT EXISTS ix_deliveries_due ON webhook_deliveries (status, next_attempt_at);
