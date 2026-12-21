"""MCP integration tests.

In-process tests using FastMCP's call_tool / read_resource. Verifies:
- Actor identity flows from auth.actor_id_var to tool handlers without ever
  appearing as a tool parameter.
- Policy violations come back as structured envelopes carrying verbatim
  rule_text and rule_source.
- The full surface (tools + resources) is registered.
"""

from __future__ import annotations

import json

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.domain.models import MatchState
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app
from mcp.types import CallToolResult


@pytest.fixture
def mcp_app(seeded_db: EngineSettings, spec: MatchingSpec):
    """Build a FastMCP app pointing at the per-test seeded DB."""
    app, service = build_app(settings=seeded_db, spec=spec)
    return app, service


async def _call_json(app, tool_name: str, args: dict) -> dict:
    """Call a tool and return its structured-result dict.

    FastMCP.call_tool returns a tuple (content_blocks, structured_result_dict).
    For tools that return a Python dict, the structured part is exactly that
    dict — preferred over reparsing the TextContent JSON.
    """
    result = await app.call_tool(tool_name, args)
    if isinstance(result, CallToolResult):
        # Tool errors come back as isError results carrying {"error", "error_code"}.
        assert result.structured_content is not None
        return result.structured_content
    if isinstance(result, tuple) and len(result) == 2:
        _content, structured = result
        if isinstance(structured, dict):
            return structured
        # Fall back to text JSON.
        if _content and hasattr(_content[0], "text"):
            return json.loads(_content[0].text)
    if isinstance(result, list) and result and hasattr(result[0], "text"):
        return json.loads(result[0].text)
    raise AssertionError(f"unexpected call_tool result shape: {type(result)} {result!r}")


async def _read_json(app, uri: str) -> dict:
    contents = await app.read_resource(uri)
    if isinstance(contents, list):
        text = "\n".join(c.content for c in contents)
    else:
        text = getattr(contents, "content", str(contents))
    return json.loads(text)


# === Tool surface =============================================================


async def test_tool_surface_matches_design(mcp_app):
    app, _service = mcp_app
    tools = await app.list_tools()
    names = {t.name for t in tools}
    assert names == {
        "run_recon_pass",
        "propose_match",
        "confirm_match",
        "reject_match",
        "flag_exception",
        "investigate_exception",
        "generate_close_summary",
        "query_audit",
        # M2.6: escalation
        "escalate_match",
        "list_pending_escalations",
        "resolve_escalation",
        # M3.1: AP 3-way match tools
        "ap_ingest_invoice",
        "ap_propose_invoice_coding",
        "ap_match_three_way",
        "ap_confirm_invoice_coding",
        "ap_approve_invoice_for_payment",
        "ap_propose_payment_run",
        "ap_approve_payment_run",
        "ap_submit_payment_run",
    }


async def test_no_tool_accepts_actor_id_param(mcp_app):
    """SoD discipline: actor identity comes from transport, never a payload field."""
    app, _service = mcp_app
    tools = await app.list_tools()
    for t in tools:
        params = (t.input_schema or {}).get("properties", {})
        assert "actor_id" not in params, f"tool {t.name} exposes actor_id"
        assert "actor" not in params, f"tool {t.name} exposes actor"


async def test_resource_surface(mcp_app):
    app, _service = mcp_app
    resources = await app.list_resources()
    uris = {str(r.uri) for r in resources}
    assert {"recon://status", "recon://policy", "recon://exceptions", "recon://audit"} <= uris

    templates = await app.list_resource_templates()
    template_uris = {t.uri_template for t in templates}
    assert {
        "recon://exceptions/{offset}",
        "recon://matches/{state}",
        "recon://entry/{entry_id}",
        "recon://match/{match_id}",
        "recon://audit/match/{match_id}",
    } <= template_uris


# === Actor identity threading =================================================


async def test_tool_call_without_actor_raises(mcp_app):
    """No actor in env or context -> tool errors out (FastMCP raises ToolError)."""
    app, _service = mcp_app
    auth.set_actor_id(None)
    import os

    saved = os.environ.pop("CLOSEGATE_ACTOR_ID", None)
    try:
        from mcp.server.mcpserver.exceptions import ToolError

        with pytest.raises(ToolError, match="No actor identity"):
            await app.call_tool("run_recon_pass", {})
    finally:
        if saved:
            os.environ["CLOSEGATE_ACTOR_ID"] = saved


async def test_engine_actor_runs_recon_pass(mcp_app):
    app, _service = mcp_app
    auth.set_actor_id("engine:v1")
    out = await _call_json(app, "run_recon_pass", {})
    assert out["matches_proposed"] > 0
    assert out["auto_confirmed"] >= 0


# === Policy violation envelopes ==============================================


async def test_above_threshold_engine_confirm_returns_approval_envelope(mcp_app):
    """Engine confirming over $10k returns requires_human_approval with verbatim text."""
    app, service = mcp_app
    # Run a recon as engine:v1 first.
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    # Find a pending match over the threshold that engine:auto-confirm couldn't auto-do.
    pending = [
        m
        for m in service.list_matches(state=MatchState.PROPOSED_MATCH.value)
        if m.amount_usd > service.policy.cap and m.match_type.value == "exact_match"
    ]
    target = pending[0]
    # Engine confirm path attempted via the auto-confirm actor (not the proposer).
    auth.set_actor_id("engine:auto-confirm")
    out = await _call_json(app, "confirm_match", {"match_id": target.id})
    assert out.get("requires_human_approval") is True
    pv = out["policy_violation"]
    assert pv["reason"] == "MATERIALITY_OVER_THRESHOLD"
    assert "Auto-confirm is NEVER permitted" in pv["rule_text"]
    assert "matching_spec.json#/constraint_hard_rules/" in pv["rule_source"]


async def test_sod_violation_returns_envelope_not_exception(mcp_app):
    """Same actor proposing and confirming returns policy_violation envelope."""
    app, service = mcp_app
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    pending = service.list_matches(state=MatchState.PROPOSED_MATCH.value)
    target = pending[0]
    # The proposer was engine:v1; reusing it should fail SoD.
    auth.set_actor_id("engine:v1")
    out = await _call_json(app, "confirm_match", {"match_id": target.id})
    assert "policy_violation" in out
    pv = out["policy_violation"]
    assert pv["reason"] == "SOD_SAME_ACTOR"
    assert "segregation of duties" in pv["rule_text"].lower()
    assert "matching_spec.json#/constraint_hard_rules/" in pv["rule_source"]


async def test_human_above_threshold_no_rationale_returns_violation(mcp_app):
    app, service = mcp_app
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    pending = [
        m
        for m in service.list_matches(state=MatchState.PROPOSED_MATCH.value)
        if m.amount_usd > service.policy.cap
    ]
    target = pending[0]
    auth.set_actor_id("human:demo-user")
    out = await _call_json(app, "confirm_match", {"match_id": target.id})
    pv = out["policy_violation"]
    assert pv["reason"] == "MISSING_RATIONALE"
    assert "rationale" in pv["rule_text"].lower()


async def test_human_above_threshold_with_rationale_succeeds(mcp_app):
    app, service = mcp_app
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    pending = [
        m
        for m in service.list_matches(state=MatchState.PROPOSED_MATCH.value)
        if m.amount_usd > service.policy.cap
    ]
    target = pending[0]
    auth.set_actor_id("human:demo-user")
    out = await _call_json(
        app,
        "confirm_match",
        {"match_id": target.id, "rationale": "month-end review verified"},
    )
    assert out["state"] == "CONFIRMED"
    assert out["match"]["id"] == target.id


async def test_llm_reject_above_threshold_returns_approval_envelope(mcp_app):
    """#85: an llm: actor rejecting above materiality gets an approval envelope;
    the match stays proposed."""
    app, service = mcp_app
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    target = next(
        m
        for m in service.list_matches(state=MatchState.PROPOSED_MATCH.value)
        if m.amount_usd > service.policy.cap
    )
    auth.set_actor_id("llm:sess-1")
    out = await _call_json(app, "reject_match", {"match_id": target.id, "rationale": "looks wrong"})
    assert out.get("requires_human_approval") is True
    assert out["policy_violation"]["reason"] in {
        "MATERIALITY_OVER_THRESHOLD",
        "ACCOUNT_FORCED_HUMAN",
    }
    assert out["match"]["state"] == "PROPOSED_MATCH"


# === Resources ================================================================


async def test_recon_status_resource_returns_kpis(mcp_app):
    app, _service = mcp_app
    auth.set_actor_id("engine:v1")
    out = await _read_json(app, "recon://status")
    assert "entries_by_state" in out
    assert "matches_by_state" in out
    assert "gl_total_exposure_usd" in out
    assert isinstance(out["oldest_open_gl_entries"], list)


async def test_recon_policy_resource_carries_verbatim_rules(mcp_app):
    app, _service = mcp_app
    out = await _read_json(app, "recon://policy")
    # Verbatim text must be byte-equal to the seed.
    from pathlib import Path

    raw = json.loads(
        (Path(__file__).resolve().parent.parent / "seed" / "matching_spec.json").read_text()
    )
    assert out["override_policy"] == raw["override_policy"]
    assert out["constraint_hard_rules"] == raw["constraint_hard_rules"]


async def test_recon_audit_resource_returns_recent_events(mcp_app):
    app, _service = mcp_app
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    out = await _read_json(app, "recon://audit")
    assert "items" in out
    assert len(out["items"]) > 0
    # Pipeline writes: MATCH_PROPOSED (×N) -> MATCH_CONFIRMED (×autos) -> APPROVAL_REQUIRED (×rest)
    # The recent-20 page tends to be all APPROVAL_REQUIRED on this dataset; the
    # important thing is that the resource returns audit events that include
    # the verbatim policy clauses on those records.
    types = {e["event_type"] for e in out["items"]}
    assert types & {"MATCH_PROPOSED", "MATCH_CONFIRMED", "APPROVAL_REQUIRED", "POLICY_VIOLATION"}
    # Approvals must carry the verbatim rule_text in their payload.
    approvals = [e for e in out["items"] if e["event_type"] == "APPROVAL_REQUIRED"]
    if approvals:
        sample = approvals[0]
        assert "rule_text" in sample["payload"]
        assert "rule_source" in sample["payload"]
        assert "matching_spec.json#/" in sample["payload"]["rule_source"]
