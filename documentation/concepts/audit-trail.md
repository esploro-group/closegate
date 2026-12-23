---
title: Audit trail — the append-only ledger of gate decisions
description: How closegate records every Allow, Deny, and RequireHumanApproval as an immutable row in audit_events — the contract, schema, and what your auditor will sample.
---

# Audit trail

<div class="answer-box" markdown>
**Every confirm or reject decision the gate makes** — Allow, Deny or RequireHumanApproval — writes one row to closegate's `audit_events` table. This page is the contract: what gets recorded, what's immutable, how to read it, and what your auditor will sample. SQLite triggers reject `UPDATE` and `DELETE` on the table, so neither closegate nor an ordinary SQL client can change a row once written. Each row also carries a hash of itself and of the row before it, so `closegate-engine audit verify` can tell when a row was edited or moved after the fact.
</div>

## The contract

`audit_events` is **append-only**. SQLite triggers refuse any UPDATE or
DELETE:

```sql
CREATE TRIGGER audit_no_update
BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

CREATE TRIGGER audit_no_delete
BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
```

An `UPDATE` or `DELETE` from any SQLite client fails. Someone with
write access to the database file can still drop the triggers, or edit
the file offline, so the triggers are a guard against mistakes and
ordinary access, not proof against a determined insider. The
[hash chain](#hash-chain) is what lets you detect such an edit afterwards.

## Schema

```sql
CREATE TABLE audit_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ts            TEXT NOT NULL DEFAULT (datetime('now')),  -- UTC ISO 8601
  actor_id      TEXT NOT NULL REFERENCES actors(id),
  session_id    TEXT,                                      -- not filled by the engine yet
  event_type    TEXT NOT NULL,
  match_id      TEXT REFERENCES matches(id),
  entry_id      TEXT REFERENCES entries(entry_id),
  before_state  TEXT,
  after_state   TEXT,
  rationale     TEXT,
  payload_json  TEXT,                                      -- JSON string
  prev_hash     TEXT,                                      -- row_hash of the previous row
  row_hash      TEXT                                       -- sha256 of this row, see below
);
```

The `payload_json` field is where verbatim rule text lives, alongside
any event-specific extras. It does not record the model version or a
prompt hash today; see [#21](https://github.com/esploro-group/closegate/issues/21).

## Hash chain

Every row closegate writes (`AuditRepo.write`, in
`packages/closegate_engine/src/closegate_engine/store/repos.py`) carries two
hashes, computed in the same transaction as the insert:

- `row_hash`: lowercase hex SHA-256 of the row's [canonical form](#canonical-form),
  which includes `prev_hash`.
- `prev_hash`: the `row_hash` of the previous chained row. The first chained
  row uses the genesis value, 64 zeros.

Rows are chained in `id` order. Because each row's hash covers the hash before
it, changing any row changes every hash after it.

### What the chain catches, and what it does not

`closegate-engine audit verify` recomputes every hash and stops at the first
row that does not match. It catches:

- a row edited in place (its `row_hash` no longer matches its content);
- a row removed from the middle, or rows moved or swapped (the next row's
  `prev_hash` no longer matches);
- a row inserted directly with SQL instead of through closegate (it has no
  hashes, or the wrong ones).

It does **not** catch:

- **Rows cut from the end.** Delete the last five rows and what is left is
  still a valid, shorter chain.
- **A chain rewritten from the edited row onward.** The hashes use no secret,
  so someone with write access to the file can edit a row and recompute every
  later hash.

Both need the head hash kept somewhere the database file cannot rewrite.
`audit verify` prints it (`head: <hash> (row <id>)`); recording that value
somewhere else, for example in the output of a scheduled job or a ticket, and
checking it still appears in the chain later, catches both. Doing that
automatically is a follow-up, not part of this release. Signing rows or the
head (which would show who wrote them, not only that they changed) is also
not done yet; a signature would cover `row_hash` and go in a column of its own.

### Older databases

`CREATE TABLE IF NOT EXISTS` leaves an existing table alone, so a database
created before the chain gets the two columns added when closegate next opens
it for writing. The table is append-only, so rows already in it cannot be
given hashes: they stay `NULL`, and `audit verify` reports how many rows were
written before the chain started. The first new row chains from the genesis
value. A row without hashes *after* the chain has started is reported as a
break.

### Canonical form

Version `closegate.audit_events.v1`. To compute a row's `row_hash`
independently:

1. Build a JSON object with exactly these keys: `actor_id`, `after_state`,
   `before_state`, `entry_id`, `event_type`, `format`, `match_id`,
   `payload_json`, `prev_hash`, `rationale`, `session_id`, `ts`.
2. `format` is the string `"closegate.audit_events.v1"`. `prev_hash` is the
   stored `prev_hash`. Every other key takes the column's value exactly as
   stored, as a string. `payload_json` is the stored JSON *text*, not parsed
   and re-serialized. A SQL `NULL` is JSON `null`; a key is never left out.
   An empty string stays `""`.
3. There are no numbers in the object, so there is no number format to agree on.
4. Serialize with keys sorted by code point, no whitespace (`,` between
   members and `:` between key and value), and strings escaped as in
   [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785): `"` as `\"`, `\` as
   `\\`, backspace, form feed, newline, carriage return and tab as `\b`, `\f`,
   `\n`, `\r`, `\t`, other characters below U+0020 as `\u00xx` with lowercase
   hex, and everything else (including non-ASCII) as itself.
5. Encode as UTF-8 and take the SHA-256, written as 64 lowercase hex characters.

The row's `id` is not hashed; its position is covered by `prev_hash`.
`tests/fixtures/audit_chain_v1.json` pins sample rows with their exact
canonical bytes and hashes, so a second implementation can check itself
against them. The reference implementation is
`packages/closegate_engine/src/closegate_engine/store/audit_chain.py`.

## Event types

| `event_type` | When emitted | Key payload fields |
|---|---|---|
| `MATCH_PROPOSED` | A matcher or the LLM proposes a match | `match_type`, `amount_usd`, `sl_entry_ids`, `source` |
| `MATCH_CONFIRMED` | Gate allowed a confirm | `auto` (bool), `override` (bool if above materiality) |
| `MATCH_REJECTED` | Gate allowed a reject | `override` (bool if rejecting an engine match) |
| `APPROVAL_REQUIRED` | Gate returned RequireHumanApproval | full clause payload (rule_text + rule_source) |
| `POLICY_VIOLATION` | Gate returned Deny | full clause payload (rule_text + rule_source) |
| `ENTRY_FLAGGED` | An entry transitioned to EXCEPTION | `manual_escalation` (bool) |
| (Future) `INGESTION_*` | Ingestion job lifecycle transitions | adapter, source_fingerprint, row counts |
| (Future) `OUTBOX_*` | Outbox-worker lifecycle | external system, retry count |

The `(Future)` rows land in M0.4 polish + M3.

## What "verbatim rule text" means

When the gate denies or routes to HITL, the response includes a
`PolicyClause`:

```json
{
  "reason": "ACCOUNT_FORCED_HUMAN",
  "rule_text": "Matches involving the Customer Funds (Settlement) account (1030) always require human review due to regulatory segregation requirements.",
  "rule_source": "matching_spec.json#/constraint_hard_rules/2"
}
```

The `rule_text` is a **byte-for-byte copy** of the rule in your
`policy.yaml`. Not a paraphrase. Not an enum value. The exact sentence
your audit committee approved.

The `rule_source` is a JSON-pointer style reference — an auditor can
fetch `policy.yaml` from any point in time (it's PR-tracked in git) and
verify the rule text at the source. Combined with the `audit_events.ts`
column, this gives you "what rule was in effect at this exact moment".

## Reading the audit trail

### Recent events

```sql
SELECT ts, actor_id, event_type, match_id, rationale
FROM audit_events
ORDER BY id DESC
LIMIT 50;
```

Or via the MCP resource: `recon://audit` (paginated 50/page).

### All blocked events for a period

```sql
SELECT
  ts, actor_id, event_type, match_id,
  json_extract(payload_json, '$.rule_text') AS rule_text,
  json_extract(payload_json, '$.rule_source') AS rule_source
FROM audit_events
WHERE event_type IN ('POLICY_VIOLATION', 'APPROVAL_REQUIRED')
  AND ts BETWEEN '2026-04-01' AND '2026-05-01'
ORDER BY ts;
```

### Audit for one specific match

```sql
SELECT ts, actor_id, event_type, before_state, after_state, rationale,
       json_extract(payload_json, '$.rule_text') AS rule_text
FROM audit_events
WHERE match_id = 'MATCH-2026-04-0042'
ORDER BY id;
```

Or via MCP: `recon://audit/match/{match_id}`.

### Filter by actor (forensic)

```sql
SELECT ts, event_type, match_id, rationale
FROM audit_events
WHERE actor_id = 'human:alice'
  AND ts > '2026-04-15'
ORDER BY ts;
```

The `query_audit` MCP tool wraps this with safer parameter handling.

## What goes in `payload_json`

The shape varies by event type:

- `POLICY_VIOLATION` and `APPROVAL_REQUIRED`: the clause, that is
  `reason`, the verbatim `rule_text` and its `rule_source`.
- `MATCH_CONFIRMED`: `auto` (true when the engine auto-confirmed during a
  recon pass) or `override` (true when a confirm crossed the materiality
  threshold).
- Other event types: small event-specific fields (see the table above).

The actor's rationale is in the `rationale` column, not in
`payload_json`. The model version and prompt hash are not recorded yet
([#21](https://github.com/esploro-group/closegate/issues/21)); for sessions run through
`closegate-agent`, see [Reasoning replay](reasoning-replay.md) for where
the model and conversation are kept.

Example `POLICY_VIOLATION` payload:

```json
{
  "reason": "SOD_SAME_ACTOR",
  "rule_text": "The same agent/process that proposes a match cannot also confirm it (segregation of duties).",
  "rule_source": "matching_spec.json#/constraint_hard_rules/1"
}
```

## How to verify tamper-evidence

Run the CLI check:

```sh
closegate-engine audit verify
```

It opens the database read-only and adds no rows. It checks two things:

1. The `audit_no_update` and `audit_no_delete` triggers exist and match the
   definitions above (read from `sqlite_master`).
2. The [hash chain](#hash-chain) is unbroken from the first chained row to
   the last.

If either fails it exits non-zero and names the trigger, or the first broken
row and why (edited content, or a missing, moved or inserted row). On success
it prints the head hash. Schedule it as a SOC 2 monitoring control, and keep
the head hash it prints:

```yaml
# .github/workflows/audit-monitor.yml (example)
on:
  schedule:
    - cron: '0 6 * * *'  # nightly at 06:00 UTC
jobs:
  verify:
    steps:
      - run: closegate-engine audit verify
      - on-failure: alert security team
```

The chain does not catch rows cut from the end, or a chain recomputed by
someone with write access to the file (see
[what the chain catches](#what-the-chain-catches-and-what-it-does-not)).
Until closegate anchors the head hash outside the database itself, the
operational control is:

1. Restrict filesystem access to `data/recon.db`
2. Record the head hash from each `audit verify` run outside the database,
   and check that the previous one is still in the table:
   `SELECT id FROM audit_events WHERE row_hash = '<recorded hash>';` should
   return the row it named
3. Daily backup to immutable storage (S3 Object Lock / Azure Blob
   immutability)

## Retention

closegate imposes no retention. The financial-services norm is **7 years**
per SEC 17 CFR 240.17a-4. Configure your backup pipeline accordingly.

For PCAOB-inspected entities, retention is until "the audit work papers
related to the engagement could reasonably be expected to be retained,
plus 7 years". In practice, treat it as forever.

## Where to go next

- [The policy gate](the-policy-gate.md) — the source of every audit row
- [Segregation of duties](segregation-of-duties.md) — most cited control in audit samples
- [Materiality](materiality.md) — second-most cited
- [For auditors: one-pager](../for-auditors/one-pager.md) — the auditor-facing version with sample queries
- [Control mapping (detailed)](../for-auditors/control-mapping-detailed.md) — sample test plan + paste-ready queries
