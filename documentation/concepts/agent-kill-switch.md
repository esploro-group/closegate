---
title: Suspending an agent (the kill switch)
description: How an operator suspends an AI agent or any other actor in closegate, what the engine refuses while it is suspended, how it is resumed, and what lands in the audit log.
---

# Suspending an agent (the kill switch)

<div class="answer-box" markdown>
**An operator can suspend any actor with one command**, typically an
`llm:` agent that is misbehaving. From the moment the suspension commits,
the engine refuses every state change that actor attempts, on every
transport, and writes an audit row for each refusal. Only a different human
can resume it. Rejecting a single match stops one proposal; suspending the
actor stops the agent.
</div>

## Suspend, check, resume

```sh
# Stop the agent. --by defaults to $CLOSEGATE_ACTOR_ID.
closegate-engine actor suspend llm:recon-agent \
  --by human:controller --reason "Proposing matches against closed periods"

# Who is suspended, by whom, since when and why.
closegate-engine actor list --suspended

# Resume it. The operator must be a human other than the suspended actor.
closegate-engine actor resume llm:recon-agent \
  --by human:cfo --reason "Prompt fixed and re-evaluated"
```

`actor list --json` prints the same rows as JSON. You can suspend an id the
engine has not seen yet: it is registered as suspended, so an agent can be
blocked before its first call.

The rules for operators:

- `--by` must be a `human:` actor that is not itself suspended. Agents and
  engine actors cannot suspend or resume anyone.
- `--reason` is required for both commands.
- `resume` needs a human other than the suspended actor, so a suspended
  human cannot lift their own suspension.

## What a suspension blocks

The engine checks the actor's status in the same database transaction as the
write it guards. It does not rely on the agent loop, so it holds for MCP
over stdio, MCP over HTTP, the tool-call gate and direct use of the Python API.

| Path | While the actor is suspended |
|---|---|
| `run_recon_pass`, `propose_match`, `confirm_match`, `reject_match` (`ReconciliationService`) | Refused with `ActorSuspended`; MCP returns a `policy_violation` envelope with reason `ACTOR_SUSPENDED`. |
| `flag_exception`, `escalate_match`, `resolve_escalation` | Refused the same way. |
| The seven `ap_*` tools that write (`ap_ingest_invoice` through `ap_submit_payment_run`) | Refused the same way. |
| `POST /gate/tool-call` (the coding-agent hook) | Decision `deny` with reason `ACTOR_SUSPENDED`, logged as `TOOL_CALL_DENIED`; a human approval the agent already holds is not used. |
| `closegate-engine toolgate approve` by a suspended human | Refused. |
| Reads: resources, `query_audit`, `investigate_exception`, `list_pending_escalations` | Still allowed, so the operator and the agent's user can see what happened. |

Suspending `engine:auto-confirm` on its own keeps recon passes running but
stops auto-confirmation: every proposal waits for a human.

### Work the agent already proposed

Proposals the agent made before it was suspended stay `PROPOSED_MATCH`.
While the agent is suspended:

- **Nobody can confirm them.** A human who tries gets `ACTOR_SUSPENDED` with
  `role: "proposer"`, and the refusal is logged against that human.
- **A human can reject them.** Rejection returns the entries to `UNMATCHED`,
  which is how you clear out a suspect agent's work.

The same rule applies to an AP payment run requested by a suspended actor: it
cannot be approved or submitted (`role: "requester"`).

### Requests in flight and restarts

Every write runs in a `BEGIN IMMEDIATE` transaction, and suspend is a write
too, so SQLite orders them. A request either committed before the suspension
(and its effects stand, and are in the audit log before the
`ACTOR_SUSPENDED` row) or reads the suspension and is refused. No transition
is half applied. A write that is already inside its transaction when the
operator suspends finishes first; the suspension waits for it. The tests in
`tests/test_actor_suspension_adversarial.py` check this with a write held
open mid-transaction, eight concurrent writers and a whole recon pass racing a
suspension (#83).

### Bad arguments from a suspended caller

Every MCP write tool checks for a suspended caller before it looks at its
arguments. A suspended agent that sends an unknown id, an invalid enum or a
malformed payload gets the `ACTOR_SUSPENDED` refusal, with its audit row,
rather than a not-found or invalid-argument error, so it cannot use the tools
to probe what exists and every attempt is on record. The check inside the
write transaction still decides: an actor suspended after this first check is
refused there.

The status is a column on `actors`, so it survives restarts and applies to
every process that opens the database, including servers that were already
running.

## What lands in the audit log

| Event | `actor_id` | Contents |
|---|---|---|
| `ACTOR_SUSPENDED` | The operator | `rationale` is the reason; `payload_json.target_actor` is the suspended actor; `before_state` `active`, `after_state` `suspended`. |
| `POLICY_VIOLATION` with `payload_json.reason = "ACTOR_SUSPENDED"` | The caller that was refused | The verbatim rule text, `action` (for example `confirm_match`), `role` (`actor`, `proposer` or `requester`), and who suspended the actor, when and why. |
| `TOOL_CALL_DENIED` with `reason = "ACTOR_SUSPENDED"` | The agent | Tool-call gate refusals. `gate_decision` records what the gate would otherwise have answered. |
| `ACTOR_RESUMED` | The second operator | `rationale` is the reason; the payload repeats the suspension it lifts. |

The `actors` row only holds the current suspension. The history is in
`audit_events`, which is append-only.

The rule text on every refusal is:

> An operator has suspended this actor. The engine refuses every state change
> by a suspended actor, and every confirmation of work it proposed, until a
> different human actor resumes it.

Its `rule_source` is `system`: it is an engine invariant, not a policy-file
rule, so `policy.yaml` cannot turn it off.

## Where it lives in the code

- Schema: the `status`, `suspended_by`, `suspended_at` and
  `suspension_reason` columns on `actors` in
  [`store/schema.sql`](https://github.com/esploro-group/closegate/blob/main/packages/closegate_engine/src/closegate_engine/store/schema.sql)
  (lines 11-25). Databases created by older releases get the columns from
  `migrate_actor_status()` in `store/db.py`, which `apply_schema()` and every
  guarded write call.
- Enforcement: `actor_tx()` and `refuse_if_suspended()` in
  [`engine/actor_control.py`](https://github.com/esploro-group/closegate/blob/main/packages/closegate_engine/src/closegate_engine/engine/actor_control.py),
  used by every write in `engine/service.py`, `mcp_server/tools.py`,
  `workflows/ap_three_way/mcp_tools.py` and `toolgate.py`.
  `refuse_suspended_caller()` in the same file is the first check that
  `catalog_tool()` in `mcp_server/catalog.py` puts in front of every MCP
  write tool.
- Operator commands: `suspend_actor()` and `resume_actor()` in the same
  module, behind `closegate-engine actor suspend|resume|list`.
- `ActorRepo.upsert()` and the auto-provisioning in `resolve_actor()` are
  `INSERT OR IGNORE`, so neither can reset a suspension.
- Tests: `tests/test_actor_kill_switch.py`.

## Limits

- Identity is still whatever the transport asserts (`X-Actor-Id` or
  `CLOSEGATE_ACTOR_ID`; see #54 and #55). An agent that can choose its own
  id can switch to a new `llm:` id. Suspend the session's id and restrict who
  can reach the engine.
- There is no single switch that suspends every LLM actor at once; suspend
  each id.
- The bundled agent service does not check the status before a turn. The
  model sees the `ACTOR_SUSPENDED` envelope on its next write and the engine
  refuses it either way.
