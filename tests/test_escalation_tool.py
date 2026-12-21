"""End-to-end tests for the M2.6 escalation flow."""

from __future__ import annotations

import json
import sqlite3

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import EscalationRepo
from mcp.types import CallToolResult


@pytest.fixture
def esc_app(seeded_db: EngineSettings, spec: MatchingSpec):
    app, service = build_app(settings=seeded_db, spec=spec)
    return app, service, seeded_db


async def _call_json(app, tool: str, args: dict) -> dict:
    result = await app.call_tool(tool, args)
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
    raise AssertionError("unexpected call_tool result shape")


async def _any_match_id(app, settings: EngineSettings) -> str:
    """Run a recon pass to populate matches, then return one match id.

    Preserves the caller's actor id — the test sets it for the action under
    test; this helper must not clobber it.
    """
    from closegate_engine.store.repos import MatchRepo

    caller_actor = auth.get_actor_id()
    try:
        auth.set_actor_id("engine:v1")
        await app.call_tool("run_recon_pass", {})
    finally:
        auth.set_actor_id(caller_actor)
    cx = dbmod.connect(settings.db_path)
    try:
        ms = MatchRepo.list_all(cx)
    finally:
        cx.close()
    assert ms, "recon pass must produce at least one match"
    return ms[0].id


# ---------------------------------------------------------------------------
# Surface
# ---------------------------------------------------------------------------


async def test_escalate_and_list_tools_are_exposed(esc_app):
    app, _service, _settings = esc_app
    tools = await app.list_tools()
    names = {t.name for t in tools}
    assert "escalate_match" in names
    assert "list_pending_escalations" in names


# ---------------------------------------------------------------------------
# Happy path: escalate → row + audit + outbox
# ---------------------------------------------------------------------------


async def test_escalate_records_row_audit_and_outbox(esc_app):
    app, _service, settings = esc_app
    auth.set_actor_id("human:alice")
    mid = await _any_match_id(app, settings)

    out = await _call_json(
        app,
        "escalate_match",
        {
            "match_id": mid,
            "reason": "amount is unusual for this vendor",
            "escalated_to": "human:bob",
        },
    )
    assert out["match_id"] == mid
    assert out["escalated_by"] == "human:alice"
    assert out["escalated_to"] == "human:bob"
    assert out["status"] == "PENDING"

    # Row persisted.
    cx = dbmod.connect(settings.db_path)
    try:
        rows = EscalationRepo.list_for_match(cx, mid)
        assert len(rows) == 1
        assert rows[0]["escalated_by"] == "human:alice"
        assert rows[0]["status"] == "PENDING"

        # Audit row exists.
        audit_rows = cx.execute(
            "SELECT event_type, rationale, payload_json "
            "FROM audit_events WHERE event_type='MATCH_ESCALATED' AND match_id=?",
            (mid,),
        ).fetchall()
        assert len(audit_rows) == 1
        assert "unusual" in audit_rows[0]["rationale"]
        payload = json.loads(audit_rows[0]["payload_json"])
        assert payload["escalated_to"] == "human:bob"

        # Outbox event queued for chat-side delivery.
        outbox_rows = cx.execute(
            "SELECT event_type, payload FROM outbox WHERE event_type='escalation.notify'",
        ).fetchall()
        assert len(outbox_rows) == 1
        ob = json.loads(outbox_rows[0]["payload"])
        assert ob["match_id"] == mid
        assert ob["escalated_to"] == "human:bob"
    finally:
        cx.close()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


async def test_escalate_rejects_self_assignment(esc_app):
    """SoD: an actor cannot escalate a match to themselves."""
    app, _service, settings = esc_app
    auth.set_actor_id("human:alice")
    mid = await _any_match_id(app, settings)

    out = await _call_json(
        app,
        "escalate_match",
        {
            "match_id": mid,
            "reason": "trying to self-route",
            "escalated_to": "human:alice",
        },
    )
    assert "error" in out
    assert "self" in out["error"].lower()


async def test_escalate_requires_reason(esc_app):
    app, _service, settings = esc_app
    auth.set_actor_id("human:alice")
    mid = await _any_match_id(app, settings)
    out = await _call_json(
        app,
        "escalate_match",
        {
            "match_id": mid,
            "reason": "   ",
            "escalated_to": "human:bob",
        },
    )
    assert "error" in out
    assert "reason" in out["error"].lower()


async def test_escalate_unknown_match_returns_error(esc_app):
    app, _service, _settings = esc_app
    auth.set_actor_id("human:alice")
    out = await _call_json(
        app,
        "escalate_match",
        {
            "match_id": "MATCH-NOPE",
            "reason": "investigating",
            "escalated_to": "human:bob",
        },
    )
    assert "error" in out
    assert "not found" in out["error"].lower()


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


async def test_list_pending_filters_by_addressee(esc_app):
    app, _service, settings = esc_app
    auth.set_actor_id("human:alice")
    mid = await _any_match_id(app, settings)

    await _call_json(
        app,
        "escalate_match",
        {
            "match_id": mid,
            "reason": "for bob",
            "escalated_to": "human:bob",
        },
    )

    out = await _call_json(app, "list_pending_escalations", {"escalated_to": "human:bob"})
    assert out["total"] == 1
    assert out["items"][0]["match_id"] == mid

    # Filtering to a different approver returns nothing.
    out2 = await _call_json(app, "list_pending_escalations", {"escalated_to": "human:charlie"})
    assert out2["total"] == 0


async def test_list_pending_no_filter_returns_all(esc_app):
    app, _service, settings = esc_app
    auth.set_actor_id("human:alice")
    mid = await _any_match_id(app, settings)

    await _call_json(
        app,
        "escalate_match",
        {
            "match_id": mid,
            "reason": "broadcast",
            "escalated_to": None,
        },
    )

    out = await _call_json(app, "list_pending_escalations", {"escalated_to": None})
    assert out["total"] >= 1


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def test_escalation_repo_resolves_pending(seeded_db: EngineSettings):
    cx = dbmod.connect(seeded_db.seed_dir.parent / "data" / "_t.db" if False else seeded_db.db_path)
    try:
        # Need a match to reference — pick one from the seed.
        from closegate_engine.store.repos import MatchRepo

        ms = MatchRepo.list_all(cx)
        if not ms:
            pytest.skip("no matches in seed")
        mid = ms[0].id

        EscalationRepo.insert(
            cx,
            escalation_id="E-001",
            match_id=mid,
            escalated_by="human:alice",
            escalated_to="human:bob",
            reason="x",
        )
        EscalationRepo.resolve(cx, "E-001", status="RESOLVED_CONFIRM", resolved_by="human:bob")
        rows = cx.execute(
            "SELECT status, resolved_by FROM escalations WHERE id='E-001'",
        ).fetchall()
        assert rows[0]["status"] == "RESOLVED_CONFIRM"
        assert rows[0]["resolved_by"] == "human:bob"
    finally:
        cx.close()


def test_escalation_repo_rejects_invalid_status():
    with pytest.raises(ValueError, match="invalid escalation resolution"):
        EscalationRepo.resolve(
            sqlite3.connect(":memory:"),
            "E-1",
            status="MAYBE_LATER",
            resolved_by="x",
        )
