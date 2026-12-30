---
title: Periodic access reviews
description: How closegate lists every agent, engine and human identity with its effective permissions, how a reviewer attests keep or revoke, how stale identities are found and refused, and what lands in the audit log.
---

# Periodic access reviews

<div class="answer-box" markdown>
**closegate keeps an inventory of every identity that has touched the engine**
(agents, engine actors and humans), with what each can do and when its access
was last reviewed. A reviewer attests each identity: **keep** or **revoke**.
An identity not reviewed within the review interval is **stale**. Stale
identities are reported, and can be refused outright if you turn on fail-closed
enforcement. Every decision is an audit row naming the reviewer, the time and
the decision.
</div>

## Why it is needed

closegate registers an identity the first time it calls the engine (an
`llm:` agent connecting over MCP, for example). Nothing removes it again on
its own. A periodic review is how you confirm that each identity still needs
its access, and remove the ones that do not.

## Run a review

```sh
# 1. The inventory: every identity, its status, activity, review state.
closegate-engine access-review report
closegate-engine access-review report --stale          # only those that need review
closegate-engine access-review report --json           # with effective permissions

# 2. Attest. --reviewer defaults to $CLOSEGATE_ACTOR_ID.
closegate-engine access-review attest \
  --keep llm:recon-agent --keep engine:v1 \
  --revoke llm:old-pilot \
  --reviewer human:controller --note "Q1 access review, ticket ACC-42"
```

One `attest` command is one review: all its decisions are written in one
transaction, or none are. `--keep` and `--revoke` can be repeated.

The rules for reviewers:

- `--reviewer` must be a `human:` actor that is not suspended. Agents and
  engine actors cannot review anyone.
- **A reviewer cannot attest their own access.** If the reviewer is among the
  identities named, the whole review is refused; a different human must
  review them.
- Every identity named must already be registered (shown in the report).
- `--note` is required: what was checked, and where the evidence is.

## What the report shows

| Field | Meaning |
|---|---|
| `status` | `active` or `suspended` (see [Suspending an agent](agent-kill-switch.md)). |
| `event_count`, `first_seen`, `last_seen`, `never_used` | Activity from the audit log. An identity with no events was registered but never acted. |
| `effective_permissions` | What the identity can call today: every MCP write tool, plus `toolgate_approve`, `toolgate_reject`, `actor_suspend_resume` and `access_review_attest` for humans. Empty while suspended. |
| `limits` | What the gate still requires of a non-human identity on each call, such as a human for confirmations above materiality. |
| `last_review_at`, `last_reviewed_by`, `last_decision` | The latest attestation, read from the audit log. |
| `review_due_at`, `review_state` | `current`, `stale` (past due) or `revoked`. |

closegate has no per-identity roles yet ([#55](https://github.com/esploro-group/closegate/issues/55)),
so the permissions are those of the identity's kind; the gate and the workflow
state machines decide each call.

## Review interval and stale identities

`CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS` (default `90`) sets how long a `keep`
stays current. An identity is **stale** one interval after its latest `keep`,
or one interval after it was registered if it has never been reviewed.

## Enforcement: flag or refuse

`CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT` decides what a stale identity can do:

| Setting | A stale identity | A revoked identity |
|---|---|---|
| `flag` (default) | Writes proceed. The report lists it; `report --fail-on-stale` exits with code 2, for a scheduled job or alert. | Suspended, so every write is refused. |
| `refuse` (fail closed) | Every state change is refused with reason `ACCESS_REVIEW_LAPSED` and a `POLICY_VIOLATION` audit row, until a different human attests `keep`. Reads stay available. | Suspended, so every write is refused. If it is later resumed, it stays refused until someone attests `keep`. |

A `revoke` decision always suspends the identity through the
[kill switch](agent-kill-switch.md), whatever the setting: it takes effect on
the next write, on every transport. Undo it with `closegate-engine actor
resume` (a different human), and, in `refuse` mode, a new `keep`.

In `refuse` mode the check runs inside the same write transaction as the
suspension check, on MCP over stdio and HTTP, `POST /gate/tool-call` and the
Python API. Engine actors (`engine:v1`, `engine:auto-confirm`) need reviews
too, or recon passes stop when they go stale. Reviews themselves are not
blocked, so a deployment where every identity is stale can still recover.

## What lands in the audit log

Each identity in a review gets one `ACCESS_REVIEW_ATTESTED` row:

- `actor_id`: the reviewer; `rationale`: the note.
- `before_state` / `after_state`: the review state before and after (`stale` → `current`, say).
- `payload_json`: `review_id` (shared by every row of one review),
  `target_actor`, `target_kind`, `reviewer`, `reviewed_at`, `decision`,
  `interval_days`, `next_review_due`, the `effective_permissions` and `limits`
  that were attested, `status_at_review`, and the previous review's time and
  decision.

A `revoke` also writes an `ACTOR_SUSPENDED` row with the same
`access_review_id`. A refusal in `refuse` mode is a `POLICY_VIOLATION` row
with reason `ACCESS_REVIEW_LAPSED`, the action refused and the review state.

The review state is read back from these rows, not from a table column, so a
review cannot be backdated without breaking the
[hash chain](audit-trail.md#hash-chain).

## Limits of this first version

- Identity is still asserted by the transport (`CLOSEGATE_ACTOR_ID` or
  `X-Actor-Id`), so the inventory shows which ids acted, not who held them
  ([#54](https://github.com/esploro-group/closegate/issues/54),
  [#55](https://github.com/esploro-group/closegate/issues/55)).
- The decision covers an identity's access as a whole; there are no
  per-tool grants to keep or revoke one by one.
- Self-review is checked by identity only. closegate does not record who owns
  an agent, so it cannot stop a human from reviewing an agent they run.
- The review is run from the CLI; there is no MCP tool or web screen for it yet.

Code: `packages/closegate_engine/src/closegate_engine/engine/access_review.py`.
Tests: `tests/test_access_review.py`.

## Review identities from another system

Pass one `--include SYSTEM=FILE` per system. For example, to review Voicegate
alongside local identities and a second inventory, run

```sh
closegate-engine access-review report --include voicegate=voicegate.json --include crm=crm.json --json
```

Use a stable, unique system name (lowercase letters, digits, dots, underscores
and hyphens, starting with a letter or digit). Mixed reports label local
identities `closegate`, a reserved name. Without `--include` the report keeps
its original format.

Each file is a JSON object with this shape. Include every field, use timestamps
with a time zone and use `null` for unknown last use or an unrevoked identity.
Never include credentials, key material or hashes.

```json
{
  "schema": "access-inventory/1",
  "identities": [
    {
      "id": "apikey:k1",
      "kind": "service",
      "tenant": "north",
      "roles": ["reader"],
      "created_at": "2026-01-01T00:00:00Z",
      "last_used_at": null,
      "revoked_at": null
    }
  ]
}
```

IDs must be unique within each system, including across tenants. A bad schema,
malformed entry, duplicate ID or unreadable file stops the whole report.
The review clock starts at creation or the latest keep for that system and ID.
Using a key does not reset the clock. A source revocation overrides a keep.
Both `--stale` and `--fail-on-stale` include external stale and revoked entries.

```sh
closegate-engine access-review attest --system voicegate --revoke apikey:k1 --reviewer human:controller --note "Q4 review, ticket 42"
```

An external attestation records the system, ID, reviewer, time, decision and
note in the local audit log. Check the ID against the report first. Attestation
does not reread the file or contact the source. A revoke records the decision
only. Carry it out in the source system (for example, with
`voicegate-control key revoke`) and export a fresh inventory to confirm it.
Without `--system`, revoke still suspends the local actor.
