"""Periodic access reviews (#80): inventory, attestation, stale detection, enforcement.

Covers ``engine/access_review.py``, its hook in ``actor_tx`` and in the MCP
pre-check (``refuse_suspended_caller``), and the ``closegate-engine
access-review`` CLI.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

import pytest
from closegate_engine.config import AccessReviewSettings, EngineSettings, MatchingSpec
from closegate_engine.domain.errors import AccessReviewError, AccessReviewLapsed, ActorSuspended
from closegate_engine.domain.models import Actor, ActorKind, ActorStatus
from closegate_engine.engine import access_review, actor_control
from closegate_engine.engine.access_review import Decision, ReviewState
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.store import audit_chain
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo
from closegate_policy.clauses import ACCESS_REVIEW_LAPSED_CLAUSE
from closegate_policy.clock import fake_now, gate_now_utc

ENGINE = Actor(id="engine:v1", kind=ActorKind.ENGINE, display_name="Engine v1")
AGENT = Actor(id="llm:agent", kind=ActorKind.LLM, display_name="Agent")
REVIEWER = "human:reviewer"
OTHER_REVIEWER = "human:second-reviewer"

FLAG = AccessReviewSettings(access_review_interval_days=90, access_review_enforcement="flag")


def _cx(settings: EngineSettings) -> sqlite3.Connection:
    return dbmod.connect(settings.db_path)


def _register(settings: EngineSettings, *actors: Actor) -> None:
    cx = _cx(settings)
    try:
        for a in actors:
            ActorRepo.upsert(cx, a)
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


def _inventory(settings: EngineSettings, review: AccessReviewSettings = FLAG) -> dict:
    cx = _cx(settings)
    try:
        return {r.id: r for r in access_review.inventory(cx, settings=review)}
    finally:
        cx.close()


def _attest(settings: EngineSettings, decisions: dict, *, reviewer=REVIEWER, note="Q4 review"):
    cx = _cx(settings)
    try:
        return access_review.attest(cx, decisions, reviewer=reviewer, note=note, settings=FLAG)
    finally:
        cx.close()


def _later(days: int):
    return fake_now(gate_now_utc() + timedelta(days=days))


@pytest.fixture
def refuse_mode(monkeypatch):
    monkeypatch.setenv("CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT", "refuse")
    monkeypatch.setenv("CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS", "90")


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    monkeypatch.delenv("CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT", raising=False)
    monkeypatch.delenv("CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS", raising=False)


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------


def test_inventory_lists_identities_with_activity_and_permissions(
    service: ReconciliationService, seeded_db: EngineSettings
):
    _register(seeded_db, AGENT)
    service.run_recon_pass(ENGINE)
    inv = _inventory(seeded_db)

    assert {ENGINE.id, AGENT.id} <= set(inv)
    engine = inv[ENGINE.id]
    assert engine.event_count > 0 and not engine.never_used
    assert engine.first_seen and engine.last_seen
    assert engine.review_state == ReviewState.CURRENT
    assert engine.last_review_at is None and engine.review_due_at

    agent = inv[AGENT.id]
    assert agent.never_used and agent.event_count == 0
    assert "confirm_match" in agent.effective_permissions
    assert "toolgate_approve" not in agent.effective_permissions
    assert "toolgate_reject" not in agent.effective_permissions
    assert agent.limits  # the gate's limits on a non-human actor are listed

    cx = _cx(seeded_db)
    try:
        actor_control.suspend_actor(cx, AGENT.id, by=REVIEWER, reason="incident")
    finally:
        cx.close()
    inv = _inventory(seeded_db)
    assert inv[AGENT.id].status == ActorStatus.SUSPENDED
    assert inv[AGENT.id].effective_permissions == []
    human = inv[REVIEWER]
    assert {"toolgate_approve", "toolgate_reject", "access_review_attest"} <= set(
        human.effective_permissions
    )
    assert human.limits == []


# ---------------------------------------------------------------------------
# Attestation and audit entries
# ---------------------------------------------------------------------------


def test_keep_writes_audit_row_with_reviewer_time_and_decision(seeded_db: EngineSettings):
    _register(seeded_db, AGENT)
    [audit_id] = _attest(seeded_db, {AGENT.id: "keep"})

    row = next(r for r in _audit(seeded_db) if r["id"] == audit_id)
    assert row["event_type"] == "ACCESS_REVIEW_ATTESTED"
    assert row["actor_id"] == REVIEWER
    assert row["rationale"] == "Q4 review"
    assert (row["before_state"], row["after_state"]) == ("current", "current")
    p = row["payload"]
    assert p["target_actor"] == AGENT.id and p["reviewer"] == REVIEWER
    assert p["decision"] == "keep" and p["reviewed_at"]
    assert p["interval_days"] == 90 and p["next_review_due"]
    assert "confirm_match" in p["effective_permissions"]
    assert p["previous_review_at"] is None

    inv = _inventory(seeded_db)[AGENT.id]
    assert inv.last_decision == Decision.KEEP
    assert inv.last_reviewed_by == REVIEWER
    assert inv.last_review_at == p["reviewed_at"]
    cx = _cx(seeded_db)
    try:
        assert audit_chain.verify_chain(cx).ok
    finally:
        cx.close()


def test_one_review_covers_several_identities_in_one_transaction(seeded_db: EngineSettings):
    _register(seeded_db, AGENT)
    ids = _attest(seeded_db, {AGENT.id: "keep", ENGINE.id: "keep"})
    rows = [r for r in _audit(seeded_db) if r["id"] in ids]
    assert {r["payload"]["target_actor"] for r in rows} == {AGENT.id, ENGINE.id}
    assert len({r["payload"]["review_id"] for r in rows}) == 1

    # One bad identity refuses the whole review: nothing is written.
    before = len(_audit(seeded_db))
    with pytest.raises(AccessReviewError, match="not a registered identity"):
        _attest(seeded_db, {AGENT.id: "keep", "llm:ghost": "keep"})
    assert len(_audit(seeded_db)) == before


def test_revoke_suspends_and_refuses_writes_in_flag_mode(
    service: ReconciliationService, seeded_db: EngineSettings
):
    _attest(seeded_db, {ENGINE.id: "revoke"}, note="engine retired")
    events = [r["event_type"] for r in _audit(seeded_db)]
    assert events[-2:] == ["ACCESS_REVIEW_ATTESTED", "ACTOR_SUSPENDED"]
    suspended = _audit(seeded_db)[-1]
    assert suspended["payload"]["target_actor"] == ENGINE.id
    assert suspended["payload"]["access_review_id"]

    inv = _inventory(seeded_db)[ENGINE.id]
    assert inv.status == ActorStatus.SUSPENDED
    assert inv.review_state == ReviewState.REVOKED
    with pytest.raises(ActorSuspended) as exc:
        service.run_recon_pass(ENGINE)
    assert not isinstance(exc.value, AccessReviewLapsed)
    assert exc.value.reason == "ACTOR_SUSPENDED"


# ---------------------------------------------------------------------------
# Self-review and reviewer checks
# ---------------------------------------------------------------------------


def test_reviewer_cannot_attest_own_access(seeded_db: EngineSettings):
    _register(seeded_db, Actor(id=REVIEWER, kind=ActorKind.HUMAN, display_name=REVIEWER))
    with pytest.raises(AccessReviewError, match="own access"):
        _attest(seeded_db, {REVIEWER: "keep"})
    with pytest.raises(AccessReviewError, match="own access"):
        _attest(seeded_db, {ENGINE.id: "keep", REVIEWER: "keep"})
    assert not [r for r in _audit(seeded_db) if r["event_type"] == "ACCESS_REVIEW_ATTESTED"]
    # A different human can.
    _attest(seeded_db, {REVIEWER: "keep"}, reviewer=OTHER_REVIEWER)


@pytest.mark.parametrize(
    ("reviewer", "decisions", "note", "match"),
    [
        (AGENT.id, {ENGINE.id: "keep"}, "x", "Only a human"),
        (ENGINE.id, {AGENT.id: "keep"}, "x", "Only a human"),
        (REVIEWER, {ENGINE.id: "maybe"}, "x", "keep or revoke"),
        (REVIEWER, {ENGINE.id: "keep"}, "  ", "needs a note"),
        (REVIEWER, {}, "x", "at least one"),
    ],
)
def test_invalid_attestations_are_refused(seeded_db, reviewer, decisions, note, match):
    _register(seeded_db, AGENT)
    with pytest.raises(AccessReviewError, match=match):
        _attest(seeded_db, decisions, reviewer=reviewer, note=note)


def test_suspended_reviewer_cannot_attest(seeded_db: EngineSettings):
    cx = _cx(seeded_db)
    try:
        actor_control.suspend_actor(cx, REVIEWER, by=OTHER_REVIEWER, reason="left the team")
    finally:
        cx.close()
    with pytest.raises(AccessReviewError, match="suspended"):
        _attest(seeded_db, {ENGINE.id: "keep"})


# ---------------------------------------------------------------------------
# Stale detection
# ---------------------------------------------------------------------------


def test_identity_goes_stale_after_interval_and_keep_renews_it(seeded_db: EngineSettings):
    _register(seeded_db, AGENT)
    with _later(89):
        assert _inventory(seeded_db)[AGENT.id].review_state == ReviewState.CURRENT
    with _later(91):
        assert _inventory(seeded_db)[AGENT.id].review_state == ReviewState.STALE
        assert _inventory(seeded_db)[AGENT.id].needs_review
        _attest(seeded_db, {AGENT.id: "keep"})
        assert _inventory(seeded_db)[AGENT.id].review_state == ReviewState.CURRENT
    with _later(91 + 91):
        assert _inventory(seeded_db)[AGENT.id].review_state == ReviewState.STALE


def test_interval_is_configurable(seeded_db: EngineSettings):
    _register(seeded_db, AGENT)
    weekly = AccessReviewSettings(access_review_interval_days=7)
    with _later(8):
        assert _inventory(seeded_db, weekly)[AGENT.id].review_state == ReviewState.STALE
        assert _inventory(seeded_db, FLAG)[AGENT.id].review_state == ReviewState.CURRENT


def test_interval_must_be_positive(monkeypatch):
    monkeypatch.setenv("CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS", "0")
    with pytest.raises(ValueError):
        AccessReviewSettings()


# ---------------------------------------------------------------------------
# Enforcement: flag (default) vs refuse (fail closed)
# ---------------------------------------------------------------------------


def test_flag_mode_lets_stale_identity_write(service: ReconciliationService):
    with _later(91):
        service.run_recon_pass(ENGINE)  # no refusal


def test_refuse_mode_refuses_stale_identity_until_keep(
    service: ReconciliationService, seeded_db: EngineSettings, refuse_mode
):
    service.run_recon_pass(ENGINE)  # current: allowed
    with _later(91):
        with pytest.raises(AccessReviewLapsed) as exc:
            service.run_recon_pass(ENGINE)
        assert exc.value.reason == "ACCESS_REVIEW_LAPSED"
        assert exc.value.rule_text == ACCESS_REVIEW_LAPSED_CLAUSE.rule_text
        assert exc.value.review_state == "stale"
        row = _audit(seeded_db)[-1]
        assert row["id"] == exc.value.audit_id
        assert row["event_type"] == "POLICY_VIOLATION"
        assert row["actor_id"] == ENGINE.id
        assert row["payload"]["reason"] == "ACCESS_REVIEW_LAPSED"
        assert row["payload"]["action"] == "run_recon_pass"
        assert row["payload"]["review_state"] == "stale"

        _attest(seeded_db, {ENGINE.id: "keep"})
        service.run_recon_pass(ENGINE)


def test_refuse_mode_keeps_resumed_revoked_identity_refused(
    service: ReconciliationService, seeded_db: EngineSettings, refuse_mode
):
    _attest(seeded_db, {ENGINE.id: "revoke"})
    cx = _cx(seeded_db)
    try:
        actor_control.resume_actor(cx, ENGINE.id, by=OTHER_REVIEWER, reason="false alarm")
    finally:
        cx.close()
    with pytest.raises(AccessReviewLapsed) as exc:
        service.run_recon_pass(ENGINE)
    assert exc.value.review_state == "revoked"
    _attest(seeded_db, {ENGINE.id: "keep"}, reviewer=OTHER_REVIEWER)
    service.run_recon_pass(ENGINE)


def test_mcp_precheck_refuses_lapsed_caller(seeded_db: EngineSettings, refuse_mode):
    _register(seeded_db, AGENT)
    assert actor_control.refuse_suspended_caller(seeded_db.db_path, AGENT.id, action="x") is None
    with _later(91):
        refusal = actor_control.refuse_suspended_caller(
            seeded_db.db_path, AGENT.id, action="propose_match"
        )
    assert isinstance(refusal, AccessReviewLapsed)
    assert _audit(seeded_db)[-1]["payload"]["action"] == "propose_match"


async def test_mcp_write_tool_returns_policy_violation_when_lapsed(
    seeded_db: EngineSettings, spec: MatchingSpec, refuse_mode
):
    from closegate_engine.mcp_server import auth
    from closegate_engine.mcp_server.server import build_app

    from tests.test_actor_kill_switch import _call_json

    # Revoked, then resumed without a new keep: lapsed whatever the clock says
    # (sync tools may run on another thread, where fake_now() does not apply).
    _register(seeded_db, AGENT)
    _attest(seeded_db, {AGENT.id: "revoke"})
    cx = _cx(seeded_db)
    try:
        actor_control.resume_actor(cx, AGENT.id, by=OTHER_REVIEWER, reason="false alarm")
    finally:
        cx.close()
    app, _ = build_app(settings=seeded_db, spec=spec)
    token = auth.set_actor_id(AGENT.id)
    try:
        out = await _call_json(app, "flag_exception", {"entry_id": "nope", "rationale": "x"})
    finally:
        auth.actor_id_var.reset(token)
    assert out["policy_violation"]["reason"] == "ACCESS_REVIEW_LAPSED"
    assert _audit(seeded_db)[-1]["payload"]["action"] == "flag_exception"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_report_and_attest(seeded_db: EngineSettings, monkeypatch):
    from closegate_engine.cli import app as cli_app
    from typer.testing import CliRunner

    runner = CliRunner()
    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    monkeypatch.delenv("CLOSEGATE_ACTOR_ID", raising=False)
    _register(seeded_db, AGENT)

    res = runner.invoke(cli_app, ["access-review", "report", "--json"])
    assert res.exit_code == 0, res.output
    rows = {r["id"]: r for r in json.loads(res.output)}
    assert rows[AGENT.id]["review_state"] == "current"

    monkeypatch.setenv("CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS", "1")
    with _later(2):
        res = runner.invoke(cli_app, ["access-review", "report", "--stale", "--fail-on-stale"])
        assert res.exit_code == 2, res.output

        # Self-review is refused; --reviewer falls back to CLOSEGATE_ACTOR_ID.
        monkeypatch.setenv("CLOSEGATE_ACTOR_ID", REVIEWER)
        args = ["access-review", "attest", "--keep", REVIEWER, "--note", "me"]
        res = runner.invoke(cli_app, args)
        assert res.exit_code == 1
        assert "own access" in res.output

        res = runner.invoke(
            cli_app,
            ["access-review", "attest", "--keep", AGENT.id, "--revoke", ENGINE.id, "--note", "Q4"],
        )
        assert res.exit_code == 0, res.output

        res = runner.invoke(
            cli_app, ["access-review", "attest", "--keep", AGENT.id, "--revoke", AGENT.id]
        )
        assert res.exit_code != 0

        res = runner.invoke(cli_app, ["access-review", "report", "--json"])
        rows = {r["id"]: r for r in json.loads(res.output)}
        assert rows[AGENT.id]["review_state"] == "current"
        assert rows[AGENT.id]["last_reviewed_by"] == REVIEWER
        assert rows[ENGINE.id]["review_state"] == "revoked"
        assert rows[ENGINE.id]["status"] == "suspended"

    attested = [r for r in _audit(seeded_db) if r["event_type"] == "ACCESS_REVIEW_ATTESTED"]
    assert [(r["payload"]["target_actor"], r["payload"]["decision"]) for r in attested] == [
        (AGENT.id, "keep"),
        (ENGINE.id, "revoke"),
    ]


def test_external_access_review(seeded_db, monkeypatch):
    from datetime import datetime
    from pathlib import Path

    from closegate_engine.cli import app
    from typer.testing import CliRunner

    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    monkeypatch.setenv("CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS", "90")
    _register(seeded_db, AGENT)
    fixture = Path(__file__).parent / "fixtures" / "access_inventory.json"
    runner = CliRunner()

    def run(*args, code=0):
        result = runner.invoke(app, ["access-review", *args])
        assert result.exit_code == code, (result.output, result.exception)
        return result.output

    report = ["report", "--include", f"voicegate={fixture}", "--include", f"other={fixture}"]
    with fake_now(datetime.fromisoformat("2025-01-03T00:00:00Z")):
        rows = json.loads(run(*report, "--json"))
        assert [r["review_state"] for r in rows if r.get("system") == "voicegate"] == [
            "current",
            "stale",
            "revoked",
        ]
        assert len(json.loads(run(*report, "--json", "--stale", "--fail-on-stale", code=2))) == 4
        assert "other" in run(*report)
        assert any(r["system"] == "closegate" and r["id"] == AGENT.id for r in rows)
        run("report", "--include", f"closegate={fixture}", code=1)
        run(*report, "--include", f"other={fixture}", code=1)
        args = ["attest", "--system", "voicegate", "--reviewer", REVIEWER, "--note", "Q1"]
        run(*args, "--revoke", "apikey:k1", "--keep", AGENT.id)
        payload = next(
            row["payload"]
            for row in _audit(seeded_db)
            if row["payload"].get("target_actor") == "apikey:k1"
        )
        assert payload["system"] == "voicegate"
        assert payload["target_actor"] == "apikey:k1"
        assert payload["decision"] == "revoke"
        assert payload["reviewer"] == REVIEWER
        assert payload["reviewed_at"] == gate_now_utc().isoformat()
        rows = json.loads(run(*report, "--json"))
        states = {(r["system"], r["id"]): r["review_state"] for r in rows if "system" in r}
        assert states["voicegate", AGENT.id] == "current"
        assert states["other", AGENT.id] == "stale"
        assert states["voicegate", "apikey:k1"] == "revoked"
        run(*args, "--revoke", AGENT.id)
        local = _inventory(seeded_db)[AGENT.id]
        assert local.last_decision is None
        assert local.status == ActorStatus.ACTIVE
        assert _audit(seeded_db)[-1]["event_type"] == access_review.EVENT_ATTESTED


@pytest.mark.parametrize("bad", ["schema", "created_at", "roles", "duplicate", "json"])
def test_invalid_inventory_fails_entire_report(seeded_db, monkeypatch, tmp_path, bad):
    from pathlib import Path

    from closegate_engine.cli import app
    from typer.testing import CliRunner

    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    fixture = Path(__file__).parent / "fixtures" / "access_inventory.json"
    data = json.loads(fixture.read_text())
    if bad == "schema":
        data["schema"] = "access-inventory/2"
    elif bad == "duplicate":
        data["identities"].append(data["identities"][0])
    elif bad != "json":
        data["identities"][1][bad] = "invalid"
    path = tmp_path / "bad.json"
    path.write_text("{" if bad == "json" else json.dumps(data))
    result = CliRunner().invoke(
        app,
        [
            "access-review",
            "report",
            "--json",
            "--include",
            f"one={fixture}",
            "--include",
            f"two={path}",
        ],
    )
    assert result.exit_code == 1
    assert "bad.json" in result.output
    assert "apikey:k1" not in result.output
