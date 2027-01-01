---
title: Tool-gate map reference
description: Every key in a closegate tool-gate map (CLOSEGATE_TOOL_GATE_MAP) for POST /gate/tool-call — effects, amounts, accounts, per-tool limits, when conditions and rolling-window caps.
---

# Tool-gate map reference

<div class="answer-box" markdown>
**A tool-gate map tells the tool-call gate (`POST /gate/tool-call`) what each tool may do.** Each entry under `tools:` is a glob over the tool name with an `effect`. A `write` can have its own amount limit, conditions on any input field, and a cap on the total over a rolling window such as one day. A tool that matches no entry is denied.
</div>

The gate reads the map from `CLOSEGATE_TOOL_GATE_MAP`. Check one with
`closegate-engine toolgate check <map.yaml>`, which prints every rule and its limits. How a harness
asks the gate is in [Claude Code, Codex and other coding agents](../integrations/agent-harnesses.md#gate-other-mcp-tools-with-the-hook).

## An example

```yaml
tools:
  "broker__list_*":
    effect: read

  "broker__place_order":            # a list: the first rule that applies wins
    - effect: deny
      when:
        - {path: venue, op: in, value: [DARK1, DARK2]}
    - effect: write                 # large sells: lower limit
      amount: notional
      max_amount: 5000
      when:
        - {path: side, op: eq, value: sell}
        - {path: quantity, op: gt, value: 1000}
    - effect: write                 # everything else
      amount: notional
      max_amount: 50000

  "broker__wire":
    effect: write
    amount: amount
    max_amount: 100000
    window: {sum: amount, per: [counterparty], period: P1D, max: 250000}

  "broker__*":
    effect: deny
```

## How a rule is chosen

Keys are `fnmatch` globs over the tool name as the caller reports it (for an MCP tool in Claude
Code, `mcp__<server>__<tool>`). The gate goes through the entries in file order and uses the first
rule that applies:

- A glob maps to one rule (a mapping) or to a list of rules, tried in order.
- A rule with `when` conditions applies only if every condition holds; otherwise the gate tries the
  next rule.
- If no rule applies, the call is denied with reason `UNMAPPED_TOOL`.

Field paths are dotted (`order.side`); `name[]` walks a list (`lines[].account`).

## Keys

| Key | Value | Meaning |
|---|---|---|
| `effect` | `read`, `write` or `deny` | Required. `read` allows the call, `deny` denies it, `write` applies the checks below. |
| `amount` | field path | The amount, summed over all values at the path. A `write` whose amount cannot be read is denied (`AMOUNT_UNREADABLE`). |
| `accounts` | list of field paths | Any value in the policy's always-human accounts needs a human (`ACCOUNT_FORCED_HUMAN`). |
| `require_approval` | `true` / `false` | `true`: every call needs a human (`MAP_REQUIRES_APPROVAL`). |
| `max_amount` | number | This rule's own limit. It replaces the policy's materiality threshold for this rule: an amount above it needs a human (`MAP_AMOUNT_OVER_LIMIT`). Needs `effect: write` and `amount`. |
| `when` | list of `{path, op, value}` | Conditions on any input field. The rule applies only when all of them hold. Any effect. |
| `window` | `{sum, per, period, max}` | A cap on the total over a rolling window. Needs `effect: write`. |
| `bind` | list of field paths | An approval for this rule covers only these input paths (plus the actor, the tool name and the recorded top-level key set), so a retry may change any other field. An empty list is rejected when the map loads. |
| `approval_ttl` | ISO 8601 duration | How long this rule's approvals stay usable, replacing the default 24 hours. Recorded on the approval; later map changes affect only new approvals. |

Write numbers as plain YAML numbers or as quoted strings (`"50000.00"`); the gate reads them as
exact decimals.

### Checks on a write, in order

1. Always-human `accounts`.
2. `amount` against `max_amount`, or against the policy's materiality threshold when the rule has
   no `max_amount`. The comparison uses the absolute value, in the policy's reporting currency; no
   FX is applied.
3. `require_approval`.
4. `window`.

The first check that needs a human holds the call and answers with that check's rule text and
source (for example `tool-gate.yaml#/tools/broker__place_order/1/max_amount`). A call that passes
all four is allowed.

### `when` conditions

```yaml
when:
  - {path: side, op: eq, value: sell}
  - {path: quantity, op: gt, value: 1000}
  - {path: venue, op: in, value: [XNAS, XNYS]}
```

| `op` | Holds when the field |
|---|---|
| `eq`, `ne` | equals / does not equal `value` |
| `gt`, `gte`, `lt`, `lte` | is a number greater than / at least / less than / at most `value` |
| `in` | equals one of the values in the list |

- A number compares as a number, so `"1,000"` and `1000.00` both equal `1000`. A string compares
  as text, and `true` / `false` only match a JSON boolean.
- If the path gives several values (`lines[].account`), every one must satisfy the condition.
- **A condition whose field cannot be read denies the call** (`CONDITION_UNREADABLE`): the field is
  missing, is an object, a list or null, or is not a number where the condition needs one. The gate
  does not guess which rule was meant.

### `window`

```yaml
window:
  sum: amount               # field path summed for each call
  per: [counterparty]       # optional: a separate total for each value
  period: P1D               # rolling period
  max: 250000               # the most the window may hold
```

The gate adds up `sum` over the calls it already allowed for this rule in the last `period`
(rolling, ending now), adds this call, and holds the call for a human if the total would be above
`max` (`WINDOW_OVER_LIMIT`). A total of exactly `max` is allowed. This catches one large action
split into many small calls that each pass a per-call check.

- **The total comes from the audit log.** The gate sums the `TOOL_CALL_ALLOWED` rows in
  `audit_events`, so it survives restarts and nothing in a tool call can reset it. A call allowed
  after a human approved it counts too; held and denied calls do not.
- Each call counts at its size: a call's sum is taken as an absolute value, so negative amounts
  cannot net the total down.
- Only calls that the current map sends to this same rule count, so in a list of rules each rule
  keeps its own total. The window covers every tool the rule's glob matches and every caller.
- With `per`, calls are grouped by the values at those paths, for example a total per counterparty.
- `period` is an ISO 8601 duration in weeks, days, hours, minutes or seconds: `P1D`, `P7D`, `PT4H`,
  `PT30M`. Months and years are not accepted.
- A call whose `sum` or `per` field cannot be read is denied (`WINDOW_UNREADABLE`).
- Time is the gate's clock (`decided_at` in each audit row's payload), not the caller's.

A held window call is approved like any other held call (`closegate-engine toolgate approve`); the
agent then retries the identical call.

### `bind` and `approval_ttl`

```yaml
"broker__place_order":
  effect: write
  amount: notional
  require_approval: true
  bind: [symbol, side, quantity]
  approval_ttl: PT5M
```

By default an approval binds the whole tool input: the agent retries the identical call, and any
change — including a fresh client id or nonce the API requires — makes it a new call that needs a
new approval. `bind` narrows what the approval covers:

- The approval covers the actor, the tool name and the values at the `bind` paths. A retry that
  changes only fields outside the list uses the existing approval; one that changes a bound field
  needs a new approval. A bound field that is missing on the retry does not match either.
- **The set of top-level input keys is recorded when the request opens.** A retry carrying a
  top-level key that was not there then does not match, even if the new key is unbound — so a
  field added to the tool later (say `destination_account`) cannot ride on an old approval. A
  retry that drops an unbound field still matches.
- `bind: []` is rejected when the map loads: binding nothing but the actor and the tool name
  would be an approval window, not an approval.

`approval_ttl` is an ISO 8601 duration in the same subset as a `window` period (`PT5M`, `P1D`;
no months or years). It replaces the default 24-hour lifetime for this rule's approvals. The TTL
is fixed when the approval is made and recorded on it, together with the `bind` list and the key
set, so the audit row shows exactly what the approval covered; expiry is checked against that
recorded TTL, and changing `approval_ttl` in the map affects only approvals made afterwards. An
approval past its TTL is not used: the retry opens a new request, and the decision's audit row
records `approval_status: expired` with the time the earlier approval expired.

## Reason codes

| Reason | Decision | From |
|---|---|---|
| `READ_ONLY_TOOL` | allow | `effect: read` |
| `WITHIN_POLICY` | allow | a `write` that passed every check |
| `APPROVED_BY_HUMAN` | allow | an identical call a human approved (used once) |
| `MAP_DENIES_TOOL` | deny | `effect: deny` |
| `UNMAPPED_TOOL` | deny | no rule applies |
| `AMOUNT_UNREADABLE` | deny | `amount` cannot be read |
| `CONDITION_UNREADABLE` | deny | a `when` field cannot be read |
| `WINDOW_UNREADABLE` | deny | a `window` field cannot be read |
| `REJECTED_BY_HUMAN` | deny | an identical call a human rejected |
| `ACCOUNT_FORCED_HUMAN` | hold | `accounts` |
| `MATERIALITY_OVER_THRESHOLD` | hold | `amount` above the policy threshold |
| `MAP_AMOUNT_OVER_LIMIT` | hold | `amount` above `max_amount` |
| `MAP_REQUIRES_APPROVAL` | hold | `require_approval: true` |
| `WINDOW_OVER_LIMIT` | hold | `window` |

The gate also denies callers it does not accept (`ACTOR_NOT_ALLOWED`), suspended actors
(`ACTOR_SUSPENDED`) and every call when no map is configured (`NO_TOOL_GATE_MAP`).
