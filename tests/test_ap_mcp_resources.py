"""Tests for the M3.5 AP MCP resources."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app
from closegate_engine.store import db as dbmod
from closegate_engine.workflows.ap_three_way.models import (
    GoodsReceipt,
    GRLine,
    InvoiceState,
    POLine,
    POState,
    PurchaseOrder,
    VendorMaster,
)
from closegate_engine.workflows.ap_three_way.repos import (
    GoodsReceiptRepo,
    POrepo,
    VendorMasterRepo,
)
from mcp.types import CallToolResult


@pytest.fixture
def ap_app(seeded_db: EngineSettings, spec: MatchingSpec):
    app, service = build_app(settings=seeded_db, spec=spec)
    return app, service, seeded_db


def _seed_ap_baseline(settings: EngineSettings, *, with_invoice: bool = True) -> None:
    cx = dbmod.connect(settings.db_path)
    try:
        vm = VendorMaster(vendor_id="V-ACME", name="Acme Cloud", bank_iban="GB29NWBK60161331926819")
        po_line = POLine(
            line_no=1,
            sku="CC-XL",
            description="Compute",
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
            state=POState.APPROVED,
            lines=[po_line],
            currency="USD",
            total=Decimal("1250.00"),
            entity_id="us-parent",
        )
        gr = GoodsReceipt(
            gr_id="GR-2026-04-001",
            po_id="PO-2026-01",
            received_at=datetime(2026, 4, 15, tzinfo=UTC),
            received_by="human:carol",
            lines=[GRLine(line_no=1, po_line_no=1, sku="CC-XL", quantity_received=Decimal("100"))],
        )
        with dbmod.tx(cx):
            VendorMasterRepo.upsert(cx, vm)
            POrepo.upsert(cx, po)
            GoodsReceiptRepo.upsert(cx, gr)
    finally:
        cx.close()


async def _ingest(app, payload: dict) -> dict:
    """Helper: ingest an invoice via the AP MCP tool, return the structured result."""
    result = await app.call_tool("ap_ingest_invoice", {"invoice_payload": payload})
    if isinstance(result, CallToolResult) and isinstance(result.structured_content, dict):
        return result.structured_content
    if isinstance(result, tuple) and len(result) == 2:
        _content, structured = result
        if isinstance(structured, dict):
            return structured
        if _content and hasattr(_content[0], "text"):
            return json.loads(_content[0].text)
    raise AssertionError("unexpected result shape")


def _invoice_payload(invoice_id: str = "INV-001", **overrides) -> dict:
    base = {
        "invoice_id": invoice_id,
        "vendor_id": "V-ACME",
        "vendor_name": "Acme Cloud",
        "po_id": "PO-2026-01",
        "invoice_number": invoice_id,
        "invoice_date": "2026-04-20T00:00:00+00:00",
        "state": "RECEIVED",
        "lines": [
            {
                "line_no": 1,
                "po_line_no": 1,
                "sku": "CC-XL",
                "description": "Compute",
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
    base.update(overrides)
    return base


async def _read_json(app, uri: str) -> dict:
    contents = await app.read_resource(uri)
    if isinstance(contents, list):
        text = "\n".join(c.content for c in contents)
    else:
        text = getattr(contents, "content", str(contents))
    return json.loads(text)


# ---------------------------------------------------------------------------
# Surface
# ---------------------------------------------------------------------------


async def test_ap_resources_registered(ap_app):
    app, _service, _settings = ap_app
    resources = await app.list_resources()
    uris = {str(r.uri) for r in resources}
    assert "ap://summary" in uris
    assert "ap://invoices" in uris

    templates = await app.list_resource_templates()
    template_uris = {t.uri_template for t in templates}
    assert "ap://invoice/{invoice_id}" in template_uris


# ---------------------------------------------------------------------------
# ap://summary
# ---------------------------------------------------------------------------


async def test_summary_shape_with_no_data(ap_app):
    app, _service, _settings = ap_app
    out = await _read_json(app, "ap://summary")
    assert "counts_by_kind_and_state" in out
    assert "match_outcomes" in out
    assert out["total_invoices"] == 0
    assert out["total_matches"] == 0


async def test_summary_counts_after_ingest_and_match(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")

    await _ingest(app, _invoice_payload())
    await app.call_tool("ap_match_three_way", {"invoice_id": "INV-001"})

    out = await _read_json(app, "ap://summary")
    assert out["total_invoices"] == 1
    assert out["total_matches"] == 1
    assert out["match_outcomes"]["OK"] == 1


# ---------------------------------------------------------------------------
# ap://invoices
# ---------------------------------------------------------------------------


async def test_invoices_lists_with_match_outcome_joined(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")

    await _ingest(app, _invoice_payload(invoice_id="INV-OK"))
    await _ingest(app, _invoice_payload(invoice_id="INV-NO-MATCH"))
    await app.call_tool("ap_match_three_way", {"invoice_id": "INV-OK"})

    out = await _read_json(app, "ap://invoices")
    assert out["total"] == 2
    by_id = {item["invoice_id"]: item for item in out["items"]}

    matched = by_id["INV-OK"]
    assert matched["latest_match"]["outcome"] == "OK"
    assert matched["state"] == InvoiceState.RECEIVED.value
    assert matched["total"] == "1250.00"  # Decimal-as-string

    unmatched = by_id["INV-NO-MATCH"]
    assert unmatched["latest_match"] is None


async def test_invoices_amount_is_decimal_string(ap_app):
    """Wire-format discipline: amounts are strings, never JSON numbers."""
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")
    await _ingest(app, _invoice_payload(total="1250.00"))

    out = await _read_json(app, "ap://invoices")
    item = out["items"][0]
    assert isinstance(item["total"], str)
    assert item["total"] == "1250.00"


# ---------------------------------------------------------------------------
# ap://invoice/{id} — the diff-view payload
# ---------------------------------------------------------------------------


async def test_invoice_detail_returns_full_three_way_payload(ap_app):
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")
    await _ingest(app, _invoice_payload())
    await app.call_tool("ap_match_three_way", {"invoice_id": "INV-001"})

    out = await _read_json(app, "ap://invoice/INV-001")
    assert out["invoice"]["invoice_id"] == "INV-001"
    assert out["purchase_order"]["po_id"] == "PO-2026-01"
    assert len(out["goods_receipts"]) == 1
    assert out["vendor_master"]["vendor_id"] == "V-ACME"
    assert out["latest_match"]["outcome"] == "OK"
    assert len(out["match_history"]) == 1


async def test_invoice_detail_404_for_unknown(ap_app):
    app, _service, _settings = ap_app
    out = await _read_json(app, "ap://invoice/INV-NOPE")
    assert "error" in out
    assert "INV-NOPE" in out["error"]


async def test_invoice_detail_handles_missing_po(ap_app):
    """Invoices with no PO surface that gap clearly (PO_NOT_FOUND outcome flow)."""
    app, _service, settings = ap_app
    _seed_ap_baseline(settings)
    auth.set_actor_id("llm:agent")

    payload = _invoice_payload(invoice_id="INV-NO-PO")
    payload["po_id"] = "PO-DOES-NOT-EXIST"
    await _ingest(app, payload)
    await app.call_tool("ap_match_three_way", {"invoice_id": "INV-NO-PO"})

    out = await _read_json(app, "ap://invoice/INV-NO-PO")
    assert out["invoice"]["invoice_id"] == "INV-NO-PO"
    assert out["purchase_order"] is None
    assert out["goods_receipts"] == []
    assert out["latest_match"]["outcome"] == "PO_NOT_FOUND"
