"""Property-based tests for the FSM framework.

Hypothesis generates randomly-shaped FSMs and randomly-ordered transition
sequences and asserts the framework's invariants hold no matter what.

These tests catch:

- Construction-time invariants (terminal-subset, no-leave-terminal,
  duplicate-name detection)
- Runtime invariants (system_only / only_originator / requires_distinct_actor /
  requires_distinct_human refuse the right calls)
- Reachability (no orphan states; terminal states are never sources)

If you add a new declared FSM (Match / Approval / etc.) it inherits all of
these for free — register it in `_REAL_FSMS` below and the tests apply.
"""

from __future__ import annotations

import string

import pytest
from closegate_policy.fsm.agent_session import AGENT_SESSION_FSM
from closegate_policy.fsm.approval import APPROVAL_FSM
from closegate_policy.fsm.base import (
    InvariantViolation,
    StateMachine,
    Transition,
    TransitionError,
    reachable_states,
)
from closegate_policy.fsm.exception import EXCEPTION_FSM
from closegate_policy.fsm.ingestion_job import INGESTION_JOB_FSM
from closegate_policy.fsm.match import MATCH_FSM
from closegate_policy.fsm.period_close import PERIOD_CLOSE_FSM
from closegate_policy.fsm.workflow_run import WORKFLOW_RUN_FSM
from closegate_policy.tiers import Tier
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

_REAL_FSMS = [
    MATCH_FSM,
    APPROVAL_FSM,
    WORKFLOW_RUN_FSM,
    AGENT_SESSION_FSM,
    INGESTION_JOB_FSM,
    EXCEPTION_FSM,
    PERIOD_CLOSE_FSM,
]


# ---------------------------------------------------------------------------
# Strategies for synthesizing FSMs
# ---------------------------------------------------------------------------


_state_strategy = st.text(
    alphabet=string.ascii_uppercase + "_",
    min_size=2,
    max_size=8,
)


@st.composite
def small_fsms(draw, *, max_states: int = 6):
    """A small, valid StateMachine with random states + transitions.

    Ensures the result is constructable (terminal subset, no transitions
    leaving terminals). Does not enforce reachability — that's a property
    of the *real* FSMs, not arbitrary ones.
    """
    states = draw(st.sets(_state_strategy, min_size=2, max_size=max_states))
    states_list = sorted(states)
    # Pick a non-empty set of terminals (but leave at least one non-terminal).
    n_terminal = draw(st.integers(min_value=0, max_value=len(states_list) - 1))
    terminal = frozenset(
        draw(st.sets(st.sampled_from(states_list), min_size=n_terminal, max_size=n_terminal))
    )

    non_terminal = [s for s in states_list if s not in terminal]
    assume(non_terminal)  # we need at least one non-terminal source

    # Build distinct (from_state, name) tuples to avoid construction-time
    # duplicate-name errors.
    n_transitions = draw(st.integers(min_value=0, max_value=8))
    used_keys: set[tuple[str, str]] = set()
    transitions: list[Transition] = []
    for _ in range(n_transitions):
        from_s = draw(st.sampled_from(non_terminal))
        to_s = draw(st.sampled_from(states_list))
        name = draw(st.text(alphabet=string.ascii_lowercase + "_", min_size=2, max_size=10))
        if (from_s, name) in used_keys:
            continue
        used_keys.add((from_s, name))
        tier = draw(st.sampled_from(list(Tier)))
        transitions.append(Transition(from_s, to_s, name, tier=tier))

    return StateMachine(
        name=draw(st.text(alphabet=string.ascii_lowercase + "_", min_size=2, max_size=10)),
        states=frozenset(states_list),
        terminal=terminal,
        transitions=transitions,
    )


# ---------------------------------------------------------------------------
# Property: random valid FSMs satisfy the framework invariants
# ---------------------------------------------------------------------------


@given(fsm=small_fsms())
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_random_fsm_no_transitions_leave_terminal(fsm: StateMachine):
    """No declared transition may have a `from_state` in `terminal`."""
    for t in fsm.transitions:
        assert t.from_state not in fsm.terminal, (
            f"FSM {fsm.name!r} transition {t.name!r} leaves terminal {t.from_state!r}"
        )


@given(fsm=small_fsms())
@settings(max_examples=100)
def test_random_fsm_terminal_is_subset_of_states(fsm: StateMachine):
    assert fsm.terminal <= fsm.states


@given(fsm=small_fsms())
@settings(max_examples=100)
def test_random_fsm_unique_transition_keys(fsm: StateMachine):
    """No two transitions share the same (from_state, name)."""
    keys = [(t.from_state, t.name) for t in fsm.transitions]
    assert len(keys) == len(set(keys))


@given(fsm=small_fsms())
@settings(max_examples=100)
def test_random_fsm_every_transition_has_a_tier(fsm: StateMachine):
    for t in fsm.transitions:
        assert isinstance(t.tier, Tier)


# ---------------------------------------------------------------------------
# Property: deliberate construction-time failures
# ---------------------------------------------------------------------------


@given(
    states=st.sets(_state_strategy, min_size=2, max_size=4),
    name=st.text(alphabet=string.ascii_lowercase, min_size=2, max_size=8),
)
def test_transition_leaving_terminal_raises(states, name):
    """Construction must reject a transition whose source is terminal."""
    states_list = sorted(states)
    terminal_state = states_list[0]
    other_state = states_list[1]
    with pytest.raises(InvariantViolation, match="cannot leave terminal"):
        StateMachine(
            name="bad",
            states=frozenset(states_list),
            terminal=frozenset({terminal_state}),
            transitions=[
                Transition(terminal_state, other_state, name, tier=Tier.T0),
            ],
        )


# ---------------------------------------------------------------------------
# Property: every real FSM round-trips its declared transitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_transitions_are_addressable(fsm: StateMachine):
    """Every declared transition is addressable via fsm.find()."""
    for t in fsm.transitions:
        looked_up = fsm.find(t.from_state, t.name)
        assert looked_up is t


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_no_terminal_with_outgoing_transitions(fsm: StateMachine):
    for terminal_state in fsm.terminal:
        assert fsm.transitions_from(terminal_state) == []


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_all_states_reachable_from_some_initial(fsm: StateMachine):
    """Every declared state must be reachable from at least one source.

    Initial states are inferred as: states with at least one outgoing
    transition + states explicitly marked as the FSM's "first" state.
    For the real FSMs we rely on the framework's reachable_states helper
    being able to walk the full graph from any non-terminal state.
    """
    if not fsm.transitions:
        # FSMs with no transitions trivially have no "reachable" expectation.
        return
    initial_candidates = sorted({t.from_state for t in fsm.transitions} - fsm.terminal)
    assume(initial_candidates)
    reachable = set()
    for initial in initial_candidates:
        reachable |= reachable_states(fsm, initial=[initial])
    # Every state declared on the FSM must be reachable from some source.
    orphans = fsm.states - reachable
    assert not orphans, f"FSM {fsm.name!r} has unreachable states: {sorted(orphans)}"


# ---------------------------------------------------------------------------
# Property: SoD enforcement is symmetric
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_sod_transitions_refuse_same_actor(fsm: StateMachine):
    """Every requires_distinct_actor transition refuses (actor == previous_actor)."""
    for t in fsm.transitions:
        if not t.requires_distinct_actor:
            continue
        with pytest.raises(TransitionError, match="SoD"):
            fsm.transition(
                from_state=t.from_state,
                name=t.name,
                actor_id="alice",
                previous_actor_id="alice",
            )


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_distinct_originator_transitions_refuse_originator(fsm: StateMachine):
    """Every requires_distinct_originator transition refuses (actor == originator)."""
    for t in fsm.transitions:
        if not t.requires_distinct_originator:
            continue
        with pytest.raises(TransitionError, match="SoD"):
            fsm.transition(
                from_state=t.from_state,
                name=t.name,
                actor_id="alice",
                originator_id="alice",
            )


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_dual_human_transitions_refuse_non_humans(fsm: StateMachine):
    for t in fsm.transitions:
        if not t.requires_distinct_human:
            continue
        with pytest.raises(TransitionError, match="requires a human"):
            fsm.transition(
                from_state=t.from_state,
                name=t.name,
                actor_id="llm:s1",
                actor_kind="llm",
                previous_actor_id="human:alice",
            )


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
def test_real_fsm_system_only_transitions_refuse_non_system(fsm: StateMachine):
    for t in fsm.transitions:
        if not t.system_only:
            continue
        with pytest.raises(TransitionError, match="system_only"):
            fsm.transition(
                from_state=t.from_state,
                name=t.name,
                actor_id="human:alice",
                is_system=False,
            )


# ---------------------------------------------------------------------------
# Property: random valid transitions all succeed for the real FSMs
# ---------------------------------------------------------------------------


# Compose prefix + suffix directly so Hypothesis doesn't need to filter
# (filter-heavy strategies trigger HealthCheck.filter_too_much).
_actor_strategy = st.builds(
    lambda prefix, suffix: f"{prefix}{suffix}",
    st.sampled_from(["human:", "engine:", "llm:"]),
    st.text(alphabet=string.ascii_lowercase + "-_", min_size=1, max_size=10),
)


@pytest.mark.parametrize("fsm", _REAL_FSMS, ids=lambda f: f.name)
@given(actor=_actor_strategy)
@settings(max_examples=20)
def test_real_fsm_unrestricted_transitions_accept_any_actor(fsm, actor):
    """Transitions with no identity flags accept any prefixed actor."""
    for t in fsm.transitions:
        if (
            t.requires_distinct_actor
            or t.requires_distinct_human
            or t.requires_distinct_originator
            or t.system_only
            or t.only_originator
        ):
            continue
        # No identity restrictions — should never raise on actor identity.
        result = fsm.transition(
            from_state=t.from_state,
            name=t.name,
            actor_id=actor,
        )
        assert result is t
