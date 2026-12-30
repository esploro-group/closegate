"""The single policy chokepoint — engine adapter over closegate_policy.gate.

The decision matrix and verbatim rule emission live in
:func:`closegate_policy.gate.evaluate`. This module is the engine-side
adapter that:

1. Adapts ``MatchingSpec`` into a :class:`closegate_policy.gate.PolicyConfig`
   at construction time
2. Adapts the engine's Pydantic ``Match`` + ``Actor`` into the duck-typed
   :class:`MatchContext` + :class:`ActorContext` at gate-call time
3. Delegates to :func:`closegate_policy.gate.evaluate`

The public API of this module — ``Policy``, ``Action``, ``Allow``,
``Deny``, ``RequireHumanApproval``, ``Decision`` — is unchanged. Existing
service code, MCP tools, and tests continue to use it without changes.

Workflow packages (M3 AP 3-way match, M4 AR cash app) bypass this
adapter and call :func:`closegate_policy.gate.evaluate` directly.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from closegate_policy.clauses import (
    PolicyClause,
    PolicyReason,
    build_policy_clauses,
    common_clauses,
)
from closegate_policy.gate import (
    Action,
    ActorContext,
    Allow,
    Decision,
    Deny,
    MatchContext,
    PolicyConfig,
    RequireHumanApproval,
    evaluate,
)

from closegate_engine.config import MatchingSpec
from closegate_engine.domain.models import Actor, ActorKind, Match, MatchType
from closegate_engine.engine.policy_clauses import strategy_clause

__all__ = [
    "Action",
    "Allow",
    "Decision",
    "Deny",
    "Policy",
    "RequireHumanApproval",
]


def _pointer_key(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


class Policy:
    """Engine-side gate adapter. Constructed once at startup; stateless after."""

    def __init__(self, spec: MatchingSpec):
        self.spec = spec
        self.cap = spec.materiality_threshold_usd
        self.always_human_accounts = set(spec.always_human_accounts)
        self.no_auto_confirm_types: set[str] = {
            s.name for s in spec.strategies if not s.auto_confirm
        }
        self.loaded = spec._policy
        self.overrides: dict[str, Decimal] = {}
        if self.loaded:
            policy = self.loaded.policy
            self._rule_path = self.loaded.path.as_posix()
            self.overrides = policy.entity_materiality_overrides
            # ExactMatcher runs even without a spec entry. Require explicit eligibility.
            sources = {
                s.name: f"matching_spec.json#/strategies/{i}/auto_confirm"
                for i, s in enumerate(spec.strategies)
            }
            for i, strategy in enumerate(policy.strategies):
                sources[strategy.name] = f"{self._rule_path}#/strategies/{i}/auto_confirm"
                if not strategy.auto_confirm:
                    self.no_auto_confirm_types.add(strategy.name)
            if "exact_match" not in sources:
                self.no_auto_confirm_types.add("exact_match")
            self.clauses = common_clauses(
                spec.override_policy,
                self._rule_path,
                override_source=(
                    None if "override_policy" in policy.model_fields_set else "matching_spec.json"
                ),
            )
            self.clauses[PolicyReason.SOD_SAME_ACTOR] = PolicyClause(
                reason=PolicyReason.SOD_SAME_ACTOR,
                rule_text="The actor that proposed a match cannot also confirm it.",
                rule_source="system",
            )
            self._strategy_clauses_by_match_type = {}
            for name in self.no_auto_confirm_types:
                self._strategy_clauses_by_match_type[name] = PolicyClause(
                    reason=PolicyReason.STRATEGY_REQUIRES_HUMAN,
                    rule_text=f"{name}: auto_confirm=false",
                    rule_source=sources.get(name, "system"),
                )
        else:
            self.clauses = build_policy_clauses(spec)
            self._strategy_clauses_by_match_type = {
                mt.value: strategy_clause(spec, mt)
                for mt in MatchType
                if mt.value in self.no_auto_confirm_types
            }
        self._strictest_cap = min([self.cap, *self.overrides.values()])
        self._config = PolicyConfig(
            materiality_threshold_usd=self.cap,
            entity_materiality_overrides=self.overrides,
            always_human_accounts=frozenset(self.always_human_accounts),
            no_auto_confirm_match_types=frozenset(self.no_auto_confirm_types),
            clauses=self.clauses,
            strategy_clauses_by_match_type=self._strategy_clauses_by_match_type,
        )

    def _entity(self, match: Match) -> str | None:
        if not self.loaded or not self.overrides:
            return match.entity_id
        owner = self.loaded.gl_entities.get(match.gl_entry_id)
        if owner and match.entity_id is not None and owner != match.entity_id:
            return None
        entity = match.entity_id if match.entity_id is not None else owner
        return entity if entity in self.loaded.known_entities else None

    def threshold(self, match: Match) -> Decimal:
        entity = self._entity(match)
        if self.overrides and entity is None:
            # A human must meet the strictest possible rationale requirement.
            return self._strictest_cap
        return self.overrides.get(entity, self.cap) if entity is not None else self.cap

    def audit_payload(self, match: Match, **fields) -> dict:
        return {
            **fields,
            "policy_source": str(self.loaded.path) if self.loaded else "matching_spec.json",
            "policy_sha256": self.loaded.sha256 if self.loaded else self.spec._spec_sha256,
            "entity_id": self._entity(match),
            "materiality_threshold_usd": str(self.threshold(match)),
        }

    def _match_config(self, match: Match, accounts: set[str]) -> PolicyConfig:
        """Cite the structured control that applies without mutating shared clauses."""
        if not self.loaded:
            return self._config
        clauses = self.clauses.copy()
        entity = self._entity(match)
        threshold = self.threshold(match)
        field = "materiality_threshold_usd"
        if entity is not None and entity in self.overrides:
            field = f"entity_materiality_overrides/{_pointer_key(entity)}"
        clauses[PolicyReason.MATERIALITY_OVER_THRESHOLD] = PolicyClause(
            reason=PolicyReason.MATERIALITY_OVER_THRESHOLD,
            rule_text=f"Engine confirm above ${threshold:,f} requires human review.",
            rule_source=f"{self._rule_path}#/{field}",
        )
        sensitive = accounts & self.always_human_accounts
        if sensitive:
            code = min(sensitive)
            tag = self.loaded.policy.account_sensitivity.get(code)
            text = f"Account {code} requires human review."
            if tag:
                key = _pointer_key(code)
                source = f"{self._rule_path}#/account_sensitivity/{key}/tier_override"
                text = tag.reason or text
            elif code in self.loaded.chart_accounts:
                source = f"chart_of_accounts.json#/{self.loaded.chart_accounts[code]}/sensitivity"
            else:
                index, text = self.spec._legacy_sensitive[code]
                source = f"matching_spec.json#/constraint_hard_rules/{index}"
            clauses[PolicyReason.ACCOUNT_FORCED_HUMAN] = PolicyClause(
                reason=PolicyReason.ACCOUNT_FORCED_HUMAN,
                rule_text=text,
                rule_source=source,
            )
        return replace(self._config, clauses=clauses, materiality_threshold_usd=threshold)

    def gate(
        self,
        action: Action,
        match: Match,
        actor: Actor,
        match_account_codes: set[str],
        rationale: str | None = None,
    ) -> Decision:
        """Preserve gate denials and require review for unresolved ownership."""
        entity = self._entity(match)
        config = self._match_config(match, match_account_codes)
        unresolved = bool(self.overrides) and entity is None
        decision = evaluate(
            action=action,
            match=MatchContext(
                match_id=match.id,
                entity_id=entity,
                state=match.state.value,
                proposed_by=match.proposed_by,
                source=match.source.value,
                match_type=match.match_type.value,
                amount_usd=match.amount_usd,
            ),
            actor=ActorContext(
                id=actor.id,
                kind=actor.kind.value,
            ),
            match_account_codes=frozenset(match_account_codes),
            rationale=rationale,
            config=config,
        )
        if (
            unresolved
            and action == Action.CONFIRM
            and actor.kind != ActorKind.HUMAN
            and not isinstance(decision, Deny)
        ):
            return RequireHumanApproval(self.clauses[PolicyReason.ENTITY_UNRESOLVED])
        return decision
