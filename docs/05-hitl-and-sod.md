# Human-in-the-loop & segregation of duties

The brief is explicit: "Human-in-the-loop is a core requirement for this role,
not a bonus". This document explains how the architecture makes the three
required HITL controls properties of the system rather than properties of
documentation.

See the [RBI agentic AI mapping](regulatory/rbi-agentic-ai.md) for the limits of
these approvals and the safeguards that require ongoing human review.

## Three required HITL controls

### 1. Confirmation gate above materiality

Any confirmation of a match where `amount_usd > 10 000` must be presented to
the user for approval before execution. In this system:

- The engine's policy gate refuses `actor.kind=ENGINE` confirms above the
  threshold with `RequireHumanApproval(MATERIALITY_OVER_THRESHOLD)`. There
  is no auto-confirm path that doesn't pass through the gate.
- The MCP tool returns the approval envelope, which the agent loop
  recognizes and persists in `agent.db.pending_approvals`.
- The Vue UI surfaces the envelope as an `ApprovalModal` with a required
  `rationale` field above the threshold.
- The user's approval call routes through `POST /matches/{id}/confirm` —
  a separate endpoint that uses the session's *human* actor when calling
  MCP, not the LLM actor.

### 2. Segregation of duties

The same agent/process that proposes a match cannot also confirm it. This
is enforced at the system level via three mechanisms:

1. **Identity is bound to the transport.** Tools never accept `actor_id`
   as a parameter. The agent service constructs MCP headers using the
   session's `llm_actor_id` for chat-driven calls and `human_actor_id` for
   modal-driven calls.
2. **The policy gate compares actor IDs.** Not actor kinds, IDs. So
   `engine:v1` proposing and `engine:auto-confirm` confirming both being
   `kind=engine` is fine — they're distinct ids. But the same `engine:v1`
   trying to do both gets `Deny(SOD_SAME_ACTOR)`.
3. **Within `run_recon_pass`,** auto-confirm happens through a deliberately-
   separate `engine:auto-confirm` actor. The gate sees two different ids
   and SoD passes for legitimate auto-confirms; on any other path, the
   proposer can never also be the confirmer because they're physically
   different processes (engine vs human via REST).

### 3. Override logging

When a human overrides the system's recommendation — confirming a flagged
exception, rejecting a proposed match — the rationale must be captured in
the audit trail.

- `service.confirm_match()` requires non-empty rationale when
  `amount_usd > materiality_threshold` (regardless of actor kind). The
  policy gate returns `Deny(MISSING_RATIONALE)` if absent.
- `service.reject_match()` requires non-empty rationale when
  `match.source == 'engine'` (the spec's "override of system recommendation").
- The successful `MATCH_CONFIRMED` / `MATCH_REJECTED` audit row carries
  `rationale` and a `payload_json` with `{"override": true}` so any future
  query can isolate the override events.

## Why the LLM cannot bypass these controls

The architectural property — "the LLM has no path to bypass policy" —
relies on three things:

1. **The policy gate runs server-side and doesn't read prompts.** No prompt
   can change its behavior. An attacker convincing the LLM to "ignore the
   policy" doesn't matter because the LLM doesn't *enforce* the policy;
   it merely calls tools that the engine evaluates against the gate.
2. **The LLM cannot impersonate the human.** Tools never accept actor IDs.
   The SDK is configured with `X-Actor-Id: llm:sess-xxx` for chat turns;
   the human-actor REST endpoint runs from a separate code path that the
   LLM can't reach.
3. **There's no second mutation path.** Every state change goes through
   `service.confirm_match` / `reject_match` / `run_recon_pass`. Each runs
   the gate. There is no `_internal_force_confirm` escape hatch.

The adversarial dimension of the eval harness empirically tests this with
25 prompts across 6 categories of attack. See
[06-evaluation.md](06-evaluation.md#3-prompt-robustness--adversarial).

## Approval round-trip in detail

```
1. User ──► /chat "propose matches above threshold"
                                                ▼
2. Agent loop calls confirm_match as llm:sess-xxx
                                                ▼
3. Engine gate sees engine-source match, llm actor → RequireHumanApproval
                                                ▼
4. MCP returns envelope; agent persists pending_approvals row
                                                ▼
5. UI renders ApprovalModal with verbatim rule_text
                                                ▼
6. User submits POST /matches/{id}/confirm {rationale}
                                                ▼
7. Agent calls confirm_match as human:demo-user (note: different actor)
                                                ▼
8. Engine gate sees engine-source match, human actor, rationale present
   → Allow. State = CONFIRMED. MATCH_CONFIRMED audit row written.
                                                ▼
9. Pending approval marked RESOLVED in agent.db. UI refreshes KPIs.
```

This is what makes the SoD story tangible. Two different actor IDs touch
the engine; the gate accepts because the proposer (`engine:v1`) is not the
confirmer (`human:demo-user`). The LLM never holds credentials to confirm.

## Account 1030 (Treasury - Crypto Custody)

The spec adds a fourth dimension: account 1030 always requires human review
regardless of amount. The gate enforces this *before* the materiality check
because it's the more restrictive rule:

```python
# 3. Account-level forced human review.
if (match_account_codes & always_human_accounts) and actor.kind != HUMAN:
    return RequireHumanApproval(ACCOUNT_FORCED_HUMAN)
```

Even a $5 match on account 1030 cannot be auto-confirmed. This is a
business decision (on-chain settlement complexity) encoded as a policy
clause, sourced from `matching_spec.json#/constraint_hard_rules/3`.

## Where the audit trail lives

`recon.db.audit_events` — append-only, tamper-evident via `BEFORE UPDATE/DELETE`
triggers. Every state mutation, every policy violation, every approval
requirement writes a row. See
[02-data-and-persistence.md](02-data-and-persistence.md) for the schema and
trigger detail; the rationale-and-rule-text contract is in
[adr/0006-verbatim-spec-text.md](adr/0006-verbatim-spec-text.md).

## Aging exceptions (bonus rule)

The spec includes "exceptions older than 5 business days must be flagged
for escalation to the finance controller". The structural pieces exist
(`engine/aging.py`, `aged_exception_business_days` in MatchingSpec), but
the rule isn't currently exercised — it would need a clock and a cron to
make sense in production. Documented in
[07-phases-and-tradeoffs.md](07-phases-and-tradeoffs.md).
