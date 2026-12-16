---
title: The policy gate — closegate's single state-change chokepoint
description: How closegate's policy gate is the single function every state-changing tool call passes through — returning Allow, RequireHumanApproval, or Deny with a rule source for blocked actions.
---

# The policy gate

<div class="answer-box" markdown>
**The policy gate is the single chokepoint every state-changing tool call passes through.** It is the most important part of closegate. Every confirm, reject, flag-exception, or reopen-period call — whether from the AI agent, a human in the UI, or the engine auto-confirming — runs one function that returns `Allow`, `RequireHumanApproval`, or `Deny`. There is no second mutation API, no back door. Each reconciliation confirm or reject decision records its policy source in the audit log.
</div>

## What it is

A function. Every time the AI agent (or a human via the UI, or the engine
auto-confirming a match) tries to change state — confirm a match, reject a
match, flag an exception, reopen a period — the call goes through one
function:

```
policy.gate(action, match, actor, accounts, rationale) → Allow | RequireHumanApproval | Deny
```

If the gate returns `Allow`, the change happens. If `RequireHumanApproval`,
an approval envelope appears in your inbox. If `Deny`, the change is blocked
and a `POLICY_VIOLATION` row is written to the audit log with the rule text and source.

There is no second mutation API. There is no back door. The gate is the
only path.

## Why it matters

**For your team:** the gate makes the rules of engagement visible. When an
engine confirm exceeds materiality, the approval request identifies the
applicable threshold.

**For your auditor:** confirm and reject events carry the policy source,
SHA-256 of the loaded file bytes, entity ID and effective USD threshold in
`audit_events.payload_json`. Blocked decisions also identify the rule.
Structured controls produce a description of the applicable value.

**For your AI risk register:** the gate is your defense against the
"the LLM did it" problem. The LLM cannot bypass the gate by being clever
with its prompt — the gate runs server-side and reads no prompt. At startup,
the engine loads [policy.yaml](../reference/policy-yaml-reference.md) from
`policy/policy.yaml` in the working directory or `CLOSEGATE_POLICY_PATH`.
YAML takes precedence for policy and the engine logs that choice.
`matching_spec.json` supplies matching mechanics and mandatory account reviews.
It governs the full policy only
when no explicit path is set and the default file is absent. Invalid YAML
or a missing configured file stops startup.

## What the gate enforces

| Rule | Where it fires |
|---|---|
| Segregation of duties | Same actor cannot both propose and confirm a match |
| Materiality threshold | Engine confirms above the GL entity override or global threshold escalate to HITL |
| Sensitive-account forced human review | YAML T2/T3 entries and `forced_human` chart tags add to mandatory account reviews in `matching_spec.json` |
| Mandatory rationale for material overrides | Above-threshold human confirms require non-empty rationale |
| Strategy-level no-auto-confirm | Fuzzy and multi-to-one matches escalate by default |
| LLM-source self-confirmation | Defense in depth: an LLM actor cannot confirm an LLM-source match |
| Period-close lock | Reopening a closed period requires two distinct humans (T3) |

## What the gate does NOT do

- It does not read your prompts. The LLM cannot persuade it.
- It does not make business judgments. The judgments live in `policy.yaml`,
  authored and reviewed by your finance team.
- Free-text YAML descriptions do not override structured controls.
- It does not silently rewrite history. The audit log's
  `BEFORE UPDATE`/`BEFORE DELETE` triggers refuse mutations.

## How it shows up in the UI

When the gate fires, the UI surfaces:

1. The action that was attempted (e.g. "Confirm match `MATCH-2026-04-0042`")
2. The actor who attempted it (e.g. `llm:session-abc123`)
3. The rule that fired (e.g. "All matches above $10,000 USD
   require human review per `policy.yaml#/materiality_threshold_usd`")
4. The available next step (e.g. "Approve as a different actor", "Reject
   with rationale", "Flag as exception")

## Where to go next

- [What we automate](what-we-automate.md) — the four-tier model that drives
  the gate's routing decisions
- [State machines](state-machines.md) — what happens when two people click
  Approve at the same time
- [Audit trail](audit-trail.md) — what gets recorded and why
- [Segregation of duties](segregation-of-duties.md) — the SoD story in detail
