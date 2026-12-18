---
title: Segregation of duties (SoD) in closegate
description: How closegate enforces segregation of duties at the architecture level — the actor that proposed a match cannot also confirm it, with identity bound to the HTTP transport.
---

# Segregation of duties

<div class="answer-box" markdown>
**SoD is the defining check in closegate** — the actor that proposed a match cannot also confirm it. Everything else in the policy gate exists to support this single rule. It is enforced at the architecture level: identity is bound to the HTTP transport, not to a tool parameter, so the LLM cannot impersonate a human reviewer. This page is the deep dive on what it does, why it matters, and how to extend it for your team's structure.
</div>

## The rule, in one sentence

> The actor that proposed a match **cannot** also confirm it.

In code:

```python
if match.proposed_by == actor.id:
    return Deny(self._clause(PolicyReason.SOD_SAME_ACTOR))
```

This single check shows up in 21/21 of the policy-enforcement eval scenarios
and is the most common reason your auditor will sample audit events. The
verbatim rule text — quoted on every `POLICY_VIOLATION` audit row — is the
artifact your auditor reads.

## Why it matters for AI

SoD has been a foundational financial control since well before AI. What's
new is that **the LLM and the human reviewer are now distinct actors in
the same system**. Without SoD enforcement, an LLM could propose a match,
"reason" itself into confirming it, and leave an audit trail that says
"approved" without any human review.

closegate makes that impossible at the architecture level:

- The LLM's session has actor ID `llm:<session_id>`
- The human reviewer's actor ID is `human:<userid>` (from your IdP)
- The gate refuses any confirm where `proposed_by` and `actor.id` match
- Identity is bound to the **HTTP transport**, not to a tool parameter — the
  LLM cannot impersonate the human by passing a different `actor_id`

This is also why closegate enforces "no `actor_id` tool parameter" as an
architectural invariant. There is no API where the LLM (or a misbehaving
human) can set their own actor.

## Three layers of SoD enforcement

### 1. Match SoD (the original rule)

Match confirms refuse when `proposed_by == actor.id`. This catches:

- LLM proposes a match → LLM tries to confirm → blocked
- Human Alice proposes → Alice tries to confirm → blocked
- Engine auto-proposes → engine actor (`engine:v1`) tries to confirm → blocked

The eval suite includes scenarios for all three.

### 2. FSM-level distinct-actor checks

Several FSM transitions carry `requires_distinct_actor=True` independent of
the policy gate's match-confirm path. These catch SoD violations on
transitions the original gate didn't model:

| FSM | Transition | Why distinct-actor required |
|---|---|---|
| `match` | `confirm` (T2) | The original Match SoD rule |
| `approval` | `approve` (T2) | An approver must differ from the originator |
| `exception` | `resolve` (T2) | An exception-resolver must differ from the detector |
| `period_close` | `finalize` (T2) | The signer must differ from the close-initiator |

### 3. Dual-human checks (T3 transitions)

Some transitions need not just distinct actors but **two distinct humans**:

| FSM | Transition | Why dual-human |
|---|---|---|
| `match` | `resolve_dual` (T3) | Force-confirming an exception is a controller override; two humans is the audit standard |
| `approval` | `approve` (T2 + `requires_distinct_human`) | Approver must be human (not LLM, not engine) and distinct from the originator |
| `exception` | `manager_resolve` (T2 + `requires_distinct_human`) | Escalation resolution by a manager-tier human |
| `period_close` | `reopen` (T3) | Reopening a closed period needs two named humans on the audit row |

LLM actors are structurally excluded from `requires_distinct_human=True`
transitions — the FSM `transition()` method raises a `TransitionError` if
the actor kind isn't `human`.

## What your team needs to do

### 1. Distinct identity per person

Every human reviewer needs a stable, unique `actor_id` from your IdP. The
demo's `human:demo-user` is for development only — deactivate it in
production.

Recommended convention:

- `human:alice@yourcompany.com`
- `human:emp-12345` (employee number)
- `human:okta-jdoe` (IdP-prefixed)

Whatever you pick, document it in `SECURITY.md` for your deployment.

### 2. Distinct engine + LLM identities

The engine has two actors by default:

- `engine:v1` — proposer (runs the matchers, surfaces proposals)
- `engine:auto-confirm` — confirmer (auto-confirms sub-materiality exact matches)

These are deliberately different so engine-side SoD holds. If you customize
the engine's auto-confirm path, preserve this pattern.

The LLM gets a per-session actor: `llm:<session_id>` where `session_id` is
a ULID generated when the chat session is created. Each session is a
distinct actor; this is why an LLM can't approve its own work across turns.

### 3. Distinct manager / approver pool

For T2/T3 transitions you need a separate pool of human actors who can act
as the "second human". The simplest pattern: tag actors in your IdP with a
role (e.g. `closegate:approver`, `closegate:manager`) and surface that role
in the UI's approval inbox.

## Common questions

### "Can two analysts approve each other's work?"

Yes — as long as `proposer.id != confirmer.id`, SoD is satisfied. The
policy doesn't model seniority; if your team's controls require senior
sign-off above a threshold, encode that in `policy.yaml` via the
`account_sensitivity` map or a custom tier route.

### "What if the proposer leaves the company?"

The original audit row stays intact (append-only). New work uses a new
actor; deactivate the old actor's IdP account and suspend its actor record
with `closegate-engine actor suspend human:... --reason "left the company"`,
so the engine refuses anything it attempts. The record stays for historical
lookup. The recommended pattern is **suspend, do not delete**: the audit
row's `actor_id` is forensic evidence. See
[Suspending an agent](agent-kill-switch.md).

### "Can a controller bypass SoD in an emergency?"

Only via a T3 transition (e.g. `match.resolve_dual`) which itself requires
**two** distinct humans. There is no single-human override path. If your
audit committee approves a one-off emergency override, the path is to
record the override as a T3 transition with both names — not to bypass the
control.

### "Does SoD apply to read-only operations?"

No. T0 operations (read, propose, summarize) don't have SoD requirements.
SoD is a *mutation* concept; it kicks in when state changes.

## How closegate's SoD differs from a traditional ERP

Traditional ERPs (NetSuite, Sage Intacct) enforce SoD via **role-based
permissions**. A user with role "Preparer" cannot also have role
"Approver". The control is configuration-level.

closegate enforces SoD via **identity comparison at the transaction
boundary**. The same human could in principle have both roles in your IdP;
the gate doesn't care about roles. It cares that the actor on the confirm
is different from the actor on the propose.

This is actually stricter — a privileged user can have both permissions in
your IdP, but they still cannot self-approve a specific transaction. The
control is mathematical, not configurational.

## Where to go next

- [The policy gate](the-policy-gate.md) — the chokepoint that enforces this
- [What we automate](what-we-automate.md) — the tier model that drives transition routing
- [State machines](state-machines.md) — where the per-FSM distinct-actor flags live
- [Materiality](materiality.md) — the second-most-cited control after SoD
- [For auditors: one-pager](../for-auditors/one-pager.md) — the auditor-facing version of this page
