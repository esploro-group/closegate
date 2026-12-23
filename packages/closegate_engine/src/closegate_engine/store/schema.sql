-- recon.db schema. Engine-owned. The agent service has no access to this DB.
--
-- Monetary columns are TEXT (canonical Decimal string) — never REAL.
-- SQLite's REAL is IEEE 754 double, which silently corrupts cents over time;
-- closegate stores all amounts via str(Decimal) and reconstructs via
-- Decimal(...) on read. See packages/closegate_policy/src/closegate_policy/money.py.
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS actors (
  id                 TEXT PRIMARY KEY,
  kind               TEXT NOT NULL CHECK(kind IN ('human','engine','llm')),
  display_name       TEXT NOT NULL,
  created_at         TEXT NOT NULL DEFAULT (datetime('now')),
  -- Operator kill switch (#81). The engine refuses every state change by a
  -- 'suspended' actor (engine/actor_control.py). Only `closegate-engine actor
  -- suspend|resume` writes these columns; ActorRepo.upsert() never does.
  -- Databases created before #81 get the columns from
  -- store/db.py:migrate_actor_status().
  status             TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended')),
  suspended_by       TEXT,
  suspended_at       TEXT,
  suspension_reason  TEXT
);

CREATE TABLE IF NOT EXISTS entries (
  entry_id      TEXT PRIMARY KEY,
  side          TEXT NOT NULL CHECK(side IN ('GL','SL')),
  account_code  TEXT NOT NULL,
  account_name  TEXT NOT NULL,
  amount        TEXT NOT NULL,                    -- Decimal canonical string
  currency      TEXT NOT NULL,
  counterparty  TEXT,
  reference     TEXT,
  ts            TEXT NOT NULL,
  state         TEXT NOT NULL DEFAULT 'UNMATCHED'
                CHECK(state IN ('UNMATCHED','PROPOSED_MATCH','CONFIRMED','EXCEPTION'))
);
CREATE INDEX IF NOT EXISTS idx_entries_account_ref ON entries(account_code, reference);
CREATE INDEX IF NOT EXISTS idx_entries_state ON entries(state);

CREATE TABLE IF NOT EXISTS matches (
  id              TEXT PRIMARY KEY,
  gl_entry_id     TEXT NOT NULL REFERENCES entries(entry_id),
  sl_entry_ids    TEXT NOT NULL,                  -- JSON array
  match_type      TEXT NOT NULL CHECK(match_type IN ('exact_match','fuzzy_match','multi_to_one')),
  source          TEXT NOT NULL CHECK(source IN ('engine','llm','human')),
  proposed_by     TEXT NOT NULL REFERENCES actors(id),
  state           TEXT NOT NULL CHECK(state IN ('PROPOSED_MATCH','CONFIRMED','REJECTED','EXCEPTION')),
  amount_usd      TEXT NOT NULL,                  -- Decimal canonical string
  amount_diff     TEXT NOT NULL DEFAULT '0',      -- Decimal canonical string
  confidence      TEXT,                           -- Decimal canonical string, nullable
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  resolved_at     TEXT,
  resolved_by     TEXT REFERENCES actors(id)
);
CREATE INDEX IF NOT EXISTS idx_matches_state ON matches(state);
CREATE INDEX IF NOT EXISTS idx_matches_gl ON matches(gl_entry_id);

CREATE TABLE IF NOT EXISTS audit_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            TEXT NOT NULL DEFAULT (datetime('now')),
  actor_id      TEXT NOT NULL REFERENCES actors(id),
  session_id    TEXT,                              -- agent-side concept; opaque on engine side
  event_type    TEXT NOT NULL,
  match_id      TEXT REFERENCES matches(id),
  entry_id      TEXT REFERENCES entries(entry_id),
  before_state  TEXT,
  after_state   TEXT,
  rationale     TEXT,
  payload_json  TEXT,
  -- Hash chain (#111), filled by AuditRepo.write (store/audit_chain.py).
  -- row_hash = sha256 of the canonical form of this row plus prev_hash;
  -- prev_hash = row_hash of the previous chained row (genesis: 64 zeros).
  -- Databases created before #111 get the columns from
  -- store/audit_chain.py:migrate_audit_chain(); their older rows stay NULL.
  prev_hash     TEXT,
  row_hash      TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_match ON audit_events(match_id);
CREATE INDEX IF NOT EXISTS idx_audit_actor_ts ON audit_events(actor_id, ts);
CREATE INDEX IF NOT EXISTS idx_audit_event_type ON audit_events(event_type);

-- Tamper-evidence: audit_events is append-only.
CREATE TRIGGER IF NOT EXISTS audit_no_update
BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

CREATE TRIGGER IF NOT EXISTS audit_no_delete
BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

-- Seed system actors. Real LLM/human actors are auto-provisioned by the MCP auth layer
-- on first contact.
INSERT OR IGNORE INTO actors(id, kind, display_name) VALUES
  ('engine:v1', 'engine', 'Reconciliation Engine v1'),
  ('human:demo-user', 'human', 'Demo Finance User');

-- ---------------------------------------------------------------------------
-- M0.4 concurrency primitives — additive tables for opt-in atomic-txn pattern
-- ---------------------------------------------------------------------------

-- Idempotency keys: dedupe replayed tool calls. The `scope` column records
-- the tool's idempotency_scope (from @register_tool) for audit traceability.
-- Existing tool paths do NOT use this yet; see closegate_policy.txn for the
-- opt-in wrapper.
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key             TEXT PRIMARY KEY,
  scope           TEXT NOT NULL,
  response_blob   TEXT,
  created_at_utc  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Advisory locks: single-writer per logical key (workflow, period, entity).
-- Race-free under WAL mode via INSERT OR IGNORE + rowcount inspection.
CREATE TABLE IF NOT EXISTS advisory_locks (
  key             TEXT PRIMARY KEY,
  acquired_at_utc TEXT NOT NULL,
  holder_id       TEXT
);

-- Outbox: external side-effects (Slack, webhooks, downstream sync) deferred
-- until the gate transaction commits. A separate worker drains this with
-- backoff. Never fire side effects inside the gate transaction —
-- deadlock + double-fire risk.
CREATE TABLE IF NOT EXISTS outbox (
  id                  TEXT PRIMARY KEY,             -- ULID
  event_type          TEXT NOT NULL,
  payload             TEXT NOT NULL,                -- JSON string
  created_at_utc      TEXT NOT NULL DEFAULT (datetime('now')),
  attempts            INTEGER NOT NULL DEFAULT 0,
  status              TEXT NOT NULL DEFAULT 'PENDING'
                      CHECK(status IN ('PENDING','PROCESSED','FAILED','DEAD_LETTER')),
  last_attempt_utc    TEXT,
  last_error          TEXT,
  dead_letter_at_utc  TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox(status, created_at_utc);
CREATE INDEX IF NOT EXISTS idx_outbox_event_type ON outbox(event_type);

-- ---------------------------------------------------------------------------
-- M3.1 AP workflow storage — polymorphic-by-kind to keep the schema small
-- while the workflow is alpha. The full per-type tables ship in M3.5
-- alongside the Vue UI's denormalized read paths.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS ap_records (
  record_id        TEXT PRIMARY KEY,
  record_kind      TEXT NOT NULL CHECK(record_kind IN (
                       'vendor_master', 'purchase_order', 'invoice',
                       'goods_receipt', 'three_way_match', 'payment_run'
                   )),
  payload          TEXT NOT NULL,            -- full JSON serialization of the record
  state            TEXT,                      -- record-kind-specific state enum value
  vendor_id        TEXT,                      -- denormalized for fast lookup
  po_id            TEXT,                      -- denormalized
  invoice_id       TEXT,                      -- denormalized (matches/payment-runs reference this)
  entity_id        TEXT,                      -- per-entity AP for holdcos
  created_at_utc   TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at_utc   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ap_records_kind     ON ap_records(record_kind);
CREATE INDEX IF NOT EXISTS idx_ap_records_state    ON ap_records(record_kind, state);
CREATE INDEX IF NOT EXISTS idx_ap_records_vendor   ON ap_records(vendor_id);
CREATE INDEX IF NOT EXISTS idx_ap_records_po       ON ap_records(po_id);
CREATE INDEX IF NOT EXISTS idx_ap_records_invoice  ON ap_records(invoice_id);
CREATE INDEX IF NOT EXISTS idx_ap_records_entity   ON ap_records(entity_id);

-- ---------------------------------------------------------------------------
-- M2.6 escalations — lightweight manager-escalation routing.
-- One row per escalation request; resolution comes via the gate's normal
-- confirm/reject path (the target_approver acts on the linked match).
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS escalations (
  id               TEXT PRIMARY KEY,             -- ULID
  match_id         TEXT NOT NULL,                -- which match was escalated
  escalated_by     TEXT NOT NULL,                -- actor_id of the requestor
  escalated_to     TEXT,                          -- optional named approver (else "any manager")
  reason           TEXT NOT NULL,                 -- verbatim free-form text
  status           TEXT NOT NULL DEFAULT 'PENDING'
                   CHECK(status IN ('PENDING', 'RESOLVED_CONFIRM', 'RESOLVED_REJECT', 'WITHDRAWN')),
  created_at_utc   TEXT NOT NULL DEFAULT (datetime('now')),
  resolved_at_utc  TEXT,
  resolved_by      TEXT
);
CREATE INDEX IF NOT EXISTS idx_escalations_match     ON escalations(match_id);
CREATE INDEX IF NOT EXISTS idx_escalations_status    ON escalations(status);
CREATE INDEX IF NOT EXISTS idx_escalations_to        ON escalations(escalated_to);
