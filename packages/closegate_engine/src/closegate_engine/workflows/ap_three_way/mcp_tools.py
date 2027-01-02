"""FastMCP wiring for the AP 3-way match workflow (M3.1).

Exposes the seven AP tools declared in
:mod:`closegate_engine.workflows.ap_three_way.tools` (the tier-registered
stubs) as actual MCP-callable implementations. The stubs in ``tools.py``
remain the canonical contract — they record tier + idempotency metadata
in the ``closegate_policy.tiers`` registry; this module supplies the
runtime behavior.

Wiring: ``build_app()`` in :mod:`closegate_engine.mcp_server.server`
calls :func:`register_ap_tools` after the recon tools are registered,
so a single MCP server hosts both workflows.

Tier enforcement is light here on purpose — the production SoD/HITL
routing belongs in the gate (``closegate_policy.gate``). These wrappers
do the simplest possible enforcement (distinct-actor checks for T2/T3)
and route via approval envelopes the same way the recon tools do, so
adopters can hook into the same pattern.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from closegate_policy.clock import gate_now_utc
from pydantic import Field
from ulid import new as new_ulid

from closegate_engine.config import EngineSettings
from closegate_engine.domain.errors import ActorSuspended
from closegate_engine.domain.models import ActorKind, AuditEvent
from closegate_engine.engine.actor_control import actor_tx, refuse_if_suspended
from closegate_engine.mcp_server.auth import resolve_actor
from closegate_engine.mcp_server.catalog import catalog_tool
from closegate_engine.mcp_server.catalog import suspended_envelope as _suspended_envelope
from closegate_engine.mcp_server.errors import tool_error
from closegate_engine.mcp_server.params import (
    InvoiceId,
    InvoicePayload,
    IsoTimestamp,
    OptionalRationale,
    PaymentRunId,
    Rationale,
)
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo, AuditRepo
from closegate_engine.workflows.ap_three_way.matchers import ThreeWayMatcher
from closegate_engine.workflows.ap_three_way.models import (
    Invoice,
    InvoiceState,
    PaymentRun,
    PaymentRunState,
    ThreeWayMatch,
)
from closegate_engine.workflows.ap_three_way.repos import (
    GoodsReceiptRepo,
    InvoiceRepo,
    PaymentRunRepo,
    POrepo,
    ThreeWayMatchRepo,
    VendorMasterRepo,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ulid() -> str:
    return str(new_ulid())


def _approval_envelope(
    *, reason: str, rule_text: str, tier: str, blocked_actor: str
) -> dict[str, Any]:
    """Standard envelope for a T2/T3 SoD violation."""
    return {
        "requires_human_approval": True,
        "policy_violation": {
            "reason": reason,
            "rule_text": rule_text,
            "rule_source": "policy.yaml#ap_three_way.sod",
            "tier": tier,
            "blocked_actor": blocked_actor,
        },
    }


def _llm_actor_envelope(actor, *, tier: str, action: str) -> dict[str, Any] | None:
    """Defense in depth: T2/T3 AP decisions require a human actor.

    An LLM may ingest, code, match and prepare payment runs, but approving
    an invoice or payment run (T2) and submitting a payment (T3) are
    human-in-the-loop decisions by definition of the tier.
    """
    if actor.kind != ActorKind.LLM:
        return None
    return _approval_envelope(
        reason="llm_actor_requires_human",
        rule_text=(f"{tier} actions require a human actor: an LLM may prepare but not {action}."),
        tier=tier,
        blocked_actor=actor.id,
    )


PAYMENT_RUN_DIGEST_FORM = "closegate-payment-run/1"


def payment_run_digest_payload(run: PaymentRun, invoices: Sequence[Invoice]) -> dict[str, Any]:
    """Build the canonical resolved-action payload for a payment run.

    Invoice order is preserved as stored in ``run.invoice_ids`` so reordering
    produces a distinct digest. Amounts are serialized as strings so decimals
    stay exact.
    """
    inv_by_id = {inv.invoice_id: inv for inv in invoices}
    items: list[dict[str, str]] = []
    for inv_id in run.invoice_ids:
        inv = inv_by_id.get(inv_id)
        if inv is None:
            items.append({"invoice_id": inv_id, "missing": "true"})
        else:
            items.append(
                {
                    "invoice_id": inv.invoice_id,
                    "amount": str(inv.total),
                    "currency": inv.currency,
                    "vendor_id": inv.vendor_id,
                }
            )
    return {
        "digest_form": PAYMENT_RUN_DIGEST_FORM,
        "payment_run_id": run.payment_run_id,
        "currency": run.currency,
        "total_amount": str(run.total_amount),
        "invoices": items,
    }


def _digest_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def payment_run_digest(run: PaymentRun, invoices: Sequence[Invoice]) -> str:
    """Return SHA-256 hex digest over canonical JSON of a payment run.

    Uses ``json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)``
    with string amounts and no floats, matching RFC 8785 (JCS) for this
    restricted shape without adding a JCS dependency. Invoice order follows
    ``run.invoice_ids`` so reordering changes the digest.
    """
    return _digest_payload(payment_run_digest_payload(run, invoices))


def _load_run_invoices(cx, run: PaymentRun) -> list[Invoice]:
    out: list[Invoice] = []
    for inv_id in run.invoice_ids:
        inv = InvoiceRepo.get(cx, inv_id)
        if inv is not None:
            out.append(inv)
    return out


def _model_summary(record: Any) -> dict[str, Any]:
    """Pydantic record → JSON-safe dict (Decimals serialize to strings)."""
    return record.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register_ap_tools(app, settings: EngineSettings) -> None:
    """Register all seven AP tools on a FastMCP app.

    ``settings`` is closed-over so each tool opens its own short-lived DB
    connection. This mirrors the recon tools' pattern.
    """

    # -----------------------------------------------------------------
    # T0 — read / propose
    # -----------------------------------------------------------------

    @catalog_tool(app, "ap_ingest_invoice", settings)
    def ap_ingest_invoice(invoice_payload: InvoicePayload) -> dict[str, Any]:
        """Ingest a vendor invoice (T0; insert-only).

        Pass a fully-formed Invoice payload (PDF parsing is adopter-specific
        and lives behind their own ingestion adapter; this tool persists what
        the parser produced).

        Idempotent on ``invoice_id`` — re-ingesting upserts.
        """
        actor = resolve_actor(settings)
        cx = dbmod.connect(settings.db_path)
        try:
            inv = Invoice.model_validate(invoice_payload)
            with actor_tx(cx, actor.id, action="ap_ingest_invoice"):
                InvoiceRepo.upsert(cx, inv)
            return {
                "ingested_by": actor.id,
                "invoice": _model_summary(inv),
            }
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()

    @catalog_tool(app, "ap_propose_invoice_coding", settings)
    def ap_propose_invoice_coding(invoice_id: InvoiceId) -> dict[str, Any]:
        """LLM proposes a GL-account coding per invoice line (T0).

        The default heuristic copies any existing ``gl_account_code`` through
        and leaves blanks for the LLM caller to fill via a follow-up
        ``ap_confirm_invoice_coding`` call. Real adopters replace this with
        their categorization policy (often: vendor → category → GL account
        lookup table).
        """
        resolve_actor(settings)
        cx = dbmod.connect(settings.db_path)
        try:
            inv = InvoiceRepo.get(cx, invoice_id)
            if inv is None:
                return tool_error(f"Invoice not found: {invoice_id}", code="not_found")
            return {
                "invoice_id": invoice_id,
                "proposed_codings": [
                    {
                        "line_no": line.line_no,
                        "sku": line.sku,
                        "description": line.description,
                        "current_gl_account_code": line.gl_account_code,
                    }
                    for line in inv.lines
                ],
            }
        finally:
            cx.close()

    @catalog_tool(app, "ap_match_three_way", settings)
    def ap_match_three_way(
        invoice_id: InvoiceId,
        po_id: Annotated[
            str | None, Field(description="Purchase order id; defaults to the invoice's po_id.")
        ] = None,
    ) -> dict[str, Any]:
        """Run the deterministic three-way matcher (T0; insert-only on result).

        Loads the Invoice + (PO, GRs, VendorMaster), runs the matcher,
        persists the resulting :class:`ThreeWayMatch`, and returns the
        outcome. On a non-OK outcome the caller should route per the
        outcome enum (PRICE_VARIANCE → HITL; VENDOR_BANK_CHANGE → security
        review; etc).
        """
        actor = resolve_actor(settings)
        cx = dbmod.connect(settings.db_path)
        try:
            inv = InvoiceRepo.get(cx, invoice_id)
            if inv is None:
                return tool_error(f"Invoice not found: {invoice_id}", code="not_found")

            resolved_po_id = po_id or inv.po_id
            po = POrepo.get(cx, resolved_po_id) if resolved_po_id else None
            grs = GoodsReceiptRepo.list_by_po(cx, resolved_po_id) if resolved_po_id else []
            vm = VendorMasterRepo.get(cx, inv.vendor_id)

            matcher = ThreeWayMatcher()
            result: ThreeWayMatch = matcher.match(
                invoice=inv,
                po=po,
                goods_receipts=grs,
                vendor_master=vm,
                match_id=_ulid(),
                proposed_by=actor.id,
            )
            with actor_tx(cx, actor.id, action="ap_match_three_way"):
                ThreeWayMatchRepo.insert(cx, result)
            return {"match": _model_summary(result)}
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()

    # -----------------------------------------------------------------
    # T1 — reversible
    # -----------------------------------------------------------------

    @catalog_tool(app, "ap_confirm_invoice_coding", settings)
    def ap_confirm_invoice_coding(
        invoice_id: InvoiceId, rationale: OptionalRationale = None
    ) -> dict[str, Any]:
        """Confirm proposed codings for an invoice (T1; reversible).

        Moves the invoice from RECEIVED → CODED. No SoD enforcement —
        coding is a reversible classification step.
        """
        actor = resolve_actor(settings)
        cx = dbmod.connect(settings.db_path)
        try:
            inv = InvoiceRepo.get(cx, invoice_id)
            if inv is None:
                return tool_error(f"Invoice not found: {invoice_id}", code="not_found")
            inv.state = InvoiceState.CODED
            with actor_tx(cx, actor.id, action="ap_confirm_invoice_coding"):
                InvoiceRepo.upsert(cx, inv)
            return {
                "invoice_id": invoice_id,
                "state": inv.state.value,
                "confirmed_by": actor.id,
                "rationale": rationale,
            }
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()

    # -----------------------------------------------------------------
    # T2 — HITL required
    # -----------------------------------------------------------------

    @catalog_tool(app, "ap_approve_invoice_for_payment", settings)
    def ap_approve_invoice_for_payment(
        invoice_id: InvoiceId, rationale: Rationale
    ) -> dict[str, Any]:
        """Approve an invoice for payment (T2; approver ≠ PO requestor).

        SoD: the actor calling this tool must differ from the actor on the
        underlying PO's ``requested_by`` field. Returns an approval-envelope
        violation if not.
        """
        actor = resolve_actor(settings)
        blocked = _llm_actor_envelope(actor, tier="T2", action="approve an invoice for payment")
        if blocked is not None:
            return blocked
        cx = dbmod.connect(settings.db_path)
        try:
            inv = InvoiceRepo.get(cx, invoice_id)
            if inv is None:
                return tool_error(f"Invoice not found: {invoice_id}", code="not_found")

            po = POrepo.get(cx, inv.po_id) if inv.po_id else None
            if po is not None and actor.id == po.requested_by:
                return _approval_envelope(
                    reason="approver_equals_requestor",
                    rule_text=(
                        "AP invoice approver must differ from the PO requestor "
                        "(segregation of duties)."
                    ),
                    tier="T2",
                    blocked_actor=actor.id,
                )

            inv.state = InvoiceState.APPROVED_FOR_PAYMENT
            with actor_tx(cx, actor.id, action="ap_approve_invoice_for_payment"):
                InvoiceRepo.upsert(cx, inv)
            return {
                "invoice_id": invoice_id,
                "state": inv.state.value,
                "approved_by": actor.id,
                "rationale": rationale,
            }
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()

    @catalog_tool(app, "ap_propose_payment_run", settings)
    def ap_propose_payment_run(
        invoice_ids: Annotated[
            list[str],
            Field(min_length=1, description="APPROVED_FOR_PAYMENT invoice ids, one currency."),
        ],
        target_settlement_date: Annotated[
            IsoTimestamp, Field(description="Requested settlement date (ISO-8601).")
        ] = None,
    ) -> dict[str, Any]:
        """Group approved invoices into a payment batch (T2; preparer role).

        Validates every invoice is APPROVED_FOR_PAYMENT, sums the total in
        each currency, persists a DRAFT PaymentRun.
        """
        actor = resolve_actor(settings)
        cx = dbmod.connect(settings.db_path)
        try:
            invoices: list[Invoice] = []
            for iid in invoice_ids:
                inv = InvoiceRepo.get(cx, iid)
                if inv is None:
                    return tool_error(f"Invoice not found: {iid}", code="not_found")
                if inv.state != InvoiceState.APPROVED_FOR_PAYMENT:
                    return tool_error(
                        (
                            f"Invoice {iid} is in state {inv.state.value}; "
                            f"must be APPROVED_FOR_PAYMENT before payment-run inclusion."
                        ),
                        code="invalid_state",
                    )
                invoices.append(inv)

            currencies = {inv.currency for inv in invoices}
            if len(currencies) != 1:
                return tool_error(
                    (
                        "All invoices in a payment run must share a currency; "
                        f"got {sorted(currencies)}."
                    ),
                    code="invalid_argument",
                )
            currency = currencies.pop()
            total = sum((inv.total for inv in invoices), Decimal(0))

            target_dt: datetime | None = None
            if target_settlement_date:
                target_dt = datetime.fromisoformat(target_settlement_date)

            entity_id = invoices[0].entity_id if invoices else None
            pr = PaymentRun(
                payment_run_id=_ulid(),
                invoice_ids=invoice_ids,
                requested_by=actor.id,
                state=PaymentRunState.DRAFT,
                total_amount=total,
                currency=currency,
                target_settlement_date=target_dt,
                entity_id=entity_id,
            )
            with actor_tx(cx, actor.id, action="ap_propose_payment_run"):
                PaymentRunRepo.upsert(cx, pr)
            return {"payment_run": _model_summary(pr)}
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()

    # -----------------------------------------------------------------
    # T3 — dual-HITL (irreversible after settlement)
    # -----------------------------------------------------------------

    @catalog_tool(app, "ap_approve_payment_run", settings)
    def ap_approve_payment_run(
        payment_run_id: PaymentRunId, rationale: Rationale
    ) -> dict[str, Any]:
        """Approve a payment run (T2 → APPROVED; approver ≠ requestor).

        Distinct from the T2 ``ap_propose_payment_run``: the proposer
        builds the batch; a different actor approves it. Submission
        (T3) is yet a third actor.
        """
        actor = resolve_actor(settings)
        blocked = _llm_actor_envelope(actor, tier="T2", action="approve a payment run")
        if blocked is not None:
            return blocked
        cx = dbmod.connect(settings.db_path)
        try:
            pr = PaymentRunRepo.get(cx, payment_run_id)
            if pr is None:
                return tool_error(f"Payment run not found: {payment_run_id}", code="not_found")
            if pr.state != PaymentRunState.DRAFT:
                return tool_error(
                    (f"Payment run is {pr.state.value}; expected DRAFT."), code="invalid_state"
                )
            if actor.id == pr.requested_by:
                return _approval_envelope(
                    reason="approver_equals_requestor",
                    rule_text=(
                        "Payment-run approver must differ from the requestor "
                        "(segregation of duties)."
                    ),
                    tier="T2",
                    blocked_actor=actor.id,
                )
            resolved_payload = payment_run_digest_payload(pr, _load_run_invoices(cx, pr))
            approved_digest = _digest_payload(resolved_payload)
            pr.state = PaymentRunState.APPROVED
            pr.approved_by = actor.id
            pr.approved_digest = approved_digest
            pr.rationale = rationale
            with actor_tx(cx, actor.id, action="ap_approve_payment_run"):
                # A run requested by an actor that is now suspended stays parked
                # until it is resumed (#81).
                refusal = refuse_if_suspended(
                    cx,
                    pr.requested_by,
                    acting_actor_id=actor.id,
                    action="ap_approve_payment_run",
                    role="requester",
                )
                if refusal is None:
                    ActorRepo.upsert(cx, actor)
                    PaymentRunRepo.upsert(cx, pr)
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="PAYMENT_RUN_APPROVED",
                            before_state=PaymentRunState.DRAFT.value,
                            after_state=PaymentRunState.APPROVED.value,
                            rationale=rationale,
                            payload_json={
                                "payment_run_id": pr.payment_run_id,
                                "approved_digest": approved_digest,
                                "resolved_action": resolved_payload,
                            },
                        ),
                    )
            if refusal is not None:
                return _suspended_envelope(refusal, actor_id=actor.id)
            return {"payment_run": _model_summary(pr)}
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()

    @catalog_tool(app, "ap_submit_payment_run", settings)
    def ap_submit_payment_run(payment_run_id: PaymentRunId, rationale: Rationale) -> dict[str, Any]:
        """Submit a payment run to the bank / ACH (T3; dual-HITL).

        SoD: the submitter must differ from BOTH the requestor and the
        approver. The classic ``requestor ≠ approver ≠ payer`` pattern.

        Irreversible after settlement — the gate refuses any submission
        that would collapse to a single human.
        """
        actor = resolve_actor(settings)
        blocked = _llm_actor_envelope(actor, tier="T3", action="submit a payment run")
        if blocked is not None:
            return blocked
        cx = dbmod.connect(settings.db_path)
        try:
            pr = PaymentRunRepo.get(cx, payment_run_id)
            if pr is None:
                return tool_error(f"Payment run not found: {payment_run_id}", code="not_found")
            if pr.state != PaymentRunState.APPROVED:
                return tool_error(
                    (f"Payment run is {pr.state.value}; expected APPROVED."), code="invalid_state"
                )
            if actor.id == pr.requested_by or actor.id == pr.approved_by:
                return _approval_envelope(
                    reason="payer_overlaps_requestor_or_approver",
                    rule_text=(
                        "Payment submitter must differ from BOTH the requestor "
                        "and the approver (dual SoD)."
                    ),
                    tier="T3",
                    blocked_actor=actor.id,
                )
            current_payload = payment_run_digest_payload(pr, _load_run_invoices(cx, pr))
            current_digest = _digest_payload(current_payload)
            prior_digest = pr.approved_digest
            if prior_digest is None or prior_digest != current_digest:
                pr.state = PaymentRunState.DRAFT
                pr.approved_by = None
                pr.approved_digest = None
                with actor_tx(cx, actor.id, action="ap_submit_payment_run"):
                    refusal = refuse_if_suspended(
                        cx,
                        pr.requested_by,
                        acting_actor_id=actor.id,
                        action="ap_submit_payment_run",
                        role="requester",
                    )
                    if refusal is None:
                        ActorRepo.upsert(cx, actor)
                        PaymentRunRepo.upsert(cx, pr)
                        AuditRepo.write(
                            cx,
                            AuditEvent(
                                actor_id=actor.id,
                                event_type="PAYMENT_RUN_SUBMIT_REFUSED",
                                before_state=PaymentRunState.APPROVED.value,
                                after_state=PaymentRunState.DRAFT.value,
                                rationale=rationale,
                                payload_json={
                                    "payment_run_id": pr.payment_run_id,
                                    "reason": "approval_does_not_match_run",
                                    "approved_digest": prior_digest,
                                    "current_digest": current_digest,
                                    "resolved_action": current_payload,
                                },
                            ),
                        )
                if refusal is not None:
                    return _suspended_envelope(refusal, actor_id=actor.id)
                return _approval_envelope(
                    reason="approval_does_not_match_run",
                    rule_text=(
                        "Payment run changed after approval (or predates approval digests); "
                        "the prior approval has been voided and re-approval is required."
                    ),
                    tier="T3",
                    blocked_actor=actor.id,
                )
            pr.state = PaymentRunState.SUBMITTED
            pr.submitted_by = actor.id
            pr.submitted_at = gate_now_utc()
            pr.rationale = rationale
            with actor_tx(cx, actor.id, action="ap_submit_payment_run"):
                # A run requested by an actor that is now suspended stays parked
                # until it is resumed (#81).
                refusal = refuse_if_suspended(
                    cx,
                    pr.requested_by,
                    acting_actor_id=actor.id,
                    action="ap_submit_payment_run",
                    role="requester",
                )
                if refusal is None:
                    ActorRepo.upsert(cx, actor)
                    PaymentRunRepo.upsert(cx, pr)
                    AuditRepo.write(
                        cx,
                        AuditEvent(
                            actor_id=actor.id,
                            event_type="PAYMENT_RUN_SUBMITTED",
                            before_state=PaymentRunState.APPROVED.value,
                            after_state=PaymentRunState.SUBMITTED.value,
                            rationale=rationale,
                            payload_json={
                                "payment_run_id": pr.payment_run_id,
                                "approved_digest": prior_digest,
                                "current_digest": current_digest,
                                "resolved_action": current_payload,
                            },
                        ),
                    )
            if refusal is not None:
                return _suspended_envelope(refusal, actor_id=actor.id)
            return {"payment_run": _model_summary(pr)}
        except ActorSuspended as exc:
            return _suspended_envelope(exc, actor_id=actor.id)
        finally:
            cx.close()
