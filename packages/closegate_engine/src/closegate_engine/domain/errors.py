"""Domain error types."""

from __future__ import annotations


class ReconError(Exception):
    """Base for all engine errors."""


class PolicyViolation(ReconError):
    """A policy gate rejected an action."""

    def __init__(self, reason: str, rule_text: str = "", rule_source: str = ""):
        self.reason = reason
        self.rule_text = rule_text
        self.rule_source = rule_source
        super().__init__(f"{reason}: {rule_text}" if rule_text else reason)


class StateInvalid(PolicyViolation):
    pass


class SoDViolation(PolicyViolation):
    pass


class MaterialityBreach(PolicyViolation):
    pass


class MissingRationale(PolicyViolation):
    pass


class ActorSuspended(PolicyViolation):
    """The engine refused a state change because an actor is suspended (#81).

    ``actor_id`` is the suspended actor. It is the caller itself, or, when a
    human confirms a match, the actor that proposed it (``role="proposer"``).
    The ``POLICY_VIOLATION`` audit row is committed before this is raised;
    ``audit_id`` is its id.
    """

    def __init__(
        self,
        reason: str,
        rule_text: str = "",
        rule_source: str = "",
        *,
        actor_id: str = "",
        action: str = "",
        role: str = "actor",
        audit_id: int | None = None,
    ):
        super().__init__(reason, rule_text=rule_text, rule_source=rule_source)
        self.actor_id = actor_id
        self.action = action
        self.role = role
        self.audit_id = audit_id


class ActorControlError(ReconError):
    """An invalid suspend or resume request (wrong operator, wrong state, no reason)."""


class SpecDrift(ReconError):
    """matching_spec.json doesn't match the expected shape."""
