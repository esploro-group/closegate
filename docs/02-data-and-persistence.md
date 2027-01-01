# Data & persistence

## Two databases by ownership

The MCP boundary is a real process boundary, so each side owns its own SQLite
file. The engine never touches `agent.db`; the agent never touches `recon.db`.
The only path between them is the MCP HTTP endpoint.

| File | Owner | Tables |
|---|---|---|
| `data/recon.db` | Engine + MCP server | `actors`, `entries`, `matches`, `audit_events` |
| `data/agent.db` | Agent service | `sessions`, `chat_messages`, `agent_traces`, `pending_approvals` |

ADR [0004-two-databases-mcp-boundary.md](adr/0004-two-databases-mcp-boundary.md)
explains why this matters for SOX traceability and why we don't fall back to a
"shared schema for convenience".

## SQLite vs JSON

We chose SQLite. ADR [0001-sqlite-vs-json.md](adr/0001-sqlite-vs-json.md) is
the long form; the short version:

1. **Concurrency.** Three processes touch state simultaneously (FastAPI workers,
   the MCP server, the eval harness). WAL mode gives multi-reader / single-writer
   without code.
2. **Atomic SoD.** Compare proposer to confirmer, write new state, write audit
   row — all in `BEGIN IMMEDIATE` … `COMMIT`. JSON would need a global lockfile.
3. **Append-only audit.** `BEFORE UPDATE/DELETE` triggers raise on tamper. JSON
   has no equivalent.
4. **Forensic queries.** "Every override on account 1030 over $50k in this
   close" is one SQL line.
5. **Reviewer experience.** `sqlite3 data/recon.db ".schema"` is universal.

JSON stays as the seed-data format only.

## `recon.db` schema (engine-owned)

Source of truth: `packages/recon_engine/src/closegate_engine/store/schema.sql`.

### `actors`
LLM, human, and engine identities. Pre-seeded with `engine:v1` and
`human:demo-user`; LLM session actors (`llm:sess-*`) auto-provision on first
MCP contact.

### `entries`
GL + SL entries from the seed. State enum:
`UNMATCHED → PROPOSED_MATCH → CONFIRMED | EXCEPTION`. Indexed by
`(account_code, reference)` and `state`.

### `matches`
Each row is one engine-or-LLM-or-human-proposed pairing. Multi-to-one stored
as a JSON array in `sl_entry_ids` (one match row, N SL ids — see
[03-engine-and-policy.md](03-engine-and-policy.md) for matcher logic).
Carries `proposed_by` (the proposer's actor id) — the SoD check reads this
field directly.

### `audit_events`
Append-only via two `BEFORE` triggers:

```sql
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
```

Verified by `closegate-engine audit verify` (which checks, read-only, that
both triggers exist with these definitions) and by
`tests/test_audit_append_only.py`. Each row also carries `prev_hash` and
`row_hash`, a SHA-256 chain that `audit verify` walks to find rows edited or
moved after the fact (#111; `store/audit_chain.py`, `tests/test_audit_chain.py`).

`payload_json` is where the verbatim policy text lands for every blocked
event:

```json
{
  "reason": "MATERIALITY_OVER_THRESHOLD",
  "rule_text": "Auto-confirm is NEVER permitted for matches above $10,000, regardless of match type or confidence.",
  "rule_source": "matching_spec.json#/constraint_hard_rules/0"
}
```

ADR [0006-verbatim-spec-text.md](adr/0006-verbatim-spec-text.md) explains
why we keep the rule text verbatim and traceable to a JSON-pointer source.

### Tool-call redaction (#175)

`TOOL_CALL_*` rows store the proposed `tool_input` so approvers can see what they are approving.
A tool-gate map can set per-rule `redact` paths and map-wide `redact_patterns` (`email`, `iban`)
so listed or matching values are replaced with `[redacted:<path or pattern>]` before the row is
written. Markers deliberately contain no hash of the value: a truncated sha256 of a card number
or IBAN can be brute-forced. The `fingerprint` still binds the full, unredacted arguments, so
approvals remain exact; `toolgate pending` shows the redacted input plus the fingerprint, and an
approver who needs the raw value must read it from the system of record. Because `audit_events` is
append-only, redaction is **not retroactive** for rows already written, and a map with no redaction
keys stores `tool_input` exactly as before. Fields the gate decides on (`amount`, `accounts`,
`when` and `window` paths) cannot be redacted: `redact` paths overlapping them are rejected at map
load, and `redact_patterns` skip them so rolling windows and rule selection keep working. See
[tool-gate map reference](../documentation/reference/tool-gate-map.md#redaction-in-the-audit-log).

## `agent.db` schema (agent-owned)

Source of truth:
`packages/agent_service/src/closegate_agent/store/schema.sql`.

| Table | Purpose |
|---|---|
| `sessions` | One row per chat session: `(id, human_actor_id, llm_actor_id, model)`. The LLM actor is `llm:{session_id}`. |
| `chat_messages` | Append-only message stream. `role IN (user, assistant, tool_use, tool_result, system)`; content stored as JSON. |
| `agent_traces` | Per-turn telemetry: kind (agent_turn / mcp_tool_call / mcp_resource_read), tool_name, latency_ms, cache & input/output tokens. |
| `pending_approvals` | Persisted approval envelopes surfaced from policy violations during a chat turn. State machine: `PENDING → RESOLVED | EXPIRED`. |

Why these are agent-side:

- *Chat history* shouldn't pollute the engine's audit log. The engine writes
  audit events for state mutations; chat is orchestration metadata.
- *Telemetry* (agent_traces) feeds the latency dimension of the eval harness
  and the Advanced tab's debug panels. It's per-deployment, not auditable.
- *Pending approvals* are session-scoped UI state. When the human resolves
  one through the modal, we mark it RESOLVED in agent.db and call MCP as
  the human actor — engine writes the actual `MATCH_CONFIRMED` audit row.

## FX rate (intentional simplification)

The seed includes EUR-denominated GL entries; materiality is in USD. We
normalize at proposal time using a fixed `CLOSEGATE_FIXED_FX_EUR_USD=1.10`
rate, documented in `.env.example` and consumed in
`engine/matchers/base.py:to_usd`.

Production would integrate a daily FX feed (e.g. ECB reference rate). The
constant is the right shortcut for a take-home — the matching spec doesn't
prescribe an FX path, and the policy decisions don't materially differ at
the boundaries of our seed.

## `seed/` and provenance

Seed JSONs are copied verbatim from the assignment package
(`specs/practical_exercise_SA_AI/`). `closegate-engine validate` records
sha256 fingerprints for each seed file at startup so a reviewer can confirm
they haven't been edited. The engine refuses to start if `matching_spec.json`
drifts from the expected shape — see
[03-engine-and-policy.md](03-engine-and-policy.md) for the parser.
