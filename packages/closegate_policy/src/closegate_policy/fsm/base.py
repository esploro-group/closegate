"""Base classes for declarative finite state machines.

A StateMachine is constructed from a set of states, a set of transitions, and
an optional list of invariants. Each transition carries a Tier so the gate
knows how to route it (auto, HITL, dual-HITL).

Why declarative: every closegate FSM has the same need — gate every transition,
enforce SoD, append an audit event. Hand-coded state-machine tangles in
service.py made this hard to verify; the declarative form lets us
property-test invariants once (no terminal state has outgoing transitions, no
two transitions from the same source have identical names) and reuse
the verifier across every FSM.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from closegate_policy.tiers import Tier


class TransitionError(ValueError):
    """The requested transition is not valid for the current state."""


class InvariantViolation(ValueError):
    """An FSM invariant was violated (e.g. terminal-to-terminal transition)."""


@dataclass(frozen=True)
class Transition:
    """One declared transition.

    `from_state` and `to_state` are state names (strings). `name` is a
    short verb describing the transition (e.g. "approve", "reject", "expire"),
    used for both audit-event naming and tier routing.

    Flags:
      - `requires_distinct_actor`: caller-actor must differ from the
        actor recorded on the source-state record (SoD).
      - `requires_distinct_human`: like above but the second actor must
        be a human (used for T3 dual-approval).
      - `requires_distinct_originator`: caller-actor must differ from the
        actor that created the record (payment-run SoD).
      - `system_only`: only the engine actor can fire this (e.g. expiry
        sweeper).
      - `only_originator`: only the actor that created the record can
        fire this (e.g. withdrawing one's own approval request).
      - `timeout_seconds`: how long the FSM may sit in `from_state` before
        a sweeper auto-transitions it (None = no timeout).
    """

    from_state: str
    to_state: str
    name: str
    tier: Tier
    requires_distinct_actor: bool = False
    requires_distinct_human: bool = False
    requires_distinct_originator: bool = False
    system_only: bool = False
    only_originator: bool = False
    timeout_seconds: int | None = None
    description: str | None = None


@dataclass(frozen=True)
class Invariant:
    """A boolean predicate over a (StateMachine, current_state, transition) triple.

    Invariants run at every transition and at FSM construction. They are the
    framework's safety net for "no transitions out of a terminal state",
    "every transition must have an audit_template", etc.
    """

    name: str
    check: Callable[[StateMachine, str | None, Transition | None], bool]
    description: str | None = None


@dataclass
class StateMachine:
    """A declarative FSM.

    Define one of these at module scope per lifecycle (Match, Approval, etc.).
    Construction validates the transition table; runtime use goes through
    `transition()` which enforces validity + invariants on every step.
    """

    name: str
    states: frozenset[str]
    terminal: frozenset[str]
    transitions: list[Transition]
    invariants: list[Invariant] = field(default_factory=list)

    # Internal index built once at construction.
    _by_from: dict[str, list[Transition]] = field(init=False, repr=False)
    _by_name: dict[tuple[str, str], Transition] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # Validate states is non-empty.
        if not self.states:
            raise ValueError(f"FSM {self.name!r} must have at least one state")
        # Terminal must be a subset of states.
        if not self.terminal <= self.states:
            extra = self.terminal - self.states
            raise ValueError(f"FSM {self.name!r} terminal states {sorted(extra)} not in states")
        # Build indices and validate transitions.
        self._by_from = {}
        self._by_name = {}
        for t in self.transitions:
            if t.from_state not in self.states:
                raise ValueError(
                    f"FSM {self.name!r} transition {t.name!r}: from_state "
                    f"{t.from_state!r} not in declared states"
                )
            if t.to_state not in self.states:
                raise ValueError(
                    f"FSM {self.name!r} transition {t.name!r}: to_state "
                    f"{t.to_state!r} not in declared states"
                )
            if t.from_state in self.terminal:
                raise InvariantViolation(
                    f"FSM {self.name!r} transition {t.name!r}: cannot leave "
                    f"terminal state {t.from_state!r}"
                )
            key = (t.from_state, t.name)
            if key in self._by_name:
                raise ValueError(
                    f"FSM {self.name!r}: duplicate transition {t.name!r} from {t.from_state!r}"
                )
            self._by_name[key] = t
            self._by_from.setdefault(t.from_state, []).append(t)
        # Run construction-time invariants.
        for inv in self.invariants:
            if not inv.check(self, None, None):
                raise InvariantViolation(
                    f"FSM {self.name!r}: invariant {inv.name!r} failed at construction"
                )

    # --- Introspection --------------------------------------------------------

    def is_terminal(self, state: str) -> bool:
        return state in self.terminal

    def transitions_from(self, state: str) -> list[Transition]:
        return list(self._by_from.get(state, []))

    def find(self, from_state: str, name: str) -> Transition:
        """Look up the transition by (from_state, name). Raises TransitionError."""
        try:
            return self._by_name[(from_state, name)]
        except KeyError as exc:
            available = [t.name for t in self.transitions_from(from_state)] or ["(none)"]
            raise TransitionError(
                f"FSM {self.name!r}: no transition {name!r} from state "
                f"{from_state!r}; available: {available}"
            ) from exc

    # --- Runtime --------------------------------------------------------------

    def transition(
        self,
        *,
        from_state: str,
        name: str,
        actor_id: str | None = None,
        originator_id: str | None = None,
        actor_kind: str | None = None,
        previous_actor_id: str | None = None,
        is_system: bool = False,
    ) -> Transition:
        """Validate a transition request and return the matching Transition.

        Raises TransitionError if the transition is not valid; the caller is
        responsible for actually persisting the new state and writing the
        audit event (typically via closegate_policy.gate.atomic()).

        Identity flags:
          - `actor_id`        — who is firing the transition
          - `previous_actor_id` — who fired the prior transition (for SoD)
          - `originator_id`   — who created the record (for only_originator)
          - `actor_kind`      — 'human' | 'engine' | 'llm' (for dual-human)
          - `is_system`       — set True for system-only transitions
        """
        t = self.find(from_state, name)
        if t.system_only and not is_system:
            raise TransitionError(
                f"FSM {self.name!r}: transition {name!r} is system_only — "
                f"caller is not a system actor"
            )
        if t.only_originator and (originator_id is None or actor_id != originator_id):
            raise TransitionError(
                f"FSM {self.name!r}: transition {name!r} requires only_originator "
                f"(actor {actor_id!r} != originator {originator_id!r})"
            )
        if (
            t.requires_distinct_actor
            and previous_actor_id is not None
            and actor_id == previous_actor_id
        ):
            raise TransitionError(
                f"FSM {self.name!r}: transition {name!r} requires distinct actor "
                f"(SoD: {actor_id!r} == previous {previous_actor_id!r})"
            )
        if (
            t.requires_distinct_originator
            and originator_id is not None
            and actor_id == originator_id
        ):
            raise TransitionError(
                f"FSM {self.name!r}: transition {name!r} requires distinct actor "
                f"(SoD: {actor_id!r} == originator {originator_id!r})"
            )
        if t.requires_distinct_human:
            if actor_kind != "human":
                raise TransitionError(
                    f"FSM {self.name!r}: transition {name!r} requires a human "
                    f"actor (got {actor_kind!r})"
                )
            if previous_actor_id is not None and actor_id == previous_actor_id:
                raise TransitionError(
                    f"FSM {self.name!r}: transition {name!r} requires distinct "
                    f"human actor (got {actor_id!r} twice)"
                )
        return t


# ---------------------------------------------------------------------------
# Standard invariants — drop these into any FSM via `invariants=[...]`.
# ---------------------------------------------------------------------------


def no_transitions_from_terminal(sm: StateMachine, _state: Any, _t: Any) -> bool:
    """Construction-time invariant: no transition leaves a terminal state."""
    for t in sm.transitions:
        if t.from_state in sm.terminal:
            return False
    return True


NO_TRANSITIONS_FROM_TERMINAL = Invariant(
    name="no_transitions_from_terminal",
    check=no_transitions_from_terminal,
    description="Terminal states have no outgoing transitions.",
)


def all_transitions_have_tier(sm: StateMachine, _state: Any, _t: Any) -> bool:
    """Every transition must declare a Tier (the dataclass forces this, but
    a defense-in-depth invariant catches any future loosening)."""
    return all(isinstance(t.tier, Tier) for t in sm.transitions)


ALL_TRANSITIONS_HAVE_TIER = Invariant(
    name="all_transitions_have_tier",
    check=all_transitions_have_tier,
    description="Every declared transition must carry a Tier.",
)


def reachable_states(sm: StateMachine, *, initial: Iterable[str]) -> set[str]:
    """Compute the set of states reachable from any of `initial` via the
    declared transitions. Used by tests to assert that no orphan states exist.
    """
    seen: set[str] = set()
    frontier = list(initial)
    while frontier:
        s = frontier.pop()
        if s in seen:
            continue
        seen.add(s)
        for t in sm.transitions_from(s):
            if t.to_state not in seen:
                frontier.append(t.to_state)
    return seen
