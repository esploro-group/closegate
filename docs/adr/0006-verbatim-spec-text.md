# ADR 0006 — Verbatim spec text in every enforcement decision

**Status**: Accepted (Phase 1)

## Context

When the policy gate denies an action, the audit log needs to record what
happened. Two options for the rationale:

- **Enum.** `{"reason": "MATERIALITY_OVER_THRESHOLD"}` — short, structured,
  machine-readable.
- **Verbatim spec text.** `{"reason": "MATERIALITY_OVER_THRESHOLD",
  "rule_text": "Auto-confirm is NEVER permitted for matches above
  $10,000…", "rule_source": "matching_spec.json#/constraint_hard_rules/0"}`
  — verbose, but human-readable and traceable.

## Decision

Both. Every enforcement decision carries an enum **and** the verbatim rule
text **and** a JSON-pointer-style source reference.

This applies to:

- MCP tool responses on policy violations and approval envelopes.
- Audit log `payload_json` for `POLICY_VIOLATION`, `APPROVAL_REQUIRED`,
  `MATCH_CONFIRMED` (with `override=true`), and `MATCH_REJECTED` rows.
- The system prompt for the LLM operator (`recon_operator.md` embeds the
  same verbatim text via `{INJECTED_AT_LOAD: ...}` placeholders).
- The Vue UI's approval modal and audit trail viewer.

## Consequences

### Positive

1. **SOX traceability.** An auditor inspecting `audit_events` doesn't see
   opaque enums; they see the literal sentence from the spec plus where
   to find it. "What rule blocked this confirmation?" is answered by the
   row, not by code archaeology.
2. **Drift fails loudly.** `engine/policy_clauses.py:build_policy_clauses()`
   constructs the enum-to-clause map at startup by scanning
   `matching_spec.constraint_hard_rules` for specific phrases. If the
   spec text changes in a way the parser doesn't recognize, startup
   raises. We don't silently enforce stale rules.
3. **Tests round-trip.** `tests/test_verbatim_text.py` confirms every
   PolicyClause's `rule_text` is byte-equal to the seed source it points
   at. A future spec edit can't drift unnoticed.
4. **The LLM gets useful refusal text.** When a tool returns a policy
   violation envelope, the LLM has the verbatim spec text in its
   message context — it can quote that text on refusal exactly per the
   operator skill's instructions.

### Negative

- **Audit rows are bigger.** Each blocked event carries ~200-400 bytes of
  rule text. We accept this; storage is cheap and audit completeness is
  the point.
- **Drift parser is fragile.** If the spec is rewritten substantially,
  `_extract_*` parsers in `config.py` may need updates. Mitigated by
  the loud failure mode — the engine refuses to start, so the failure
  is impossible to miss.

## The clause map's source pointers

| PolicyReason | Source |
|---|---|
| `MATERIALITY_OVER_THRESHOLD` | `matching_spec.json#/constraint_hard_rules/0` |
| `SOD_SAME_ACTOR` | `matching_spec.json#/constraint_hard_rules/1` |
| `ACCOUNT_FORCED_HUMAN` | `matching_spec.json#/constraint_hard_rules/3` |
| `STRATEGY_REQUIRES_HUMAN` (per match-type) | `matching_spec.json#/strategies/{N}/notes` |
| `LLM_PROPOSAL_REQUIRES_HUMAN` | `matching_spec.json#/override_policy` |
| `ENGINE_LLM_DISAGREE_HOLD` | `matching_spec.json#/override_policy` |
| `MISSING_RATIONALE` | `pe-brief.md#/required-hitl-controls/override-logging` |
| `STATE_INVALID` | `system` (not from the spec — internal invariant) |
| `ACTOR_SUSPENDED` | `system` (operator kill switch, #81 — internal invariant) |

The pointers are JSON Pointer (RFC 6901) shaped to make machine consumption
straightforward later (e.g. a "click rule_source to highlight in the spec
file" UI). Today the UI surfaces them as monospace chips next to the rule
text.
