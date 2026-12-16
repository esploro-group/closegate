"""payment_run FSM — the dual-HITL canonical SoD demonstration.

Verifies requestor ≠ approver ≠ payer is enforced at the FSM level + the
post-submission transitions (settle/fail/recall) behave correctly.
"""

from __future__ import annotations

import pytest
from closegate_policy.fsm.base import TransitionError, reachable_states
from closegate_policy.fsm.payment_run import (
    APPROVED,
    DRAFT,
    FAILED,
    PAYMENT_RUN_FSM,
    RECALLED,
    SETTLED,
    SUBMITTED,
)
from closegate_policy.tiers import Tier

# --- Topology ---------------------------------------------------------------


def test_terminal_states():
    for s in (SETTLED, FAILED, RECALLED):
        assert PAYMENT_RUN_FSM.is_terminal(s)
    assert not PAYMENT_RUN_FSM.is_terminal(DRAFT)
    assert not PAYMENT_RUN_FSM.is_terminal(APPROVED)
    assert not PAYMENT_RUN_FSM.is_terminal(SUBMITTED)


def test_all_states_reachable_from_draft():
    assert reachable_states(PAYMENT_RUN_FSM, initial=[DRAFT]) == {
        DRAFT,
        APPROVED,
        SUBMITTED,
        SETTLED,
        FAILED,
        RECALLED,
    }


# --- Tier assignments -------------------------------------------------------


def test_approve_is_t2_distinct_actor():
    t = PAYMENT_RUN_FSM.find(DRAFT, "approve")
    assert t.tier is Tier.T2
    assert t.requires_distinct_actor is True


def test_submit_is_t3_distinct_human_and_distinct_actor():
    """Submit fires both flags so it catches every non-distinct case
    regardless of which check sequence the FSM applies."""
    t = PAYMENT_RUN_FSM.find(APPROVED, "submit")
    assert t.tier is Tier.T3
    assert t.requires_distinct_actor is True
    assert t.requires_distinct_human is True
    assert t.requires_distinct_originator is True


def test_settle_and_fail_are_system_only():
    for name in ("settle", "fail"):
        t = PAYMENT_RUN_FSM.find(SUBMITTED, name)
        assert t.tier is Tier.T0
        assert t.system_only is True


def test_recall_before_submit_is_t2_distinct_actor():
    t = PAYMENT_RUN_FSM.find(APPROVED, "recall_before_submit")
    assert t.tier is Tier.T2
    assert t.requires_distinct_actor is True


def test_recall_after_submit_requires_distinct_human():
    t = PAYMENT_RUN_FSM.find(SUBMITTED, "recall_after_submit")
    assert t.tier is Tier.T2
    assert t.requires_distinct_human is True


# --- Runtime SoD enforcement ------------------------------------------------


def test_approver_cannot_be_requestor():
    """DRAFT → APPROVED requires distinct-actor (approver ≠ requestor)."""
    with pytest.raises(TransitionError, match="SoD"):
        PAYMENT_RUN_FSM.transition(
            from_state=DRAFT,
            name="approve",
            actor_id="human:alice",  # this approval attempt
            previous_actor_id="human:alice",  # but alice was the requestor
        )


def test_approver_distinct_from_requestor_passes():
    t = PAYMENT_RUN_FSM.transition(
        from_state=DRAFT,
        name="approve",
        actor_id="human:bob",
        previous_actor_id="human:alice",
    )
    assert t.to_state == APPROVED


def test_payer_cannot_be_approver():
    """APPROVED → SUBMITTED requires distinct human (payer ≠ approver)."""
    with pytest.raises(TransitionError, match="SoD"):
        PAYMENT_RUN_FSM.transition(
            from_state=APPROVED,
            name="submit",
            actor_id="human:bob",
            actor_kind="human",
            previous_actor_id="human:bob",  # bob was the approver
        )


def test_payer_cannot_be_requestor():
    """APPROVED → SUBMITTED requires payer ≠ requestor (originator)."""
    with pytest.raises(TransitionError, match="SoD"):
        PAYMENT_RUN_FSM.transition(
            from_state=APPROVED,
            name="submit",
            actor_id="human:alice",
            actor_kind="human",
            previous_actor_id="human:bob",
            originator_id="human:alice",
        )


def test_payer_must_be_human_not_llm():
    """An LLM actor cannot complete the submit even if id is distinct."""
    with pytest.raises(TransitionError, match="requires a human"):
        PAYMENT_RUN_FSM.transition(
            from_state=APPROVED,
            name="submit",
            actor_id="llm:s1",
            actor_kind="llm",
            previous_actor_id="human:bob",
        )


def test_payer_must_be_human_not_engine():
    """An engine actor cannot complete the submit either."""
    with pytest.raises(TransitionError, match="requires a human"):
        PAYMENT_RUN_FSM.transition(
            from_state=APPROVED,
            name="submit",
            actor_id="engine:auto",
            actor_kind="engine",
            previous_actor_id="human:bob",
        )


def test_distinct_human_payer_passes():
    """Two distinct humans (approver=bob, payer=carol) — the SoD chain works."""
    t = PAYMENT_RUN_FSM.transition(
        from_state=APPROVED,
        name="submit",
        actor_id="human:carol",
        actor_kind="human",
        previous_actor_id="human:bob",
    )
    assert t.to_state == SUBMITTED


# --- System-only transitions -----------------------------------------------


def test_settle_blocked_for_human_actors():
    with pytest.raises(TransitionError, match="system_only"):
        PAYMENT_RUN_FSM.transition(
            from_state=SUBMITTED,
            name="settle",
            actor_id="human:alice",
        )


def test_settle_allowed_for_system_actors():
    t = PAYMENT_RUN_FSM.transition(
        from_state=SUBMITTED,
        name="settle",
        actor_id="closegate:bank-listener",
        is_system=True,
    )
    assert t.to_state == SETTLED


def test_fail_blocked_for_human_actors():
    """Even a human cannot mark a run as failed — only the bank-listener can."""
    with pytest.raises(TransitionError, match="system_only"):
        PAYMENT_RUN_FSM.transition(
            from_state=SUBMITTED,
            name="fail",
            actor_id="human:alice",
        )


def test_fail_allowed_for_system_actors():
    t = PAYMENT_RUN_FSM.transition(
        from_state=SUBMITTED,
        name="fail",
        actor_id="closegate:bank-listener",
        is_system=True,
    )
    assert t.to_state == FAILED


# --- Recall paths -----------------------------------------------------------


def test_recall_before_submit_distinct_actor():
    """A different actor from the requestor can recall pre-submit."""
    t = PAYMENT_RUN_FSM.transition(
        from_state=APPROVED,
        name="recall_before_submit",
        actor_id="human:carol",
        previous_actor_id="human:alice",
    )
    assert t.to_state == RECALLED


def test_recall_after_submit_allowed_for_distinct_human():
    """Post-submit recall is T2 distinct-human."""
    t = PAYMENT_RUN_FSM.transition(
        from_state=SUBMITTED,
        name="recall_after_submit",
        actor_id="human:dan",
        actor_kind="human",
        previous_actor_id="human:carol",
    )
    assert t.to_state == RECALLED


def test_recall_after_submit_blocked_for_llm():
    with pytest.raises(TransitionError, match="requires a human"):
        PAYMENT_RUN_FSM.transition(
            from_state=SUBMITTED,
            name="recall_after_submit",
            actor_id="llm:s1",
            actor_kind="llm",
            previous_actor_id="human:carol",
        )


# --- Full happy path --------------------------------------------------------


def test_full_three_actor_lifecycle():
    """The classic SoD demonstration: requestor ≠ approver ≠ payer ≠ none.

    Three distinct humans walk a payment run from DRAFT to SETTLED.
    """
    # alice creates DRAFT (this is implicit; the FSM's first transition
    # is approve, which compares against the requestor stored on the row)
    requestor = "human:alice"

    # bob approves
    t1 = PAYMENT_RUN_FSM.transition(
        from_state=DRAFT,
        name="approve",
        actor_id="human:bob",
        previous_actor_id=requestor,
    )
    assert t1.to_state == APPROVED

    # carol submits (different from approver bob)
    t2 = PAYMENT_RUN_FSM.transition(
        from_state=APPROVED,
        name="submit",
        actor_id="human:carol",
        actor_kind="human",
        previous_actor_id="human:bob",
    )
    assert t2.to_state == SUBMITTED

    # bank confirms settlement
    t3 = PAYMENT_RUN_FSM.transition(
        from_state=SUBMITTED,
        name="settle",
        actor_id="closegate:bank-listener",
        is_system=True,
    )
    assert t3.to_state == SETTLED


def test_failed_run_is_terminal():
    """A FAILED run cannot transition further — manual remediation only."""
    assert PAYMENT_RUN_FSM.is_terminal(FAILED)
    assert PAYMENT_RUN_FSM.transitions_from(FAILED) == []
