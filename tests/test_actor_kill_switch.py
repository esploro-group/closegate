"""Operator kill switch (#81): suspend an actor, refuse its writes, resume it.

Covers the engine control (``engine/actor_control.py`` and the
``ReconciliationService`` write paths), every write tool on the MCP surface,
the tool-call gate, the ``closegate-engine actor`` CLI, the schema migration for
databases created before #81, and a suspend racing a confirm.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.domain.errors import ActorControlError, ActorSuspended, PolicyViolation
from closegate_engine.domain.models import Actor, ActorKind, ActorStatus, MatchState
from closegate_engine.engine import actor_control
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.catalog import TOOLS
from closegate_engine.mcp_server.server import build_app
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo, AuditRepo
from closegate_policy.clauses import ACTOR_SUSPENDED_CLAUSE, PolicyReason
from mcp.types import CallToolResult

from tests.test_ap_mcp_tools import _invoice_payload, _seed_ap_baseline

ENGINE = Actor(id="engine:v1", kind=ActorKind.ENGINE, display_name="Engine v1")
AGENT = Actor(id="llm:agent", kind=ActorKind.LLM, display_name="Agent")
ALICE = Actor(id="human:alice", kind=ActorKind.HUMAN, display_name="Alice")
OPERATOR = "human:operator"
OTHER_OPERATOR = "human:second-operator"
# Not on any AP record in _seed_ap_baseline, so AP segregation-of-duties checks pass.
AP_CLERK = "human:erin"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cx(settings: EngineSettings) -> sqlite3.Connection:
    return dbmod.connect(settings.db_path)


def _record(settings: EngineSettings, actor_id: str):
    cx = _cx(settings)
    try:
        return ActorRepo.get_record(cx, actor_id)
    finally:
        cx.close()


def _audit(settings: EngineSettings) -> list[dict]:
    cx = _cx(settings)
    try:
        rows = cx.execute("SELECT * FROM audit_events ORDER BY id").fetchall()
    finally:
        cx.close()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload_json"]) if d["payload_json"] else {}
        out.append(d)
    return out


def _refusals(settings: EngineSettings, *, after: int = 0) -> list[dict]:
    return [
        r
        for r in _audit(settings)
        if r["id"] > after
        and r["event_type"] == "POLICY_VIOLATION"
        and r["payload"].get("reason") == "ACTOR_SUSPENDED"
    ]


def _last_audit_id(settings: EngineSettings) -> int:
    rows = _audit(settings)
    return rows[-1]["id"] if rows else 0


def _pending_engine_matches(service: ReconciliationService):
    service.run_recon_pass(ENGINE)
    return service.list_matches(MatchState.PROPOSED_MATCH.value)


def _unmatched_pair(service: ReconciliationService) -> tuple[str, str]:
    """An unmatched GL entry and an SL entry to propose against it.

    After a recon pass every SL entry may be taken; ``propose_match`` does not
    require the SL side to be unmatched, so fall back to any SL entry.
    """
    gl = service.list_entries(side="GL", state="UNMATCHED")
    sl = service.list_entries(side="SL", state="UNMATCHED") or service.list_entries(side="SL")
    assert gl and sl
    return gl[0].entry_id, sl[0].entry_id


async def _call_json(app, tool: str, args: dict) -> dict:
    result = await app.call_tool(tool, args)
    if isinstance(result, CallToolResult):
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
    raise AssertionError(f"unexpected call_tool result shape: {result!r}")


def _assert_refused(out: dict, actor_id: str, *, role: str = "actor") -> None:
    pv = out.get("policy_violation")
    assert pv is not None, out
    assert pv["reason"] == "ACTOR_SUSPENDED", out
    assert pv["rule_text"] == ACTOR_SUSPENDED_CLAUSE.rule_text
    assert pv["rule_source"] == "system"
    assert pv["suspended_actor"] == actor_id
    assert pv["role"] == role


# ---------------------------------------------------------------------------
# Schema and migration
# ---------------------------------------------------------------------------

_PRE_81_ACTORS = """
CREATE TABLE actors (
  id            TEXT PRIMARY KEY,
  kind          TEXT NOT NULL CHECK(kind IN ('human','engine','llm')),
  display_name  TEXT NOT NULL,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO actors(id, kind, display_name) VALUES ('llm:old', 'llm', 'Old agent');
"""


def test_apply_schema_migrates_a_pre_81_actors_table(tmp_path: Path):
    cx = dbmod.connect(tmp_path / "old.db")
    try:
        cx.executescript(_PRE_81_ACTORS)
        dbmod.apply_schema(cx)
        dbmod.apply_schema(cx)  # idempotent
        cols = {r[1] for r in cx.execute("PRAGMA table_info(actors)").fetchall()}
        assert {"status", "suspended_by", "suspended_at", "suspension_reason"} <= cols
        record = ActorRepo.get_record(cx, "llm:old")
        assert record is not None and record.status == ActorStatus.ACTIVE
        with pytest.raises(sqlite3.IntegrityError):
            cx.execute("UPDATE actors SET status='paused' WHERE id='llm:old'")
    finally:
        cx.close()


def test_write_path_migrates_a_database_that_skipped_apply_schema(
    seeded_db: EngineSettings, spec: MatchingSpec, tmp_path: Path
):
    """A server started on an old database still enforces the switch."""
    cx = dbmod.connect(seeded_db.db_path)
    try:
        # Rebuild actors without the #81 columns, as an old release left it.
        cx.execute("PRAGMA foreign_keys=OFF")
        cx.executescript(
            """
            CREATE TABLE actors_old (id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                                     display_name TEXT NOT NULL,
                                     created_at TEXT NOT NULL DEFAULT (datetime('now')));
            INSERT INTO actors_old(id, kind, display_name)
              SELECT id, kind, display_name FROM actors;
            DROP TABLE actors;
            ALTER TABLE actors_old RENAME TO actors;
            """
        )
        cx.execute("PRAGMA foreign_keys=ON")
        assert "status" not in {r[1] for r in cx.execute("PRAGMA table_info(actors)")}
    finally:
        cx.close()
    service = ReconciliationService(seeded_db, spec)
    gl, sl = _unmatched_pair(service)
    service.propose_match(gl, [sl], match_type=_exact(), actor=AGENT)
    assert _record(seeded_db, AGENT.id).status == ActorStatus.ACTIVE


def _exact():
    from closegate_engine.domain.models import MatchType

    return MatchType.EXACT


def test_new_reason_has_a_system_clause(service: ReconciliationService):
    clause = service.policy.clauses[PolicyReason.ACTOR_SUSPENDED]
    assert clause == ACTOR_SUSPENDED_CLAUSE
    assert clause.rule_source == "system"


# ---------------------------------------------------------------------------
# Suspend refuses every gated service operation; resume restores access
# ---------------------------------------------------------------------------


def test_suspend_writes_audit_row_and_status(service: ReconciliationService):
    audit_id = service.suspend_actor(AGENT.id, by=OPERATOR, reason="runaway loop")
    record = _record(service.settings, AGENT.id)
    assert record.status == ActorStatus.SUSPENDED
    assert record.suspended_by == OPERATOR
    assert record.suspension_reason == "runaway loop"
    assert record.suspended_at
    row = next(r for r in _audit(service.settings) if r["id"] == audit_id)
    assert row["event_type"] == "ACTOR_SUSPENDED"
    assert row["actor_id"] == OPERATOR
    assert row["rationale"] == "runaway loop"
    assert (row["before_state"], row["after_state"]) == ("active", "suspended")
    assert row["payload"]["target_actor"] == AGENT.id


def test_suspended_llm_is_refused_on_propose_confirm_and_reject(service: ReconciliationService):
    pending = _pending_engine_matches(service)
    gl, sl = _unmatched_pair(service)
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    before = _last_audit_id(service.settings)

    calls = {
        "propose_match": lambda: service.propose_match(gl, [sl], _exact(), AGENT, "x"),
        "confirm_match": lambda: service.confirm_match(pending[0].id, AGENT, "x"),
        "reject_match": lambda: service.reject_match(pending[1].id, AGENT, "x"),
    }
    for action, call in calls.items():
        with pytest.raises(ActorSuspended) as exc:
            call()
        assert exc.value.reason == "ACTOR_SUSPENDED"
        assert exc.value.actor_id == AGENT.id
        assert exc.value.action == action
        assert isinstance(exc.value, PolicyViolation)

    # One audit row per refusal, in order, attributed to the agent.
    refusals = _refusals(service.settings, after=before)
    assert [r["payload"]["action"] for r in refusals] == list(calls)
    assert all(r["actor_id"] == AGENT.id for r in refusals)
    assert refusals[1]["match_id"] == pending[0].id
    # Nothing else changed.
    assert service.get_match(pending[0].id).state == MatchState.PROPOSED_MATCH
    assert service.get_match(pending[1].id).state == MatchState.PROPOSED_MATCH
    assert service.list_entries(state="UNMATCHED")[0].entry_id
    assert [e for e in _audit(service.settings) if e["id"] > before] == refusals


def test_suspended_engine_cannot_run_a_recon_pass(service: ReconciliationService):
    service.suspend_actor(ENGINE.id, by=OPERATOR, reason="bad matcher deploy")
    with pytest.raises(ActorSuspended):
        service.run_recon_pass(ENGINE)
    assert service.list_matches() == []
    assert [r["payload"]["action"] for r in _refusals(service.settings)] == ["run_recon_pass"]


def test_suspending_auto_confirm_routes_every_proposal_to_a_human(service):
    service.suspend_actor("engine:auto-confirm", by=OPERATOR, reason="audit hold")
    result = service.run_recon_pass(ENGINE)
    assert result.matches_proposed
    assert result.auto_confirmed == []
    assert len(result.requires_approval) == len(result.matches_proposed)
    assert all(c.reason == PolicyReason.ACTOR_SUSPENDED for _, c in result.requires_approval)
    assert service.list_matches(MatchState.CONFIRMED.value) == []
    assert len(_refusals(service.settings)) == len(result.matches_proposed)


def test_resume_restores_access(service: ReconciliationService):
    gl, sl = _unmatched_pair(service)
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    with pytest.raises(ActorSuspended):
        service.propose_match(gl, [sl], _exact(), AGENT)
    audit_id = service.resume_actor(AGENT.id, by=OTHER_OPERATOR, reason="fixed prompt")

    record = _record(service.settings, AGENT.id)
    assert record.status == ActorStatus.ACTIVE
    assert record.suspended_by is None and record.suspension_reason is None
    result = service.propose_match(gl, [sl], _exact(), AGENT)
    assert result.match.state == MatchState.PROPOSED_MATCH

    row = next(r for r in _audit(service.settings) if r["id"] == audit_id)
    assert row["event_type"] == "ACTOR_RESUMED"
    assert row["actor_id"] == OTHER_OPERATOR
    assert row["payload"]["suspended_by"] == OPERATOR
    assert row["payload"]["suspension_reason"] == "stop"
    # Full sequence for the agent: suspended, refused, resumed, then acting again.
    kinds = [
        r["event_type"]
        for r in _audit(service.settings)
        if r["actor_id"] == AGENT.id or r["payload"].get("target_actor") == AGENT.id
    ]
    assert kinds == ["ACTOR_SUSPENDED", "POLICY_VIOLATION", "ACTOR_RESUMED", "MATCH_PROPOSED"]


# ---------------------------------------------------------------------------
# Work proposed by a suspended actor
# ---------------------------------------------------------------------------


def test_human_cannot_confirm_a_suspended_agents_proposal_but_can_reject_it(service):
    service.run_recon_pass(ENGINE)
    gl, sl = _unmatched_pair(service)
    proposed = service.propose_match(gl, [sl], _exact(), AGENT, "looks right").match
    other_gl, other_sl = _unmatched_pair(service)
    second = service.propose_match(other_gl, [other_sl], _exact(), AGENT).match
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="prompt injection suspected")

    with pytest.raises(ActorSuspended) as exc:
        service.confirm_match(proposed.id, ALICE, rationale="checked")
    assert exc.value.role == "proposer"
    assert exc.value.actor_id == AGENT.id
    assert service.get_match(proposed.id).state == MatchState.PROPOSED_MATCH
    refusal = _refusals(service.settings)[-1]
    assert refusal["actor_id"] == ALICE.id
    assert refusal["match_id"] == proposed.id
    assert refusal["payload"]["role"] == "proposer"

    rejected = service.reject_match(second.id, ALICE, rationale="agent was suspended")
    assert rejected.match.state == MatchState.REJECTED

    service.resume_actor(AGENT.id, by=OTHER_OPERATOR, reason="cleared")
    confirmed = service.confirm_match(proposed.id, ALICE, rationale="checked")
    assert confirmed.state == MatchState.CONFIRMED


# ---------------------------------------------------------------------------
# Operator rules
# ---------------------------------------------------------------------------


def test_operator_rules(service: ReconciliationService):
    with pytest.raises(ActorControlError, match="reason"):
        service.suspend_actor(AGENT.id, by=OPERATOR, reason="  ")
    with pytest.raises(ActorControlError, match="human"):
        service.suspend_actor(AGENT.id, by="llm:other-agent", reason="x")
    with pytest.raises(ActorControlError, match="prefix"):
        service.suspend_actor("agent-without-prefix", by=OPERATOR, reason="x")
    with pytest.raises(ActorControlError, match="not suspended"):
        service.resume_actor(AGENT.id, by=OPERATOR, reason="x")

    service.suspend_actor(AGENT.id, by=OPERATOR, reason="x")
    with pytest.raises(ActorControlError, match="already suspended"):
        service.suspend_actor(AGENT.id, by=OPERATOR, reason="again")
    with pytest.raises(ActorControlError, match="human"):
        service.resume_actor(AGENT.id, by=AGENT.id, reason="let me out")
    with pytest.raises(ActorControlError, match="human"):
        service.resume_actor(AGENT.id, by="engine:v1", reason="x")

    # A suspended human cannot resume itself, nor act as an operator.
    service.suspend_actor(ALICE.id, by=OPERATOR, reason="left the company")
    with pytest.raises(ActorControlError, match="cannot resume itself"):
        service.resume_actor(ALICE.id, by=ALICE.id, reason="x")
    with pytest.raises(ActorControlError, match="suspended"):
        service.resume_actor(AGENT.id, by=ALICE.id, reason="x")
    with pytest.raises(ActorControlError, match="suspended"):
        service.suspend_actor("llm:third", by=ALICE.id, reason="x")

    events = [r["event_type"] for r in _audit(service.settings)]
    assert events == ["ACTOR_SUSPENDED", "ACTOR_SUSPENDED"]


# ---------------------------------------------------------------------------
# upsert() and auto-provisioning never clear a suspension
# ---------------------------------------------------------------------------


def test_upsert_does_not_clear_a_suspension(service: ReconciliationService):
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    cx = _cx(service.settings)
    try:
        with dbmod.tx(cx):
            ActorRepo.upsert(cx, Actor(id=AGENT.id, kind=ActorKind.LLM, display_name="renamed"))
    finally:
        cx.close()
    assert _record(service.settings, AGENT.id).status == ActorStatus.SUSPENDED
    # The service upserts the caller on every write; that must not help either.
    gl, sl = _unmatched_pair(service)
    for _ in range(2):
        with pytest.raises(ActorSuspended):
            service.propose_match(gl, [sl], _exact(), AGENT)
    assert _record(service.settings, AGENT.id).status == ActorStatus.SUSPENDED


def test_auto_provisioning_does_not_clear_or_bypass_a_suspension(
    service: ReconciliationService, monkeypatch
):
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    token = auth.set_actor_id(AGENT.id)
    try:
        actor = auth.resolve_actor(service.settings)
        actor = auth.resolve_actor(service.settings)
    finally:
        auth.actor_id_var.reset(token)
    assert actor.id == AGENT.id
    assert _record(service.settings, AGENT.id).status == ActorStatus.SUSPENDED
    gl, sl = _unmatched_pair(service)
    with pytest.raises(ActorSuspended):
        service.propose_match(gl, [sl], _exact(), actor)


def test_an_unknown_id_can_be_suspended_before_first_contact(
    service: ReconciliationService, monkeypatch
):
    """A suspended llm: id must not come back as a 'new' actor."""
    new_agent = "llm:not-seen-yet"
    assert _record(service.settings, new_agent) is None
    service.suspend_actor(new_agent, by=OPERATOR, reason="pre-emptive")
    assert _record(service.settings, new_agent).kind == ActorKind.LLM

    monkeypatch.setenv("CLOSEGATE_ACTOR_ID", new_agent)
    token = auth.set_actor_id(None)
    try:
        actor = auth.resolve_actor(service.settings)
    finally:
        auth.actor_id_var.reset(token)
    assert _record(service.settings, new_agent).status == ActorStatus.SUSPENDED
    gl, sl = _unmatched_pair(service)
    with pytest.raises(ActorSuspended):
        service.propose_match(gl, [sl], _exact(), actor)


# ---------------------------------------------------------------------------
# Every write tool on the MCP surface refuses a suspended caller
# ---------------------------------------------------------------------------

WRITE_TOOLS = sorted(name for name, spec in TOOLS.items() if not spec.read_only)


@pytest.fixture
def mcp_app(seeded_db: EngineSettings, spec: MatchingSpec):
    app, service = build_app(settings=seeded_db, spec=spec)
    token = auth.set_actor_id(None)
    yield app, service, seeded_db
    auth.actor_id_var.reset(token)


async def _as(app, actor_id: str, tool: str, args: dict) -> dict:
    auth.set_actor_id(actor_id)
    return await _call_json(app, tool, args)


async def _prepare_write_calls(app, service, settings) -> dict[str, tuple[str, dict]]:
    """Valid arguments for every write tool, and the actor to call it as."""
    _seed_ap_baseline(settings)
    pending = _pending_engine_matches(service)
    gl, sl = _unmatched_pair(service)
    esc = await _as(
        app, "llm:helper", "escalate_match", {"match_id": pending[2].id, "reason": "look"}
    )
    await _as(app, "llm:helper", "ap_ingest_invoice", {"invoice_payload": _invoice_payload()})
    await _as(app, "human:bob", "ap_confirm_invoice_coding", {"invoice_id": "INV-001"})
    await _as(
        app,
        "human:bob",
        "ap_approve_invoice_for_payment",
        {"invoice_id": "INV-001", "rationale": "ok"},
    )
    run = await _as(app, "human:carol", "ap_propose_payment_run", {"invoice_ids": ["INV-001"]})
    run_id = run["payment_run"]["payment_run_id"]
    submit_run = await _as(
        app, "human:carol", "ap_propose_payment_run", {"invoice_ids": ["INV-001"]}
    )
    submit_id = submit_run["payment_run"]["payment_run_id"]
    await _as(
        app,
        "human:dave",
        "ap_approve_payment_run",
        {"payment_run_id": submit_id, "rationale": "ok"},
    )
    second = _invoice_payload(invoice_id="INV-002")
    return {
        "run_recon_pass": (ENGINE.id, {}),
        "propose_match": (
            AGENT.id,
            {"gl_entry_id": gl, "sl_entry_ids": [sl], "match_type": "exact_match"},
        ),
        "confirm_match": (ALICE.id, {"match_id": pending[0].id, "rationale": "ok"}),
        "reject_match": (ALICE.id, {"match_id": pending[1].id, "rationale": "no"}),
        "flag_exception": (AGENT.id, {"entry_id": gl, "rationale": "odd"}),
        "escalate_match": (AGENT.id, {"match_id": pending[3].id, "reason": "look"}),
        "resolve_escalation": (
            ALICE.id,
            {"escalation_id": esc["escalation_id"], "resolution": "RESOLVED_CONFIRM"},
        ),
        "ap_ingest_invoice": (AGENT.id, {"invoice_payload": second}),
        "ap_match_three_way": (AGENT.id, {"invoice_id": "INV-001"}),
        "ap_confirm_invoice_coding": (AP_CLERK, {"invoice_id": "INV-001"}),
        "ap_approve_invoice_for_payment": (
            AP_CLERK,
            {"invoice_id": "INV-001", "rationale": "ok"},
        ),
        "ap_propose_payment_run": (AP_CLERK, {"invoice_ids": ["INV-001"]}),
        "ap_approve_payment_run": (AP_CLERK, {"payment_run_id": run_id, "rationale": "ok"}),
        "ap_submit_payment_run": (AP_CLERK, {"payment_run_id": submit_id, "rationale": "ok"}),
    }


async def test_every_mcp_write_tool_refuses_a_suspended_caller(mcp_app):
    app, service, settings = mcp_app
    calls = await _prepare_write_calls(app, service, settings)
    assert sorted(calls) == WRITE_TOOLS, "a new write tool needs a kill-switch test here"

    for actor_id in {a for a, _ in calls.values()}:
        service.suspend_actor(actor_id, by=OPERATOR, reason="incident 42")
    before = _last_audit_id(settings)
    state_before = service.state_counts()

    for tool in WRITE_TOOLS:
        actor_id, args = calls[tool]
        out = await _as(app, actor_id, tool, args)
        _assert_refused(out, actor_id)

    refusals = _refusals(settings, after=before)
    assert [r["payload"]["action"] for r in refusals] == WRITE_TOOLS
    assert [r["id"] for r in _audit(settings) if r["id"] > before] == [r["id"] for r in refusals]
    assert service.state_counts() == state_before


async def test_mcp_writes_work_again_after_resume(mcp_app):
    app, service, settings = mcp_app
    calls = await _prepare_write_calls(app, service, settings)
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    actor_id, args = calls["flag_exception"]
    _assert_refused(await _as(app, actor_id, "flag_exception", args), AGENT.id)
    service.resume_actor(AGENT.id, by=OTHER_OPERATOR, reason="ok")
    out = await _as(app, actor_id, "flag_exception", args)
    assert out["state"] == "EXCEPTION"


async def test_payment_run_requested_by_a_suspended_actor_cannot_advance(mcp_app):
    app, service, settings = mcp_app
    calls = await _prepare_write_calls(app, service, settings)
    _, args = calls["ap_approve_payment_run"]
    service.suspend_actor("human:carol", by=OPERATOR, reason="account compromised")
    out = await _as(app, AP_CLERK, "ap_approve_payment_run", args)
    _assert_refused(out, "human:carol", role="requester")
    _, submit_args = calls["ap_submit_payment_run"]
    out = await _as(app, AP_CLERK, "ap_submit_payment_run", submit_args)
    _assert_refused(out, "human:carol", role="requester")


async def test_reads_stay_available_to_a_suspended_actor(mcp_app):
    app, service, settings = mcp_app
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    out = await _as(app, AGENT.id, "query_audit", {"actor_id": OPERATOR})
    assert "policy_violation" not in out


# ---------------------------------------------------------------------------
# Tool-call gate
# ---------------------------------------------------------------------------


def test_toolgate_denies_a_suspended_agent_and_ignores_its_approvals(settings):
    from closegate_engine.toolgate import ToolCall, ToolGate, load_map

    repo = Path(__file__).resolve().parent.parent
    gate = ToolGate(settings, load_map(repo / "examples/harness-hook/tool-gate.yaml"))

    def call(name: str) -> ToolCall:
        p = json.loads((repo / f"examples/harness-hook/payloads/{name}.json").read_text())
        return ToolCall(tool_name=p["tool_name"], tool_input=p["tool_input"], actor_id=AGENT.id)

    assert gate.decide(call("journal-small")).decision == "allow"
    held = gate.decide(call("journal-large"))
    assert held.decision == "requires_human_approval"
    gate.approve(held.request_id, ALICE.id, "checked with AP")

    cx = _cx(settings)
    try:
        actor_control.suspend_actor(cx, AGENT.id, by=OPERATOR, reason="stop")
    finally:
        cx.close()
    for name in ("journal-small", "journal-large"):
        decision = gate.decide(call(name))
        assert decision.decision == "deny"
        assert decision.reason == "ACTOR_SUSPENDED"
        assert decision.rule_text == ACTOR_SUSPENDED_CLAUSE.rule_text
        row = _audit(settings)[-1]
        assert row["event_type"] == "TOOL_CALL_DENIED"
        assert row["actor_id"] == AGENT.id
        assert row["payload"]["suspended_actor"] == AGENT.id
        assert "approval_request_id" not in row["payload"]

    # The human approval was not consumed: after resume the retry uses it.
    cx = _cx(settings)
    try:
        actor_control.resume_actor(cx, AGENT.id, by=OTHER_OPERATOR, reason="ok")
    finally:
        cx.close()
    assert gate.decide(call("journal-large")).reason == "APPROVED_BY_HUMAN"

    # A suspended human cannot approve a held call.
    again = gate.decide(call("journal-large"))
    assert again.decision == "requires_human_approval"
    cx = _cx(settings)
    try:
        actor_control.suspend_actor(cx, ALICE.id, by=OPERATOR, reason="stop")
    finally:
        cx.close()
    with pytest.raises(ActorSuspended):
        gate.approve(again.request_id, ALICE.id, "fine")
    assert _refusals(settings)[-1]["payload"]["action"] == "toolgate_approve"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_actor_suspend_list_resume(seeded_db: EngineSettings, monkeypatch):
    from closegate_engine.cli import app as cli_app
    from typer.testing import CliRunner

    runner = CliRunner()
    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    monkeypatch.delenv("CLOSEGATE_ACTOR_ID", raising=False)

    res = runner.invoke(
        cli_app,
        ["actor", "suspend", AGENT.id, "--by", OPERATOR, "--reason", "incident 7"],
    )
    assert res.exit_code == 0, res.output
    assert "suspended" in res.output

    res = runner.invoke(cli_app, ["actor", "list", "--suspended", "--json"])
    assert res.exit_code == 0, res.output
    rows = json.loads(res.output)
    assert [(r["id"], r["status"], r["suspended_by"]) for r in rows] == [
        (AGENT.id, "suspended", OPERATOR)
    ]

    # The agent cannot resume itself; --by falls back to CLOSEGATE_ACTOR_ID.
    monkeypatch.setenv("CLOSEGATE_ACTOR_ID", AGENT.id)
    res = runner.invoke(cli_app, ["actor", "resume", AGENT.id, "--reason", "me"])
    assert res.exit_code == 1
    monkeypatch.setenv("CLOSEGATE_ACTOR_ID", OTHER_OPERATOR)
    res = runner.invoke(cli_app, ["actor", "resume", AGENT.id, "--reason", "fixed"])
    assert res.exit_code == 0, res.output
    assert _record(seeded_db, AGENT.id).status == ActorStatus.ACTIVE

    res = runner.invoke(cli_app, ["actor", "suspend", AGENT.id, "--reason", "x"])
    assert res.exit_code == 0  # --by from CLOSEGATE_ACTOR_ID
    events = [r["event_type"] for r in _audit(seeded_db)]
    assert events == ["ACTOR_SUSPENDED", "ACTOR_RESUMED", "ACTOR_SUSPENDED"]


# ---------------------------------------------------------------------------
# A suspend racing a confirm
# ---------------------------------------------------------------------------


def test_suspend_racing_confirm_is_never_half_applied(service: ReconciliationService):
    """Either the confirm committed before the suspension, or it was refused after it."""
    pending = _pending_engine_matches(service)[:20]
    assert len(pending) == 20
    outcomes = {"confirmed": 0, "refused": 0}
    for match in pending:
        barrier = threading.Barrier(2)

        def confirm(match_id=match.id, barrier=barrier):
            barrier.wait()
            try:
                return service.confirm_match(match_id, ALICE, rationale="checked")
            except ActorSuspended as exc:
                return exc

        def suspend(barrier=barrier):
            barrier.wait()
            return service.suspend_actor(ALICE.id, by=OPERATOR, reason="race")

        with ThreadPoolExecutor(max_workers=2) as pool:
            confirm_future = pool.submit(confirm)
            suspend_future = pool.submit(suspend)
            result = confirm_future.result()
            suspend_id = suspend_future.result()

        state = service.get_match(match.id).state
        rows = [r for r in _audit(service.settings) if r["match_id"] == match.id]
        if isinstance(result, ActorSuspended):
            outcomes["refused"] += 1
            assert state == MatchState.PROPOSED_MATCH
            assert result.audit_id > suspend_id
            assert [r["event_type"] for r in rows][-1] == "POLICY_VIOLATION"
        else:
            outcomes["confirmed"] += 1
            assert state == MatchState.CONFIRMED
            confirmed = [r for r in rows if r["event_type"] == "MATCH_CONFIRMED"]
            assert len(confirmed) == 1 and confirmed[0]["id"] < suspend_id
        service.resume_actor(ALICE.id, by=OTHER_OPERATOR, reason="next round")

    assert sum(outcomes.values()) == len(pending)
    # Entries agree with their match on every round.
    for match in pending:
        fresh = service.get_match(match.id)
        entry_states = {
            e.state.value
            for e in service.list_entries()
            if e.entry_id in {fresh.gl_entry_id, *fresh.sl_entry_ids}
        }
        assert entry_states == {fresh.state.value}


def test_audit_rows_are_append_only_for_kill_switch_events(service: ReconciliationService):
    audit_id = service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    cx = _cx(service.settings)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            cx.execute("DELETE FROM audit_events WHERE id=?", (audit_id,))
        assert AuditRepo.filter(cx, event_type="ACTOR_SUSPENDED")[0].id == audit_id
    finally:
        cx.close()


def test_cli_recon_reports_a_suspended_engine(seeded_db: EngineSettings, monkeypatch):
    from closegate_engine.cli import app as cli_app
    from typer.testing import CliRunner

    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    cx = _cx(seeded_db)
    try:
        actor_control.suspend_actor(cx, ENGINE.id, by=OPERATOR, reason="bad deploy")
    finally:
        cx.close()
    res = CliRunner().invoke(cli_app, ["recon"])
    assert res.exit_code == 1
    assert "suspended" in res.output
    assert _refusals(seeded_db)[-1]["payload"]["action"] == "run_recon_pass"
