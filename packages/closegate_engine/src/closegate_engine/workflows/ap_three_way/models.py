"""AP 3-way match domain models.

Pydantic 2 models, Decimal end-to-end. The `currency` field accepts any
code registered in `closegate_policy.currencies` (USD, EUR, GBP, …).

The four model families:

- :class:`PurchaseOrder` + :class:`PurchaseOrderLine`
- :class:`Invoice` + :class:`InvoiceLine`
- :class:`GoodsReceipt` + :class:`GoodsReceiptLine`
- :class:`ThreeWayMatch` (the joined record)

Each line model carries its own monetary fields (`unit_price`, `total`)
as `Decimal`; quantities are also `Decimal` so partial-unit invoices
(prorated SaaS, weighted-by-mass commodities, etc.) work correctly.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum

from closegate_policy.clock import gate_now_utc
from pydantic import BaseModel, Field, field_validator


def _utcnow() -> datetime:
    return gate_now_utc()


# ---------------------------------------------------------------------------
# State enums (each backs an FSM)
# ---------------------------------------------------------------------------


class POState(str, Enum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"  # ready to send to vendor
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"
    FULLY_RECEIVED = "FULLY_RECEIVED"
    CLOSED = "CLOSED"  # paid + reconciled
    CANCELLED = "CANCELLED"


class InvoiceState(str, Enum):
    RECEIVED = "RECEIVED"  # vendor's invoice ingested
    CODED = "CODED"  # GL account assigned per line
    MATCHED = "MATCHED"  # 3-way match passed
    APPROVED_FOR_PAYMENT = "APPROVED_FOR_PAYMENT"
    PAID = "PAID"
    DISPUTED = "DISPUTED"
    REJECTED = "REJECTED"


class GRState(str, Enum):
    RECORDED = "RECORDED"
    RECONCILED = "RECONCILED"  # tied to an invoice via 3-way match
    DISCREPANT = "DISCREPANT"  # quantity / item mismatch with PO


class PaymentRunState(str, Enum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"  # T2 — preparer + approver distinct
    SUBMITTED = "SUBMITTED"  # T3 — payer is a third distinct human
    SETTLED = "SETTLED"  # ACH cleared
    FAILED = "FAILED"
    RECALLED = "RECALLED"  # withdrawn before settlement


class MatchOutcome(str, Enum):
    """Outcome of the matcher's pass over a (Invoice, PO, GR) triple."""

    OK = "OK"  # all three legs pass tolerance
    PRICE_VARIANCE = "PRICE_VARIANCE"  # invoice unit_price ≠ PO unit_price beyond tolerance
    QUANTITY_VARIANCE = "QUANTITY_VARIANCE"  # invoiced qty > received qty
    PO_NOT_FOUND = "PO_NOT_FOUND"  # invoice references unknown PO
    GR_NOT_FOUND = "GR_NOT_FOUND"  # no GR for the PO yet
    VENDOR_MISMATCH = "VENDOR_MISMATCH"  # invoice vendor ≠ PO vendor
    VENDOR_BANK_CHANGE = "VENDOR_BANK_CHANGE"  # invoice bank ≠ vendor master


# ---------------------------------------------------------------------------
# Line items
# ---------------------------------------------------------------------------


class POLine(BaseModel):
    """One line on a purchase order."""

    line_no: int
    sku: str
    description: str
    quantity: Decimal
    unit_price: Decimal
    currency: str
    total: Decimal  # quantity * unit_price (carried; matchers verify)

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, v: str) -> str:
        from closegate_policy.currencies import lookup

        lookup(v)
        return v.upper()


class InvoiceLine(BaseModel):
    line_no: int
    po_line_no: int | None = None  # link back to PO line; None if free-form
    sku: str
    description: str
    quantity: Decimal
    unit_price: Decimal
    currency: str
    total: Decimal
    gl_account_code: str | None = None  # set by `propose_invoice_coding`

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, v: str) -> str:
        from closegate_policy.currencies import lookup

        lookup(v)
        return v.upper()


class GRLine(BaseModel):
    line_no: int
    po_line_no: int  # GRs always reference a PO line
    sku: str
    quantity_received: Decimal


# ---------------------------------------------------------------------------
# Top-level records
# ---------------------------------------------------------------------------


class PurchaseOrder(BaseModel):
    po_id: str  # ULID or vendor's PO #
    vendor_id: str
    vendor_name: str
    issued_at: datetime
    requested_by: str  # actor_id of the requestor
    approved_by: str | None = None  # actor_id of the approver (T2)
    state: POState = POState.DRAFT
    lines: list[POLine] = Field(default_factory=list)
    currency: str
    total: Decimal
    entity_id: str | None = None  # for multi-entity holdcos


class Invoice(BaseModel):
    invoice_id: str
    vendor_id: str
    vendor_name: str
    po_id: str | None = None  # set when ingested if known
    invoice_number: str  # vendor's invoice number
    received_at: datetime = Field(default_factory=_utcnow)
    invoice_date: datetime
    due_date: datetime | None = None
    state: InvoiceState = InvoiceState.RECEIVED
    lines: list[InvoiceLine] = Field(default_factory=list)
    currency: str
    total: Decimal
    bank_iban: str | None = None  # vendor's payment destination
    bank_swift: str | None = None
    entity_id: str | None = None


class GoodsReceipt(BaseModel):
    gr_id: str
    po_id: str
    received_at: datetime
    received_by: str  # actor_id (warehouse / receiver)
    state: GRState = GRState.RECORDED
    lines: list[GRLine] = Field(default_factory=list)


class VendorMaster(BaseModel):
    """The buyer's record of truth for a vendor.

    The 3-way matcher checks invoice bank details against this — a mismatch
    is a likely vendor-bank-change attack and routes to T2 HITL.
    """

    vendor_id: str
    name: str
    bank_iban: str | None = None
    bank_swift: str | None = None
    last_changed_by: str | None = None
    last_changed_at: datetime | None = None


# ---------------------------------------------------------------------------
# The match record + payment run
# ---------------------------------------------------------------------------


class ThreeWayMatch(BaseModel):
    """The joined record tying one Invoice to its PO + GRs.

    Carries the matcher's outcome + any per-leg variance details. Persisted
    so the audit log can replay the match decision later.
    """

    match_id: str  # ULID
    invoice_id: str
    po_id: str
    gr_ids: list[str] = Field(default_factory=list)
    outcome: MatchOutcome
    proposed_by: str  # actor_id
    proposed_at: datetime = Field(default_factory=_utcnow)
    rationale: str | None = None
    confidence: Decimal | None = None  # 0–1 for fuzzy matches
    variances: dict[str, str] = Field(default_factory=dict)  # field → details


class PaymentRun(BaseModel):
    """One batch of approved invoices ready for payment.

    The `payment_run` FSM gates state transitions:

    - DRAFT → APPROVED (T2, distinct human approver)
    - APPROVED → SUBMITTED (T3, distinct human payer ≠ requester ≠ approver)
    - SUBMITTED → SETTLED (system; on ACH confirmation)

    The classic SoD demonstration: requestor ≠ approver ≠ payer.
    """

    payment_run_id: str
    invoice_ids: list[str]
    state: PaymentRunState = PaymentRunState.DRAFT
    requested_by: str
    approved_by: str | None = None
    approved_digest: str | None = None
    submitted_by: str | None = None
    total_amount: Decimal
    currency: str
    target_settlement_date: datetime | None = None
    submitted_at: datetime | None = None
    settled_at: datetime | None = None
    rationale: str | None = None
    entity_id: str | None = None
