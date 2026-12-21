"""Phase A — M2 backend tests.

Covers the new additions across:
- ``recon://entities`` resource
- ``recon://kpi-history`` resource + ``MatchRepo.aggregate_by_period``
- ``NotifierDispatcher`` escalation routing + ``EscalationEnvelope``
- Slack / Teams ``notify_escalation`` scaffolds + card rendering
- ``resolve_escalation`` MCP tool (T1, SoD-gated)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app
from closegate_engine.notifiers import (
    ESCALATION_NOTIFY_EVENT,
    EscalationEnvelope,
    NotifierDispatcher,
    SlackNotifier,
    TeamsNotifier,
    escalation_to_payload,
    notifier_supports_escalation,
    payload_to_escalation,
)
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import MatchRepo
from closegate_engine.workers.outbox import DispatcherFailed
from mcp.types import CallToolResult

# ---------------------------------------------------------------------------
# Resource readers (async helpers)
# ---------------------------------------------------------------------------


async def _read_json(app, uri: str) -> dict:
    contents = await app.read_resource(uri)
    if isinstance(contents, list):
        text = "\n".join(c.content for c in contents)
    else:
        text = getattr(contents, "content", str(contents))
    return json.loads(text)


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


@pytest.fixture
def app(seeded_db: EngineSettings, spec: MatchingSpec):
    a, _service = build_app(settings=seeded_db, spec=spec)
    return a, seeded_db


# ---------------------------------------------------------------------------
# A1 — recon://entities
# ---------------------------------------------------------------------------


async def test_entities_resource_registered(app):
    a, _ = app
    resources = await a.list_resources()
    assert "recon://entities" in {str(r.uri) for r in resources}


async def test_entities_resource_returns_empty_when_file_absent(app):
    """Default seed has no entities.json — resource returns empty cleanly."""
    a, _ = app
    out = await _read_json(a, "recon://entities")
    assert out == {"total": 0, "items": []}


async def test_entities_resource_returns_parsed_file_when_present(
    seeded_db: EngineSettings,
    spec: MatchingSpec,
    tmp_path: Path,
):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "entities.json").write_text(
        json.dumps(
            [
                {"entity_id": "us", "name": "US Parent", "timezone": "America/New_York"},
                {"entity_id": "uk", "name": "UK Sub", "timezone": "Europe/London"},
            ]
        )
    )
    seeded_db.seed_dir = seed
    a, _ = build_app(settings=seeded_db, spec=spec)
    out = await _read_json(a, "recon://entities")
    assert out["total"] == 2
    assert {e["entity_id"] for e in out["items"]} == {"us", "uk"}


# ---------------------------------------------------------------------------
# A2 — recon://kpi-history + aggregate_by_period
# ---------------------------------------------------------------------------


async def test_kpi_history_resource_registered(app):
    a, _ = app
    resources = await a.list_resources()
    assert "recon://kpi-history" in {str(r.uri) for r in resources}


async def test_kpi_history_empty_with_no_matches(app):
    a, _ = app
    out = await _read_json(a, "recon://kpi-history")
    # No matches in the seeded DB yet (recon hasn't run).
    assert out["periods"] == []


async def test_kpi_history_returns_periods_after_recon_run(app):
    a, settings = app
    auth.set_actor_id("engine:v1")
    await _call_json(a, "run_recon_pass", {})

    out = await _read_json(a, "recon://kpi-history")
    assert isinstance(out["periods"], list)
    assert len(out["periods"]) >= 1
    p = out["periods"][0]
    assert {"period", "confirmed", "proposed", "exposure_usd"} <= set(p.keys())
    # period is YYYY-MM
    assert len(p["period"]) == 7 and p["period"][4] == "-"


def test_aggregate_by_period_orders_ascending(seeded_db: EngineSettings, spec: MatchingSpec):
    """Ascending order lets a left-to-right sparkline read chronologically."""
    cx = dbmod.connect(seeded_db.db_path)
    try:
        rows = MatchRepo.aggregate_by_period(cx, limit=6)
        periods = [r["period"] for r in rows]
        assert periods == sorted(periods)
    finally:
        cx.close()


def test_aggregate_by_period_limit_caps_result_count(seeded_db: EngineSettings):
    """The seed has 1 period, but the cap should be honored either way."""
    cx = dbmod.connect(seeded_db.db_path)
    try:
        rows = MatchRepo.aggregate_by_period(cx, limit=3)
        assert len(rows) <= 3
    finally:
        cx.close()


# ---------------------------------------------------------------------------
# A3 — EscalationEnvelope + dispatcher routing
# ---------------------------------------------------------------------------


def _esc_envelope(**overrides) -> EscalationEnvelope:
    base = dict(
        escalation_id="01HX2K8AY7M3KJTBNT5RGD0FZA",
        match_id="01HX2K8MATCH",
        workflow="reconciliation",
        escalated_by="human:alice",
        escalated_to="human:bob",
        reason="amount unusual for this vendor",
        deeplink_url="/matches/01HX2K8MATCH?escalation=01HX2K8AY7M3KJTBNT5RGD0FZA",
        amount=Decimal("42000.00"),
        currency="USD",
        created_at_utc=datetime(2026, 5, 16, 14, 30, tzinfo=UTC),
    )
    base.update(overrides)
    return EscalationEnvelope(**base)


def test_escalation_envelope_round_trips_through_payload():
    env = _esc_envelope()
    rebuilt = payload_to_escalation(escalation_to_payload(env))
    assert rebuilt == env


def test_escalation_payload_amount_is_decimal_string():
    payload = escalation_to_payload(_esc_envelope())
    assert payload["amount"] == "42000.00"
    assert isinstance(payload["amount"], str)


class _RecordingEscalationNotifier:
    name = "recording-esc"

    def __init__(self) -> None:
        self.approval_calls: list = []
        self.escalation_calls: list[EscalationEnvelope] = []

    def notify(self, envelope) -> None:
        self.approval_calls.append(envelope)

    def health(self):
        from closegate_engine.notifiers import NotifierHealth

        return NotifierHealth(name=self.name, healthy=True)

    def notify_escalation(self, envelope: EscalationEnvelope) -> None:
        self.escalation_calls.append(envelope)


class _NoEscalationSupport:
    """Approval-only notifier — no notify_escalation."""

    name = "approval-only"

    def notify(self, envelope) -> None: ...
    def health(self):
        from closegate_engine.notifiers import NotifierHealth

        return NotifierHealth(name=self.name, healthy=True)


def test_notifier_supports_escalation_duck_typing():
    assert notifier_supports_escalation(_RecordingEscalationNotifier()) is True
    assert notifier_supports_escalation(_NoEscalationSupport()) is False


def test_dispatcher_routes_escalation_to_supporting_notifiers():
    rec = _RecordingEscalationNotifier()
    skip = _NoEscalationSupport()
    dispatcher = NotifierDispatcher(notifiers=[rec, skip])

    env = _esc_envelope()
    dispatcher(ESCALATION_NOTIFY_EVENT, escalation_to_payload(env))

    # Supporting notifier saw it; non-supporting was silently skipped.
    assert len(rec.escalation_calls) == 1
    assert rec.escalation_calls[0].escalation_id == env.escalation_id


def test_dispatcher_does_not_invoke_notify_for_escalation_events():
    """Routing must not cross the approval/escalation streams."""
    rec = _RecordingEscalationNotifier()
    dispatcher = NotifierDispatcher(notifiers=[rec])

    dispatcher(ESCALATION_NOTIFY_EVENT, escalation_to_payload(_esc_envelope()))
    assert rec.approval_calls == []


def test_dispatcher_raises_when_escalation_notifier_fails():
    class _Exploding:
        name = "exploding-esc"

        def notify(self, e) -> None: ...
        def health(self):
            from closegate_engine.notifiers import NotifierHealth

            return NotifierHealth(name=self.name, healthy=False)

        def notify_escalation(self, e: EscalationEnvelope) -> None:
            raise RuntimeError("boom")

    dispatcher = NotifierDispatcher(notifiers=[_Exploding()])
    with pytest.raises(DispatcherFailed, match="exploding-esc"):
        dispatcher(ESCALATION_NOTIFY_EVENT, escalation_to_payload(_esc_envelope()))


# ---------------------------------------------------------------------------
# A4 — Slack / Teams escalation card rendering
# ---------------------------------------------------------------------------


def test_slack_escalation_blocks_have_header_summary_and_deeplink():
    n = SlackNotifier(channel_id="C1", web_base_url="https://app.example.com")
    blocks = n._render_escalation_blocks(_esc_envelope())
    types = [b["type"] for b in blocks]
    assert types[0] == "header"
    actions = next(b for b in blocks if b["type"] == "actions")
    btn = actions["elements"][0]
    assert btn["url"].startswith("https://app.example.com/matches/")
    assert "escalation=" in btn["url"]


def test_slack_escalation_quotes_reason_verbatim():
    n = SlackNotifier(channel_id="C1", web_base_url="https://app.example.com")
    env = _esc_envelope(reason="please verify the amount, looks fishy")
    blocks = n._render_escalation_blocks(env)
    body = " ".join(b.get("text", {}).get("text", "") for b in blocks if b.get("type") == "section")
    assert "please verify the amount, looks fishy" in body


def test_slack_escalation_notify_raises_when_token_missing(monkeypatch):
    """M4.1 promoted Slack from scaffold to working notifier; without a
    bot token configured it raises SlackPostFailed (handled by the
    outbox dispatcher) rather than NotImplementedError."""
    from closegate_engine.notifiers.slack import SlackPostFailed

    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    n = SlackNotifier(channel_id="C1", web_base_url="https://app.example.com")
    with pytest.raises(SlackPostFailed, match="SLACK_BOT_TOKEN not set"):
        n.notify_escalation(_esc_envelope())


def test_teams_escalation_card_is_valid_adaptive_envelope():
    n = TeamsNotifier(web_base_url="https://app.example.com")
    payload = n._render_escalation_card(_esc_envelope())
    card = payload["attachments"][0]["content"]
    assert card["type"] == "AdaptiveCard"
    assert card["version"] == "1.5"
    action = card["actions"][0]
    assert action["type"] == "Action.OpenUrl"
    assert "escalation=" in action["url"]


def test_teams_escalation_notify_raises_when_webhook_missing(monkeypatch):
    """M4.2 promoted Teams from scaffold to working notifier; without a
    webhook URL configured it raises TeamsPostFailed (handled by the
    outbox dispatcher) rather than NotImplementedError."""
    from closegate_engine.notifiers.teams import TeamsPostFailed

    monkeypatch.delenv("TEAMS_WEBHOOK_URL", raising=False)
    n = TeamsNotifier(web_base_url="https://app.example.com")
    with pytest.raises(TeamsPostFailed, match="TEAMS_WEBHOOK_URL not set"):
        n.notify_escalation(_esc_envelope())


# ---------------------------------------------------------------------------
# A5 — resolve_escalation MCP tool
# ---------------------------------------------------------------------------


async def _seed_escalation(
    app,
    settings: EngineSettings,
    *,
    escalated_by: str = "human:alice",
    escalated_to: str | None = "human:bob",
) -> tuple[str, str]:
    """Run recon → escalate → return (escalation_id, match_id)."""
    auth.set_actor_id("engine:v1")
    await _call_json(app, "run_recon_pass", {})
    cx = dbmod.connect(settings.db_path)
    try:
        ms = MatchRepo.list_all(cx)
    finally:
        cx.close()
    assert ms
    mid = ms[0].id
    auth.set_actor_id(escalated_by)
    out = await _call_json(
        app,
        "escalate_match",
        {
            "match_id": mid,
            "reason": "needs review",
            "escalated_to": escalated_to,
        },
    )
    return out["escalation_id"], mid


async def test_resolve_escalation_happy_path_confirm(app):
    a, settings = app
    eid, mid = await _seed_escalation(a, settings)

    auth.set_actor_id("human:bob")
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "RESOLVED_CONFIRM",
        },
    )
    assert out["status"] == "RESOLVED_CONFIRM"
    assert out["match_id"] == mid
    assert out["resolved_by"] == "human:bob"

    # Audit row exists.
    cx = dbmod.connect(settings.db_path)
    try:
        rows = cx.execute(
            "SELECT event_type, rationale FROM audit_events "
            "WHERE event_type='ESCALATION_RESOLVED' AND match_id=?",
            (mid,),
        ).fetchall()
        assert len(rows) == 1
        assert "RESOLVED_CONFIRM" in rows[0]["rationale"]
    finally:
        cx.close()


async def test_resolve_escalation_rejects_wrong_addressee(app):
    a, settings = app
    eid, _ = await _seed_escalation(a, settings)

    auth.set_actor_id("human:carol")  # not the addressee (bob)
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "RESOLVED_CONFIRM",
        },
    )
    assert "error" in out
    assert "addressed to" in out["error"].lower()


async def test_resolve_escalation_rejects_originator_confirming_own_request(app):
    a, settings = app
    # Broadcast escalation (no target_approver), originator tries to confirm own.
    eid, _ = await _seed_escalation(a, settings, escalated_to=None)

    auth.set_actor_id("human:alice")  # the originator
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "RESOLVED_CONFIRM",
        },
    )
    assert "error" in out
    assert "segregation" in out["error"].lower()


async def test_originator_can_withdraw_own_escalation(app):
    a, settings = app
    eid, _ = await _seed_escalation(a, settings, escalated_to=None)

    auth.set_actor_id("human:alice")
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "WITHDRAWN",
        },
    )
    assert out["status"] == "WITHDRAWN"


async def test_non_originator_cannot_withdraw(app):
    a, settings = app
    eid, _ = await _seed_escalation(a, settings, escalated_to="human:bob")

    auth.set_actor_id("human:bob")  # the addressee, not originator
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "WITHDRAWN",
        },
    )
    assert "error" in out
    assert "originator" in out["error"].lower()


async def test_resolve_rejects_already_resolved(app):
    a, settings = app
    eid, _ = await _seed_escalation(a, settings)

    auth.set_actor_id("human:bob")
    first = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "RESOLVED_REJECT",
        },
    )
    assert first["status"] == "RESOLVED_REJECT"

    second = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "RESOLVED_CONFIRM",
        },
    )
    assert "error" in second
    assert "pending" in second["error"].lower()


async def test_resolve_rejects_invalid_resolution_value(app):
    a, settings = app
    eid, _ = await _seed_escalation(a, settings)

    auth.set_actor_id("human:bob")
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": eid,
            "resolution": "MAYBE",
        },
    )
    assert "error" in out
    assert "invalid resolution" in out["error"].lower()


async def test_resolve_rejects_unknown_escalation(app):
    a, settings = app
    auth.set_actor_id("human:bob")
    out = await _call_json(
        a,
        "resolve_escalation",
        {
            "escalation_id": "ESC-NOPE",
            "resolution": "RESOLVED_CONFIRM",
        },
    )
    assert "error" in out
    assert "not found" in out["error"].lower()
