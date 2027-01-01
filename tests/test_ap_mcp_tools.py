"""End-to-end MCP tests for the AP 3-way match tools (M3.1).

Walks the full happy path — ingest → match → approve invoice → propose
payment run → approve run → submit run — exercising the SoD constraint
at every T2/T3 step. Each tool is invoked through FastMCP's call_tool
so the test mirrors what an LLM agent would do.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app
from closegate_engine.store import db as dbmod
from closegate_engine.workflows.ap_three_way.mcp_tools import payment_run_digest
from closegate_engine.workflows.ap_three_way.models import (
    GoodsReceipt,
    GRLine,
    Invoice,
    InvoiceState,
    PaymentRun,
    PaymentRunState,
    POLine,
    POState,
    PurchaseOrder,
    VendorMaster,
)
from closegate_engine.workflows.ap_three_way.repos import (
    GoodsReceiptRepo,
    InvoiceRepo,
    PaymentRunRepo,
    POrepo,
    VendorMasterRepo,
)
from mcp.types import CallToolResult

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ap_app(seeded_db: EngineSettings, spec: MatchingSpec):
    app, service = build_app(settings=seeded_db, spec=spec)
    return app, service, seeded_db


def _seed_ap_baseline(settings: EngineSettings) -> dict:
    """Pre-populate the DB with one vendor + PO + GR ready for an invoice."""
    cx = dbmod.connect(settings.db_path)
    try:
        vm = VendorMaster(
            vendor_id="V-ACME",
            name="Acme Cloud",
            bank_iban="GB29NWBK60161331926819",
        )
        po_line = POLine(
            line_no=1,
            sku="CLOUD-COMPUTE-XL",
            description="Compute units",
            quantity=Decimal("100"),
            unit_price=Decimal("12.50"),
            currency="USD",
            total=Decimal("1250.00"),
        )
        po = PurchaseOrder(
            po_id="PO-2026-01",
            vendor_id="V-ACME",
            vendor_name="Acme Cloud",
            issued_at=datetime(2026, 4, 1, tzinfo=UTC),
            requested_by="human:alice",
            approved_by="human:bob",
            state=POState.APPROVED,
            lines=[po_line],
            currency="USD",
            total=Decimal("1250.00"),
            entity_id="us-parent",
        )
        gr_line = GRLine(
            line_no=1,
            po_line_no=1,
            sku="CLOUD-COMPUTE-XL",
            quantity_received=Decimal("100"),
        )
        gr = GoodsReceipt(
            gr_id="GR-2026-04-001",
            po_id="PO-2026-01",
            received_at=datetime(2026, 4, 15, tzinfo=UTC),
            received_by="human:carol",
            lines=[gr_line],
        )
        with dbmod.tx(cx):
            VendorMasterRepo.upsert(cx, vm)
            POrepo.upsert(cx, po)
            GoodsReceiptRepo.upsert(cx, gr)
    finally:
        cx.close()
    return {"vendor": vm, "po": po, "gr": gr}


def _invoice_payload(*, invoice_id: str = "INV-001") -> dict:
    """A clean invoice that should match all three legs."""
    return {
        "invoice_id": invoice_id,
        "vendor_id": "V-ACME",
        "vendor_name": "Acme Cloud",
        "po_id": "PO-2026-01",
        "invoice_number": invoice_id,
        "invoice_date": "2026-04-20T00:00:00+00:00",
        "due_date": "2026-05-20T00:00:00+00:00",
        "state": "RECEIVED",
        "lines": [
            {
                "line_no": 1,
                "po_line_no": 1,
                "sku": "CLOUD-COMPUTE-XL",
                "description": "Compute units",
                "quantity": "100",
                "unit_price": "12.50",
                "currency": "USD",
                "total": "1250.00",
            }
        ],
        "currency": "USD",
        "total": "1250.00",
        "bank_iban": "GB29NWBK60161331926819",
        "entity_id": "us-parent",
    }


async def _call_json(app, tool_name: str, args: dict) -> dict:
    result = await app.call_tool(tool_name, args)
    if isinstance(result, CallToolResult):
        # Tool errors come back as isError results carrying {"error", "error_code"}.
        assert result.structured_content is not None
        return result.structured_content
    if isinstance(result, tuple) and len(result) == 2:
        _content, structured = result
        if isinstance(structured, dict):
            return structured
        if _content and hasattr(_content[0], "text"):
            return json.loads(_content[0].text)
    if isinstance(result, list) and result and hasattr(result[0], "text"):
        return json.loads(result[0].text)
    raise AssertionError(f"unexpected call_tool result shape: {type(result)} {result!r}")


# ---------------------------------------------------------------------------
# Surface — schema must NOT include actor_id
# ---------------------------------------------------------------------------


async def test_ap_tools_do_not_expose_actor_id(ap_app):
    app, _service, _settings = ap_app
    tools = await app.list_tools()
    for t in tools:
        if not t.name.startswith("ap_"):
            continue
        params = (t.input_schema or {}).get("properties", {})
        assert "actor_id" not in params, f"AP tool {t.name} exposes actor_id"


# ---------------------------------------------------------------------------
# T0 path
# ---------------------------------------------------------------------------


async def test_ingest_then_match_three_way_returns_ok(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")

    ingest = await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    assert ingest["invoice"]["invoice_id"] == "INV-001"

    matched = await _call_json(app, "ap_match_three_way", {"invoice_id": "INV-001"})
    assert matched["match"]["outcome"] == "OK"
    assert matched["match"]["po_id"] == "PO-2026-01"


async def test_match_three_way_detects_vendor_bank_change(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")

    payload = _invoice_payload(invoice_id="INV-BANK-CHANGE")
    payload["bank_iban"] = "DE89370400440532013000"  # different from vendor master
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": payload})

    matched = await _call_json(app, "ap_match_three_way", {"invoice_id": "INV-BANK-CHANGE"})
    assert matched["match"]["outcome"] == "VENDOR_BANK_CHANGE"


# ---------------------------------------------------------------------------
# T2 SoD enforcement
# ---------------------------------------------------------------------------


async def test_invoice_approval_blocked_when_actor_equals_po_requestor(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})

    # PO.requested_by is human:alice — alice approving her own invoice violates SoD.
    auth.set_actor_id("human:alice")
    out = await _call_json(
        app,
        "ap_approve_invoice_for_payment",
        {
            "invoice_id": "INV-001",
            "rationale": "approving my own invoice should fail",
        },
    )
    assert out["requires_human_approval"] is True
    assert out["policy_violation"]["reason"] == "approver_equals_requestor"
    assert out["policy_violation"]["tier"] == "T2"


async def test_invoice_approval_passes_for_distinct_actor(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})

    auth.set_actor_id("human:bob")
    out = await _call_json(
        app,
        "ap_approve_invoice_for_payment",
        {
            "invoice_id": "INV-001",
            "rationale": "matched, approved",
        },
    )
    assert out["state"] == InvoiceState.APPROVED_FOR_PAYMENT.value
    assert out["approved_by"] == "human:bob"


# ---------------------------------------------------------------------------
# T3 dual-HITL
# ---------------------------------------------------------------------------


async def test_payment_run_submission_enforces_three_distinct_actors(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    # Ingest + approve invoice (alice requests; bob approves).
    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    auth.set_actor_id("human:bob")
    await _call_json(
        app, "ap_approve_invoice_for_payment", {"invoice_id": "INV-001", "rationale": "ok"}
    )

    # Carol proposes the payment run.
    auth.set_actor_id("human:carol")
    proposed = await _call_json(
        app,
        "ap_propose_payment_run",
        {
            "invoice_ids": ["INV-001"],
        },
    )
    pr_id = proposed["payment_run"]["payment_run_id"]
    assert proposed["payment_run"]["state"] == PaymentRunState.DRAFT.value

    # Carol approving her own draft → SoD violation.
    blocked = await _call_json(
        app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "approve my own"}
    )
    assert blocked["policy_violation"]["reason"] == "approver_equals_requestor"

    # Dave (distinct) approves.
    auth.set_actor_id("human:dave")
    approved = await _call_json(
        app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "looks good"}
    )
    assert approved["payment_run"]["state"] == PaymentRunState.APPROVED.value

    # Dave (approver) trying to also submit → T3 SoD violation.
    blocked2 = await _call_json(
        app, "ap_submit_payment_run", {"payment_run_id": pr_id, "rationale": "submit own approval"}
    )
    assert blocked2["policy_violation"]["tier"] == "T3"
    assert blocked2["policy_violation"]["reason"] == "payer_overlaps_requestor_or_approver"

    # Carol (requestor) trying to submit → also T3 violation.
    auth.set_actor_id("human:carol")
    blocked3 = await _call_json(
        app,
        "ap_submit_payment_run",
        {"payment_run_id": pr_id, "rationale": "submit my own request"},
    )
    assert blocked3["policy_violation"]["tier"] == "T3"

    # Eve (third distinct actor) submits successfully.
    auth.set_actor_id("human:eve")
    submitted = await _call_json(
        app, "ap_submit_payment_run", {"payment_run_id": pr_id, "rationale": "all checks pass"}
    )
    assert submitted["payment_run"]["state"] == PaymentRunState.SUBMITTED.value
    assert submitted["payment_run"]["submitted_by"] == "human:eve"


# ---------------------------------------------------------------------------
# Coding flow
# ---------------------------------------------------------------------------


async def test_propose_then_confirm_invoice_coding(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})

    proposed = await _call_json(app, "ap_propose_invoice_coding", {"invoice_id": "INV-001"})
    assert proposed["invoice_id"] == "INV-001"
    assert len(proposed["proposed_codings"]) == 1

    auth.set_actor_id("human:bob")
    confirmed = await _call_json(
        app,
        "ap_confirm_invoice_coding",
        {"invoice_id": "INV-001", "rationale": "categorized to 6010 cloud-compute"},
    )
    assert confirmed["state"] == InvoiceState.CODED.value
    assert confirmed["confirmed_by"] == "human:bob"


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


async def test_payment_run_rejects_mixed_currencies(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    payload_usd = _invoice_payload(invoice_id="INV-USD")
    payload_eur = _invoice_payload(invoice_id="INV-EUR")
    payload_eur["currency"] = "EUR"
    for line in payload_eur["lines"]:
        line["currency"] = "EUR"

    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": payload_usd})
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": payload_eur})

    auth.set_actor_id("human:bob")
    for iid in ("INV-USD", "INV-EUR"):
        await _call_json(
            app, "ap_approve_invoice_for_payment", {"invoice_id": iid, "rationale": "ok"}
        )

    auth.set_actor_id("human:carol")
    out = await _call_json(
        app,
        "ap_propose_payment_run",
        {
            "invoice_ids": ["INV-USD", "INV-EUR"],
        },
    )
    assert "error" in out
    assert "currency" in out["error"].lower()


async def test_llm_actor_cannot_approve_or_submit_payments(ap_app):
    """T2/T3 AP decisions require a human actor (defense in depth)."""
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    blocked = await _call_json(
        app, "ap_approve_invoice_for_payment", {"invoice_id": "INV-001", "rationale": "ok"}
    )
    assert blocked["requires_human_approval"] is True
    assert blocked["policy_violation"]["reason"] == "llm_actor_requires_human"
    assert blocked["policy_violation"]["tier"] == "T2"

    # A human approves and proposes; the LLM still cannot approve or submit the run.
    auth.set_actor_id("human:bob")
    await _call_json(
        app, "ap_approve_invoice_for_payment", {"invoice_id": "INV-001", "rationale": "ok"}
    )
    auth.set_actor_id("human:carol")
    pr_id = (await _call_json(app, "ap_propose_payment_run", {"invoice_ids": ["INV-001"]}))[
        "payment_run"
    ]["payment_run_id"]
    auth.set_actor_id("llm:agent")
    blocked = await _call_json(
        app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "r"}
    )
    assert blocked["policy_violation"]["reason"] == "llm_actor_requires_human"
    auth.set_actor_id("human:dave")
    await _call_json(app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "r"})
    auth.set_actor_id("llm:agent")
    blocked = await _call_json(
        app, "ap_submit_payment_run", {"payment_run_id": pr_id, "rationale": "r"}
    )
    assert blocked["policy_violation"]["reason"] == "llm_actor_requires_human"
    assert blocked["policy_violation"]["tier"] == "T3"


def test_payment_run_digest_stability_and_sensitivity():
    now = datetime(2027, 1, 1, tzinfo=UTC)
    inv_a = Invoice(
        invoice_id="INV-A",
        vendor_id="V1",
        vendor_name="Acme",
        invoice_number="A-1",
        invoice_date=now,
        currency="USD",
        total=Decimal("100.00"),
    )
    inv_b = Invoice(
        invoice_id="INV-B",
        vendor_id="V2",
        vendor_name="Beta",
        invoice_number="B-1",
        invoice_date=now,
        currency="USD",
        total=Decimal("250.50"),
    )
    run = PaymentRun(
        payment_run_id="PR-1",
        invoice_ids=["INV-A", "INV-B"],
        requested_by="human:carol",
        total_amount=Decimal("350.50"),
        currency="USD",
    )
    d1 = payment_run_digest(run, [inv_a, inv_b])
    d2 = payment_run_digest(run, [inv_b, inv_a])
    assert d1 == d2  # Lookup order does not change digest; run.invoice_ids order does.

    reordered = run.model_copy(update={"invoice_ids": ["INV-B", "INV-A"]})
    assert payment_run_digest(reordered, [inv_a, inv_b]) != d1

    tampered_inv = inv_a.model_copy(update={"total": Decimal("100.01")})
    assert payment_run_digest(run, [tampered_inv, inv_b]) != d1


async def test_submit_refuses_tampered_payment_run_and_voids_approval(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    auth.set_actor_id("human:bob")
    await _call_json(
        app, "ap_approve_invoice_for_payment", {"invoice_id": "INV-001", "rationale": "ok"}
    )
    auth.set_actor_id("human:carol")
    pr_id = (await _call_json(app, "ap_propose_payment_run", {"invoice_ids": ["INV-001"]}))[
        "payment_run"
    ]["payment_run_id"]
    auth.set_actor_id("human:dave")
    approved = await _call_json(
        app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "approved"}
    )
    approved_digest = approved["payment_run"]["approved_digest"]
    assert approved_digest

    # Tamper with the invoice amount behind the run after approval.
    cx = dbmod.connect(settings.db_path)
    try:
        inv = InvoiceRepo.get(cx, "INV-001")
        assert inv is not None
        inv.total = inv.total + Decimal("1.00")
        InvoiceRepo.upsert(cx, inv)
        cx.commit()
    finally:
        cx.close()

    auth.set_actor_id("human:eve")
    refused = await _call_json(
        app, "ap_submit_payment_run", {"payment_run_id": pr_id, "rationale": "submit"}
    )
    assert refused["requires_human_approval"] is True
    assert refused["policy_violation"]["reason"] == "approval_does_not_match_run"

    cx = dbmod.connect(settings.db_path)
    try:
        pr = PaymentRunRepo.get(cx, pr_id)
        assert pr is not None
        assert pr.state == PaymentRunState.DRAFT
        assert pr.approved_by is None
        assert pr.approved_digest is None
        assert pr.submitted_by is None
        row = cx.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type = 'PAYMENT_RUN_SUBMIT_REFUSED' "
            "AND json_extract(payload_json, '$.payment_run_id') = ?",
            (pr_id,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload_json"])
        assert payload["reason"] == "approval_does_not_match_run"
        assert payload["approved_digest"] == approved_digest
        assert payload["current_digest"] != approved_digest
    finally:
        cx.close()


async def test_submit_refuses_legacy_approval_without_digest(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    auth.set_actor_id("human:bob")
    await _call_json(
        app, "ap_approve_invoice_for_payment", {"invoice_id": "INV-001", "rationale": "ok"}
    )
    auth.set_actor_id("human:carol")
    pr_id = (await _call_json(app, "ap_propose_payment_run", {"invoice_ids": ["INV-001"]}))[
        "payment_run"
    ]["payment_run_id"]
    auth.set_actor_id("human:dave")
    await _call_json(
        app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "approved"}
    )

    # Simulate a run approved before MI-24 digests existed.
    cx = dbmod.connect(settings.db_path)
    try:
        pr = PaymentRunRepo.get(cx, pr_id)
        assert pr is not None
        pr.approved_digest = None
        PaymentRunRepo.upsert(cx, pr)
        cx.commit()
    finally:
        cx.close()

    auth.set_actor_id("human:eve")
    refused = await _call_json(
        app, "ap_submit_payment_run", {"payment_run_id": pr_id, "rationale": "submit"}
    )
    assert refused["policy_violation"]["reason"] == "approval_does_not_match_run"

    cx = dbmod.connect(settings.db_path)
    try:
        pr = PaymentRunRepo.get(cx, pr_id)
        assert pr is not None
        assert pr.state == PaymentRunState.DRAFT
        assert pr.approved_by is None
        row = cx.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type = 'PAYMENT_RUN_SUBMIT_REFUSED' "
            "AND json_extract(payload_json, '$.payment_run_id') = ?",
            (pr_id,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload_json"])
        assert payload["approved_digest"] is None
        assert payload["current_digest"]
    finally:
        cx.close()


async def test_submit_unchanged_records_recomputable_audit_digest(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)

    auth.set_actor_id("llm:agent")
    await _call_json(app, "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    auth.set_actor_id("human:bob")
    await _call_json(
        app, "ap_approve_invoice_for_payment", {"invoice_id": "INV-001", "rationale": "ok"}
    )
    auth.set_actor_id("human:carol")
    pr_id = (await _call_json(app, "ap_propose_payment_run", {"invoice_ids": ["INV-001"]}))[
        "payment_run"
    ]["payment_run_id"]
    auth.set_actor_id("human:dave")
    approved = await _call_json(
        app, "ap_approve_payment_run", {"payment_run_id": pr_id, "rationale": "approved"}
    )
    auth.set_actor_id("human:eve")
    submitted = await _call_json(
        app, "ap_submit_payment_run", {"payment_run_id": pr_id, "rationale": "submit"}
    )
    assert submitted["payment_run"]["state"] == PaymentRunState.SUBMITTED.value

    cx = dbmod.connect(settings.db_path)
    try:
        row = cx.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type = 'PAYMENT_RUN_SUBMITTED' "
            "AND json_extract(payload_json, '$.payment_run_id') = ?",
            (pr_id,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload_json"])
        canonical = json.dumps(
            payload["resolved_action"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        recomputed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        assert payload["approved_digest"] == approved["payment_run"]["approved_digest"]
        assert payload["current_digest"] == recomputed
        assert payload["approved_digest"] == recomputed
    finally:
        cx.close()
