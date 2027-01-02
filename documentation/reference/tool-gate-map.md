---
title: Tool-gate map reference
description: Every key in a closegate tool-gate map (CLOSEGATE_TOOL_GATE_MAP) for POST /gate/tool-call — effects, amounts, per-entity thresholds, currency conversion, accounts, per-tool limits, when conditions, rolling-window caps and audit-log redaction.
---

# Tool-gate map reference

<div class="answer-box" markdown>
**A tool-gate map tells the tool-call gate (`POST /gate/tool-call`) what each tool may do.** Each entry under `tools:` is a glob over the tool name with an `effect`. A `write` can have its own amount limit, an entity whose own threshold applies, a currency converted to the reporting currency, conditions on any input field, and a cap on the total over a rolling window such as one day. A tool that matches no entry is denied.
</div>

The gate reads the map from `CLOSEGATE_TOOL_GATE_MAP`. Check one with
`closegate-engine toolgate check <map.yaml>`, which prints every rule and its limits. How a harness
asks the gate is in [Claude Code, Codex and other coding agents](../integrations/agent-harnesses.md#gate-other-mcp-tools-with-the-hook).

## An example

```yaml
redact_patterns: [email, iban]   # map-wide default for stored tool inputs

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
    redact: [$.iban, $.counterparty.email]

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

Field paths are dotted (`order.side`); `name[]` walks a list (`lines[].account`). Redaction paths
may also start with `$.` (`$.counterparty.email`).

## Keys

Top-level keys: `tools` (required) and `redact_patterns` (optional, see below).

| Key | Value | Meaning |
|---|---|---|
| `effect` | `read`, `write` or `deny` | Required. `read` allows the call, `deny` denies it, `write` applies the checks below. |
| `amount` | field path | The amount, summed over all values at the path. A `write` whose amount cannot be read is denied (`AMOUNT_UNREADABLE`). |
| `accounts` | list of field paths | Any value in the policy's always-human accounts needs a human (`ACCOUNT_FORCED_HUMAN`). |
| `require_approval` | `true` / `false` | `true`: every call needs a human (`MAP_REQUIRES_APPROVAL`). |
| `max_amount` | number | This rule's own limit. It replaces the policy's materiality threshold for this rule: an amount above it needs a human (`MAP_AMOUNT_OVER_LIMIT`). Needs `effect: write` and `amount`. |
| `entity` | field path | The entity the call is for. Its threshold from `policy.yaml` (`entity_materiality_overrides`) replaces the global one for this rule. Needs `effect: write` and `amount`. An unreadable value is denied (`ENTITY_UNREADABLE`). |
| `currency` | field path | The amount's currency code (for example `EUR`). The summed amount is converted to the reporting currency (USD) before the comparison with `max_amount` or the threshold. Needs `effect: write` and `amount`; cannot be combined with `window`. An unreadable or mixed value is denied (`CURRENCY_UNREADABLE`), and a currency with no usable rate is denied (`CURRENCY_UNKNOWN`). |
| `value_date` | field path | Optional ISO date (`YYYY-MM-DD`) naming the payment's value date. Needs `effect: write` and `currency`. Both this date's rate and the decision date's rate are applied and the larger USD amount is compared with the threshold, so a caller cannot pick a favourable historical rate. An unreadable, ambiguous or future date is denied (`VALUE_DATE_UNREADABLE`, `VALUE_DATE_FUTURE`). |
| `when` | list of `{path, op, value}` | Conditions on any input field. The rule applies only when all of them hold. Any effect. |
| `window` | `{sum, per, period, max}` | A cap on the total over a rolling window. Needs `effect: write`. |
| `redact` | field path or list of field paths | Replace the values at these paths with `[redacted:<path>]` before `tool_input` is written to the audit log. Any effect. |

Write numbers as plain YAML numbers or as quoted strings (`"50000.00"`); the gate reads them as
exact decimals.

### Checks on a write, in order

1. Always-human `accounts`.
2. `amount` against `max_amount`, or against the materiality threshold when the rule has no
   `max_amount`. The comparison uses the absolute value. With `currency:`, the amount is first
   converted to the reporting currency (USD) with the configured FX adapter at `value_date`
   (or the decision date when `value_date:` is absent; see
   [Entity thresholds and currency](#entity-thresholds-and-currency)); without it the amount is
   taken as already in the reporting currency and no FX is applied. With `entity:`, the threshold
   is that entity's own threshold from `policy.yaml` when it has one.
3. `require_approval`.
4. `window`.

The first check that needs a human holds the call and answers with that check's rule text and
source (for example `tool-gate.yaml#/tools/broker__place_order/1/max_amount`). A call that passes
all four is allowed.

### Entity thresholds and currency

```yaml
tools:
  "erp__pay_invoice":
    effect: write
    amount: amount            # e.g. 1200
    currency: currency        # e.g. EUR: converted to USD before the comparison
    value_date: value_date    # optional, e.g. 2027-01-02 (YYYY-MM-DD)
    entity: entity            # e.g. uk: uses policy.yaml's entity_materiality_overrides.uk
```

- **`entity`** resolves against the policy's `entity_materiality_overrides`. An entity with an
  override uses that threshold; a known entity without one uses the global
  `materiality_threshold_usd`; an entity the policy does not know, when per-entity thresholds
  exist at all, uses the strictest threshold (the lowest of the global one and the overrides), so
  a typo in the entity cannot buy a higher limit. The hold attributes the threshold it used (for
  example `policy/policy.yaml#/entity_materiality_overrides/uk`). `max_amount` still replaces the
  policy threshold, entity or not.
- **`currency`** converts the summed `amount` to USD with the same FX adapter and settings as the
  reconciliation path (`CLOSEGATE_FX_ADAPTER`, the `fixed` table with `fx_rates:`). A missing
  pair, a stale or future quote, a bad rate or a currency the adapter cannot convert denies the
  call (`CURRENCY_UNKNOWN`) rather than assuming parity. `USD` needs no rate (recorded with rate
  `1` and source `identity`). Values are normalised to upper case; if the path yields several
  values they must all be the same currency.
- **`value_date`** (optional) names an ISO date (`YYYY-MM-DD`) in the tool input, for example the
  date a payment is dated for. Because the caller chooses it, the gate converts at **both** the
  value date's rate and the decision date's rate and compares the **larger** USD amount with
  `max_amount` or the threshold (ties go to `decision_date`). A favourable historical rate can
  therefore never lower the amount below the threshold. Without `value_date:`, only the decision
  date's rate is used. A missing, non-ISO, disagreeing or future value date denies the call
  (`VALUE_DATE_UNREADABLE`, `VALUE_DATE_FUTURE`).
- **Conversion record:** when a rule has `currency:`, the decision returned by the gate and its
  `audit_events` row carry `currency_conversion` with `currency`, original `amount`, `usd_amount`,
  `rate`, `as_of` (the quote's date), `source` (the FX adapter's name) and `date_source`
  (`value_date` or `decision_date`, naming the conversion used for the comparison), so an auditor
  can recompute the figure the gate compared. When both dates are converted, an extra
  `conversions` map records each date's `usd_amount`, `rate`, `as_of`, `source` and `date_source`.
  Rules without `currency:` add no such key.
- Without `entity:` or `currency:` the rule behaves exactly as before: the policy threshold and
  the amount as given, byte for byte.
- A rule with `currency:` **cannot** also set `window`: the rolling total is summed from stored
  amounts in their own units and is not converted, and mixing the two silently would let a
  weaker currency walk through the cap. `load_map` refuses the combination.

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

## Redaction in the audit log

`audit_events` is append-only, so everything written into a `TOOL_CALL_*` payload stays there. A
rule's `redact` paths and the map-wide `redact_patterns` default replace sensitive values in the
stored `tool_input` with a marker naming why it was redacted: `[redacted:<path>]` (without a
leading `$.`) for a listed path and `[redacted:email]` / `[redacted:iban]` for a built-in pattern
match. **The marker never
contains a hash of the value** — a truncated, unsalted sha256 of a card number, account number or
date of birth can be brute-forced. If a reviewer needs to distinguish two redacted values, that
would require an HMAC with a deployment key, which is not part of this feature.

- `redact` takes field paths such as `$.iban`, `$.counterparty.email` or `lines[].account`; every
  value found at the path is replaced, whatever its type. Both `redact` and `redact_patterns`
  apply to every decision (allow, deny and held), and a `TOOL_CALL_APPROVAL_REQUIRED` row carries
  the redacted form too.
- `redact_patterns` accepts `email` and `iban` (built-in regexes). A string field is replaced when
  the whole value matches a pattern; listed paths are redacted first, then patterns catch values
  nobody thought to list.
- **Fields the gate decides on cannot be redacted in this version.** A `redact` path must not
  overlap the rule's own `amount`, `entity`, `currency`, `value_date`, `accounts`, `when`, `window.sum` or
  `window.per` paths, nor
  those of any rule whose glob can select the same tools, since selection runs across them. The
  check is deliberately conservative: only two different literal patterns are treated as
  disjoint, so a `redact` on `pay_*` is also checked against a rule on `*_out`, since both can
  select `pay_out`. `load_map` (and `toolgate check`) refuses such a map with a `ToolGateError`. `redact_patterns`
  skip those paths for the rule that applies, so a pattern never hides a field that selection or
  the audit-log rolling-window recount reads (a per-IBAN window keeps counting even with
  `redact_patterns: [iban]`). Redacting a field the gate decides on would need a keyed group value
  such as an HMAC with a deployment key, which is a separate decision.
- **Approvals still bind the full arguments.** `fingerprint` is computed over the unredacted tool
  input, so changing a redacted field still produces a different fingerprint and a held call will
  not be released for the changed payload. `closegate-engine toolgate pending` shows the redacted
  `tool_input` alongside the fingerprint; an approver who needs the raw value must get it from the
  system of record, not from closegate.
- **Redaction is not retroactive.** Rows already in `audit_events` are unchanged. A map with no
  `redact` or `redact_patterns` stores `tool_input` exactly as today, byte for byte.
- If a rule also uses `bind` (#114), the extra approval-contract fields recorded on the request
  are path names, key names and a TTL — never the bound values themselves — so redaction covers
  what is written to the audit log.

## Reason codes

| Reason | Decision | From |
|---|---|---|
| `READ_ONLY_TOOL` | allow | `effect: read` |
| `WITHIN_POLICY` | allow | a `write` that passed every check |
| `APPROVED_BY_HUMAN` | allow | an identical call a human approved (used once) |
| `MAP_DENIES_TOOL` | deny | `effect: deny` |
| `UNMAPPED_TOOL` | deny | no rule applies |
| `AMOUNT_UNREADABLE` | deny | `amount` cannot be read |
| `ENTITY_UNREADABLE` | deny | `entity` cannot be read, or its values disagree |
| `CURRENCY_UNREADABLE` | deny | `currency` cannot be read, or its values disagree |
| `CURRENCY_UNKNOWN` | deny | no usable FX rate to USD for `currency` |
| `VALUE_DATE_UNREADABLE` | deny | `value_date` cannot be read, is not ISO, or its values disagree |
| `VALUE_DATE_FUTURE` | deny | `value_date` is after the decision date |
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
