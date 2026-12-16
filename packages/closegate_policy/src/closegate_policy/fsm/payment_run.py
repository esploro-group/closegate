"""Payment run lifecycle FSM — the dual-HITL canonical SoD demonstration.

A payment run is a batch of approved invoices ready for the bank. The
FSM enforces three roles can never overlap:

- **Requestor** creates the DRAFT (T1)
- **Approver** transitions DRAFT → APPROVED (T2; ``requires_distinct_actor``)
- **Payer** transitions APPROVED → SUBMITTED (T3; ``requires_distinct_human``;
  must also differ from the requestor)

Result: requestor ≠ approver ≠ payer. A single bad actor with all three
permissions is structurally unable to push payment through.

```
DRAFT ──approve (T2, distinct actor) ──► APPROVED ──submit (T3, dual human) ──► SUBMITTED
                                              │                                    │
                                              │                                    ├─settle (T0, system) ──► SETTLED   [terminal]
                                              │                                    ├─fail (T0, system) ───► FAILED    [terminal]
                                              │                                    └─recall (T2) ────────► RECALLED  [terminal]
                                              │
                                              └─recall (T2) ──────────────────► RECALLED  [terminal]
```

The post-SUBMITTED transitions handle bank-side outcomes:

- **SETTLED** — ACH cleared; payment is final
- **FAILED** — bank rejected (insufficient funds, invalid account); manual remediation
- **RECALLED** — withdrawn before settlement (distinct human; same SoD as approval)

Recall is also valid from APPROVED before submission, in case the approver
or payer realizes the run shouldn't proceed.
"""

from __future__ import annotations

from closegate_policy.fsm.base import (
    ALL_TRANSITIONS_HAVE_TIER,
    NO_TRANSITIONS_FROM_TERMINAL,
    StateMachine,
    Transition,
)
from closegate_policy.tiers import Tier

DRAFT = "DRAFT"
APPROVED = "APPROVED"
SUBMITTED = "SUBMITTED"
SETTLED = "SETTLED"
FAILED = "FAILED"
RECALLED = "RECALLED"


PAYMENT_RUN_FSM = StateMachine(
    name="payment_run",
    states=frozenset({DRAFT, APPROVED, SUBMITTED, SETTLED, FAILED, RECALLED}),
    terminal=frozenset({SETTLED, FAILED, RECALLED}),
    transitions=[
        Transition(
            from_state=DRAFT,
            to_state=APPROVED,
            name="approve",
            tier=Tier.T2,
            requires_distinct_actor=True,
            description=(
                "Approver accepts the draft. SoD: approver ≠ requestor "
                "(the actor that created the DRAFT)."
            ),
        ),
        Transition(
            from_state=APPROVED,
            to_state=SUBMITTED,
            name="submit",
            tier=Tier.T3,
            requires_distinct_actor=True,
            requires_distinct_human=True,
            requires_distinct_originator=True,
            description=(
                "Payer submits to the bank / ACH. T3 dual-HITL: payer must be "
                "human AND distinct from the approver and from the requestor "
                "(originator). This enforces the canonical requestor ≠ approver "
                "≠ payer chain."
            ),
        ),
        Transition(
            from_state=SUBMITTED,
            to_state=SETTLED,
            name="settle",
            tier=Tier.T0,
            system_only=True,
            description="Bank confirms ACH cleared. System-only transition.",
        ),
        Transition(
            from_state=SUBMITTED,
            to_state=FAILED,
            name="fail",
            tier=Tier.T0,
            system_only=True,
            description=(
                "Bank rejects (insufficient funds, invalid account number). "
                "Manual remediation required; the failed run is terminal."
            ),
        ),
        Transition(
            from_state=APPROVED,
            to_state=RECALLED,
            name="recall_before_submit",
            tier=Tier.T2,
            requires_distinct_actor=True,
            description=(
                "Withdraw an approved-but-not-yet-submitted run. SoD: caller "
                "must differ from the requestor. Use when the approver or a "
                "later reviewer notices an issue."
            ),
        ),
        Transition(
            from_state=SUBMITTED,
            to_state=RECALLED,
            name="recall_after_submit",
            tier=Tier.T2,
            requires_distinct_human=True,
            description=(
                "Recall a submitted run before bank settles. Subject to bank's "
                "recall window — typically minutes-to-hours after submission. "
                "Distinct human required."
            ),
        ),
    ],
    invariants=[NO_TRANSITIONS_FROM_TERMINAL, ALL_TRANSITIONS_HAVE_TIER],
)
