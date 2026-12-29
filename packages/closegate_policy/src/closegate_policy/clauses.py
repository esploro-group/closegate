"""Verbatim PolicyReason → {rule_text, rule_source} map.

The headline contribution. For every blocked or routed gate decision the
engine emits, the response carries the **exact rule text** from policy.yaml
(or the legacy matching_spec.json) plus a JSON-pointer style source
reference. This is the artifact your external auditor reads on every
`POLICY_VIOLATION` audit row.

Sources are one of:

- ``matching_spec.json#/constraint_hard_rules/{N}`` — the hard rules
- ``matching_spec.json#/strategies/{N}/notes`` — per-strategy "requires human" notes
- ``matching_spec.json#/strategies/{N}/auto_confirm`` — when notes are absent
- ``matching_spec.json#/override_policy`` — LLM/engine disagreement, LLM proposals
- ``pe-brief.md#/required-hitl-controls/override-logging`` — rationale required
- ``system`` — system-level invariants (state validity)

This module is pure data + structural-typed parsers. It accepts any object
that quacks like a ``MatchingSpec`` (see `_SpecLike` below) so it can live in
`closegate_policy` without a back-dep on `closegate_engine`.
"""

from __future__ import annotations

from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Reasons + clause shape
# ---------------------------------------------------------------------------


class PolicyReason(str, Enum):
    """All possible policy decisions emitted by the gate."""

    STATE_INVALID = "STATE_INVALID"
    SOD_SAME_ACTOR = "SOD_SAME_ACTOR"
    MATERIALITY_OVER_THRESHOLD = "MATERIALITY_OVER_THRESHOLD"
    ACCOUNT_FORCED_HUMAN = "ACCOUNT_FORCED_HUMAN"
    ENTITY_UNRESOLVED = "ENTITY_UNRESOLVED"
    STRATEGY_REQUIRES_HUMAN = "STRATEGY_REQUIRES_HUMAN"
    LLM_PROPOSAL_REQUIRES_HUMAN = "LLM_PROPOSAL_REQUIRES_HUMAN"
    ENGINE_LLM_DISAGREE_HOLD = "ENGINE_LLM_DISAGREE_HOLD"
    MISSING_RATIONALE = "MISSING_RATIONALE"
    ACTOR_SUSPENDED = "ACTOR_SUSPENDED"
    ACCESS_REVIEW_LAPSED = "ACCESS_REVIEW_LAPSED"


class PolicyClause(BaseModel):
    """A single policy reason carrying its verbatim rule text and source pointer."""

    reason: PolicyReason
    rule_text: str
    rule_source: str

    def to_payload(self) -> dict:
        return {
            "reason": self.reason.value,
            "rule_text": self.rule_text,
            "rule_source": self.rule_source,
        }


# ---------------------------------------------------------------------------
# Structural-typed spec shapes — keeps clauses package free of closegate_engine
# ---------------------------------------------------------------------------


@runtime_checkable
class _StrategyLike(Protocol):
    """Anything with a `name`, optional `notes`, and a `description`."""

    name: str
    description: str
    notes: str | None


@runtime_checkable
class _SpecLike(Protocol):
    """Anything that quacks like MatchingSpec — used by the gate at boundary."""

    constraint_hard_rules: list[str]
    override_policy: str
    strategies: list[_StrategyLike]


# ---------------------------------------------------------------------------
# Verbatim text constants from the PE brief
# ---------------------------------------------------------------------------

# Override-logging rationale-required text. Lives in this module because it's
# pulled from the practical-exercise brief rather than the matching_spec.json.
# If your team renames the source, update both the text and the source pointer.
_PDF_OVERRIDE_LOGGING = (
    "Override logging: when a human overrides the system's recommendation "
    "(confirms a flagged exception, rejects a proposed match), the rationale "
    "must be captured in the audit trail"
)
_PDF_OVERRIDE_LOGGING_SOURCE = "pe-brief.md#/required-hitl-controls/override-logging"


# ---------------------------------------------------------------------------
# Parsers + builder
# ---------------------------------------------------------------------------


def _find_rule_index(rules: list[str], needle: str) -> int:
    """Return the index of the first constraint rule containing `needle`.

    Raises if no rule matches — drift in the policy file fails loudly at
    startup rather than silently disabling a control.
    """
    for i, rule in enumerate(rules):
        if needle in rule:
            return i
    raise ValueError(
        f"policy drift: no constraint_hard_rule contains {needle!r}. "
        f"Update the rule text in policy.yaml / matching_spec.json or update "
        f"the parser in closegate_policy/clauses.py."
    )


def build_policy_clauses(spec: _SpecLike) -> dict[PolicyReason, PolicyClause]:
    """Construct the verbatim clause map from a spec.

    Called once at engine startup. The needle strings below are chosen to be
    distinctive enough that re-phrasing the rule text won't break parsing,
    while still ensuring the *intent* of each rule is present.
    """
    rules = spec.constraint_hard_rules
    materiality_idx = _find_rule_index(rules, "Auto-confirm is NEVER permitted")
    sod_idx = _find_rule_index(rules, "segregation of duties")
    account_idx = _find_rule_index(rules, "Customer Funds (Settlement)")
    return {
        **common_clauses(spec.override_policy, "matching_spec.json"),
        PolicyReason.MATERIALITY_OVER_THRESHOLD: PolicyClause(
            reason=PolicyReason.MATERIALITY_OVER_THRESHOLD,
            rule_text=rules[materiality_idx],
            rule_source=f"matching_spec.json#/constraint_hard_rules/{materiality_idx}",
        ),
        PolicyReason.SOD_SAME_ACTOR: PolicyClause(
            reason=PolicyReason.SOD_SAME_ACTOR,
            rule_text=rules[sod_idx],
            rule_source=f"matching_spec.json#/constraint_hard_rules/{sod_idx}",
        ),
        PolicyReason.ACCOUNT_FORCED_HUMAN: PolicyClause(
            reason=PolicyReason.ACCOUNT_FORCED_HUMAN,
            rule_text=rules[account_idx],
            rule_source=f"matching_spec.json#/constraint_hard_rules/{account_idx}",
        ),
    }


#: Clause for the operator kill switch (issue #81). A system invariant rather
#: than a policy-file rule: the engine refuses every state change by a
#: suspended actor, and every confirmation of work a suspended actor proposed,
#: whatever ``policy.yaml`` says. Enforced in ``closegate_engine.engine.actor_control``.
ACTOR_SUSPENDED_CLAUSE = PolicyClause(
    reason=PolicyReason.ACTOR_SUSPENDED,
    rule_text=(
        "An operator has suspended this actor. The engine refuses every state change "
        "by a suspended actor, and every confirmation of work it proposed, until a "
        "different human actor resumes it."
    ),
    rule_source="system",
)

#: Clause for periodic access reviews (issue #80). Only applies when the
#: deployment sets ``CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT=refuse``. Enforced in
#: ``closegate_engine.engine.access_review``.
ACCESS_REVIEW_LAPSED_CLAUSE = PolicyClause(
    reason=PolicyReason.ACCESS_REVIEW_LAPSED,
    rule_text=(
        "Access reviews are enforced. The engine refuses every state change by an "
        "actor whose access was not attested within the review interval, or whose "
        "last review revoked it, until a different human attests to keep it."
    ),
    rule_source="system",
)


def common_clauses(
    override_policy: str, source: str, *, override_source: str | None = None
) -> dict[PolicyReason, PolicyClause]:
    """Clauses shared by structured policies and legacy matching specs."""
    return {
        PolicyReason.ENTITY_UNRESOLVED: PolicyClause(
            reason=PolicyReason.ENTITY_UNRESOLVED,
            rule_text="Entity overrides require human review when ownership is unresolved.",
            rule_source=f"{source}#/entity_materiality_overrides",
        ),
        PolicyReason.STATE_INVALID: PolicyClause(
            reason=PolicyReason.STATE_INVALID,
            rule_text="State machine refused the requested transition.",
            rule_source="system",
        ),
        # Fallback when the caller has no match_type — strategy_clause() below
        # supplies the per-type verbatim text dynamically.
        PolicyReason.STRATEGY_REQUIRES_HUMAN: PolicyClause(
            reason=PolicyReason.STRATEGY_REQUIRES_HUMAN,
            rule_text=override_policy,
            rule_source=f"{override_source or source}#/override_policy",
        ),
        PolicyReason.LLM_PROPOSAL_REQUIRES_HUMAN: PolicyClause(
            reason=PolicyReason.LLM_PROPOSAL_REQUIRES_HUMAN,
            rule_text=override_policy,
            rule_source=f"{override_source or source}#/override_policy",
        ),
        PolicyReason.ENGINE_LLM_DISAGREE_HOLD: PolicyClause(
            reason=PolicyReason.ENGINE_LLM_DISAGREE_HOLD,
            rule_text=override_policy,
            rule_source=f"{override_source or source}#/override_policy",
        ),
        PolicyReason.MISSING_RATIONALE: PolicyClause(
            reason=PolicyReason.MISSING_RATIONALE,
            rule_text=_PDF_OVERRIDE_LOGGING,
            rule_source=_PDF_OVERRIDE_LOGGING_SOURCE,
        ),
        PolicyReason.ACTOR_SUSPENDED: ACTOR_SUSPENDED_CLAUSE,
        PolicyReason.ACCESS_REVIEW_LAPSED: ACCESS_REVIEW_LAPSED_CLAUSE,
    }


def strategy_clause(spec: _SpecLike, match_type_value: str) -> PolicyClause:
    """Verbatim clause for a strategy that requires human review.

    `match_type_value` is the strategy's name string ("fuzzy_match",
    "multi_to_one", etc.) — passing the raw string keeps this module
    decoupled from any specific MatchType enum.
    """
    for idx, strategy in enumerate(spec.strategies):
        if strategy.name == match_type_value:
            text = strategy.notes or strategy.description
            return PolicyClause(
                reason=PolicyReason.STRATEGY_REQUIRES_HUMAN,
                rule_text=text,
                rule_source=f"matching_spec.json#/strategies/{idx}/notes",
            )
    raise ValueError(f"policy drift: no strategy named {match_type_value!r}")
