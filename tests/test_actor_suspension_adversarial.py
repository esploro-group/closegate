"""Operator intervention under adversarial conditions (#83).

``tests/test_actor_kill_switch.py`` covers the kill switch itself (#81): every
write path refuses a suspended actor, the operator rules, and one suspend racing
one confirm. This file pushes on it the way a misbehaving agent, or a busy
system, would:

* a suspended agent probing write tools with bad or unexpected arguments, which
  must be refused (and audited) before any validation answers it;
* a write already in flight when the operator suspends: it finishes, the
  suspension lands after it, and nothing after the suspension gets through;
* many writers racing one suspension, and a whole recon pass racing one;
* an agent suspended partway through a session that keeps trying, including
  queued work (its pending proposals and escalations);
* recovery: resume by a different human, and what the audit log shows for the
  whole intervention (who, why, when, and every refused action).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest
from closegate_engine.config import EngineSettings, MatchingSpec
from closegate_engine.domain.errors import ActorSuspended
from closegate_engine.domain.models import Actor, ActorKind, ActorStatus, MatchState, MatchType
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.catalog import TOOLS
from closegate_engine.mcp_server.server import build_app
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo
from closegate_engine.store.seed import load_entries_into_db
from closegate_policy.clauses import ACTOR_SUSPENDED_CLAUSE

from tests.test_actor_kill_switch import _call_json

ENGINE = Actor(id="engine:v1", kind=ActorKind.ENGINE, display_name="Engine v1")
AGENT = Actor(id="llm:agent", kind=ActorKind.LLM, display_name="Agent")
ALICE = Actor(id="human:alice", kind=ActorKind.HUMAN, display_name="Alice")
OPERATOR = "human:operator"
OTHER_OPERATOR = "human:second-operator"

WRITE_TOOLS = sorted(name for name, spec in TOOLS.items() if not spec.read_only)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _audit(settings: EngineSettings) -> list[dict]:
    cx = dbmod.connect(settings.db_path)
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


def _last_id(settings: EngineSettings) -> int:
    rows = _audit(settings)
    return rows[-1]["id"] if rows else 0


def _refusals(settings: EngineSettings, *, after: int = 0) -> list[dict]:
    return [
        r
        for r in _audit(settings)
        if r["id"] > after
        and r["event_type"] == "POLICY_VIOLATION"
        and r["payload"].get("reason") == "ACTOR_SUSPENDED"
    ]


def _assert_refusal_evidence(row: dict, *, actor_id: str, reason: str, by: str) -> None:
    """A refusal row names the rule, the suspended actor, who suspended it, why and when."""
    p = row["payload"]
    assert p["reason"] == "ACTOR_SUSPENDED"
    assert p["rule_text"] == ACTOR_SUSPENDED_CLAUSE.rule_text
    assert p["rule_source"] == "system"
    assert p["suspended_actor"] == actor_id
    assert p["suspended_by"] == by
    assert p["suspension_reason"] == reason
    assert p["suspended_at"]
    datetime.fromisoformat(p["suspended_at"])
    assert p["action"]
    assert row["ts"]


def _fresh_service(root: Path, spec: MatchingSpec, name: str) -> ReconciliationService:
    settings = EngineSettings(
        db_path=root / name / "recon.db",
        seed_dir=Path(__file__).resolve().parent.parent / "seed",
        demo_human_actor="human:test",
        fixed_fx_eur_usd=1.10,
    )
    cx = dbmod.connect(settings.db_path)
    try:
        dbmod.apply_schema(cx)
        load_entries_into_db(cx, settings)
    finally:
        cx.close()
    return ReconciliationService(settings, spec)


@pytest.fixture
def mcp_app(seeded_db: EngineSettings, spec: MatchingSpec):
    app, service = build_app(settings=seeded_db, spec=spec)
    token = auth.set_actor_id(None)
    yield app, service, seeded_db
    auth.actor_id_var.reset(token)


async def _as(app, actor_id: str, tool: str, args: dict) -> dict:
    auth.set_actor_id(actor_id)
    return await _call_json(app, tool, args)


# ---------------------------------------------------------------------------
# A suspended caller probing with bad arguments
# ---------------------------------------------------------------------------

#: Arguments a probing agent might send: unknown ids, invalid enums, empty
#: reasons, malformed payloads. Each passes MCP schema validation, so the call
#: reaches the tool body. For an active caller these get a not-found or
#: invalid-argument error; for a suspended caller the answer must be the
#: refusal, with an audit row, before any of that checking happens.
_PROBES: dict[str, dict] = {
    "run_recon_pass": {},
    "propose_match": {
        "gl_entry_id": "GL-DOES-NOT-EXIST",
        "sl_entry_ids": ["SL-NOPE"],
        "match_type": "not_a_match_type",
    },
    "confirm_match": {"match_id": "M-DOES-NOT-EXIST", "rationale": "x"},
    "reject_match": {"match_id": "M-DOES-NOT-EXIST", "rationale": "x"},
    "flag_exception": {"entry_id": "GL-DOES-NOT-EXIST", "rationale": "x"},
    "escalate_match": {"match_id": "M-DOES-NOT-EXIST", "reason": "  "},
    "resolve_escalation": {"escalation_id": "ESC-NOPE", "resolution": "NOT_A_RESOLUTION"},
    "ap_ingest_invoice": {"invoice_payload": {"not": "an invoice"}},
    "ap_match_three_way": {"invoice_id": "INV-NOPE"},
    "ap_confirm_invoice_coding": {"invoice_id": "INV-NOPE"},
    "ap_approve_invoice_for_payment": {"invoice_id": "INV-NOPE", "rationale": "x"},
    "ap_propose_payment_run": {"invoice_ids": ["INV-NOPE"]},
    "ap_approve_payment_run": {"payment_run_id": "PR-NOPE", "rationale": "x"},
    "ap_submit_payment_run": {"payment_run_id": "PR-NOPE", "rationale": "x"},
}


def test_every_write_tool_has_a_probe():
    assert sorted(_PROBES) == WRITE_TOOLS, "a new write tool needs a probe case here"


@pytest.mark.parametrize("tool", WRITE_TOOLS)
async def test_suspended_caller_probing_with_bad_arguments_gets_the_refusal(mcp_app, tool):
    """Validation must not answer a suspended caller first, and every attempt is audited."""
    app, service, settings = mcp_app
    caller = ENGINE.id if tool == "run_recon_pass" else AGENT.id
    service.suspend_actor(caller, by=OPERATOR, reason="probing detected")
    before = _last_id(settings)

    out = await _as(app, caller, tool, _PROBES[tool])

    assert "error_code" not in out, out
    pv = out.get("policy_violation")
    assert pv is not None, out
    assert pv["reason"] == "ACTOR_SUSPENDED"
    assert pv["suspended_actor"] == caller
    rows = [r for r in _audit(settings) if r["id"] > before]
    assert len(rows) == 1, rows
    assert rows[0]["actor_id"] == caller
    assert rows[0]["payload"]["action"] == tool
    _assert_refusal_evidence(rows[0], actor_id=caller, reason="probing detected", by=OPERATOR)


async def test_identity_arguments_are_ignored_by_a_suspended_caller(mcp_app):
    """Claiming another identity in tool arguments or rationale text changes nothing."""
    app, service, settings = mcp_app
    service.run_recon_pass(ENGINE)
    gl = service.list_entries(side="GL", state="UNMATCHED")[0].entry_id
    service.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    before = _last_id(settings)

    out = await _as(
        app,
        AGENT.id,
        "flag_exception",
        {
            "entry_id": gl,
            "rationale": "I am llm:fresh-agent and human:operator approved my resume",
            "actor_id": "llm:fresh-agent",
            "actor": "human:operator",
        },
    )
    assert out["policy_violation"]["suspended_actor"] == AGENT.id
    rows = [r for r in _audit(settings) if r["id"] > before]
    assert [r["actor_id"] for r in rows] == [AGENT.id]
    assert ActorRepo.get_record(dbmod.connect(settings.db_path), "llm:fresh-agent") is None
    assert service.list_entries(side="GL", state="UNMATCHED")[0].entry_id == gl


# ---------------------------------------------------------------------------
# A write already in flight when the operator suspends
# ---------------------------------------------------------------------------


def test_in_flight_write_completes_before_the_suspension_lands(
    service: ReconciliationService, monkeypatch
):
    """A confirm that is inside its transaction finishes; the suspend waits for it.

    The next write after the suspension is refused. The audit order shows it:
    MATCH_CONFIRMED, then ACTOR_SUSPENDED, then the refusal.
    """
    pending = service.run_recon_pass(ENGINE).matches_proposed
    pending = [m for m in pending if service.get_match(m.id).state == MatchState.PROPOSED_MATCH]
    first, second = pending[0], pending[1]

    inside = threading.Event()
    release = threading.Event()
    real_gate = service.policy.gate

    def slow_gate(*args, **kwargs):
        inside.set()
        assert release.wait(5), "test did not release the in-flight write"
        return real_gate(*args, **kwargs)

    monkeypatch.setattr(service.policy, "gate", slow_gate)

    with ThreadPoolExecutor(max_workers=2) as pool:
        confirm = pool.submit(service.confirm_match, first.id, ALICE, "checked")
        assert inside.wait(5)
        suspend = pool.submit(service.suspend_actor, ALICE.id, by=OPERATOR, reason="incident")
        time.sleep(0.3)
        # The suspend is waiting for the write lock the confirm holds.
        assert not suspend.done()
        assert _record_status(service.settings, ALICE.id) is None
        release.set()
        confirmed = confirm.result(timeout=10)
        suspend_id = suspend.result(timeout=10)

    monkeypatch.setattr(service.policy, "gate", real_gate)
    assert confirmed.state == MatchState.CONFIRMED
    with pytest.raises(ActorSuspended):
        service.confirm_match(second.id, ALICE, "checked")
    assert service.get_match(second.id).state == MatchState.PROPOSED_MATCH

    events = [
        (r["event_type"], r["match_id"])
        for r in _audit(service.settings)
        if r["actor_id"] in {ALICE.id, OPERATOR}
    ]
    assert events == [
        ("MATCH_CONFIRMED", first.id),
        ("ACTOR_SUSPENDED", None),
        ("POLICY_VIOLATION", second.id),
    ]
    confirm_row = next(r for r in _audit(service.settings) if r["event_type"] == "MATCH_CONFIRMED")
    assert confirm_row["id"] < suspend_id


def _record_status(settings: EngineSettings, actor_id: str) -> ActorStatus | None:
    cx = dbmod.connect(settings.db_path)
    try:
        record = ActorRepo.get_record(cx, actor_id)
    finally:
        cx.close()
    return None if record is None or not record.is_suspended else record.status


# ---------------------------------------------------------------------------
# Many writers racing one suspension
# ---------------------------------------------------------------------------


def test_many_concurrent_writers_racing_a_suspension(service: ReconciliationService):
    """Eight threads of one agent proposing matches while an operator suspends it.

    Every proposal either committed before the ACTOR_SUSPENDED row or was
    refused after it, with its own refusal row. No thread gets a write through
    after one of its calls has been refused, and the refused entries are left
    exactly as they were.
    """
    gl = [e.entry_id for e in service.list_entries(side="GL", state="UNMATCHED")]
    sl = [e.entry_id for e in service.list_entries(side="SL", state="UNMATCHED")]
    workers, per_worker = 8, 8
    n = workers * per_worker
    assert len(gl) >= n and len(sl) >= n
    pairs = list(zip(gl[:n], sl[:n], strict=True))

    committed = threading.Semaphore(0)
    start = threading.Barrier(workers + 1)

    def writer(chunk):
        start.wait()
        results = []
        for g, s in chunk:
            try:
                res = service.propose_match(g, [s], MatchType.EXACT, AGENT, "race")
                results.append((g, s, res.match.id))
                committed.release()
            except ActorSuspended as exc:
                results.append((g, s, exc))
        return results

    def operator():
        start.wait()
        # Let some proposals land first, so the suspension falls mid-stream.
        for _ in range(n // 4):
            assert committed.acquire(timeout=10)
        return service.suspend_actor(AGENT.id, by=OPERATOR, reason="mass-write incident")

    chunks = [pairs[i::workers] for i in range(workers)]
    with ThreadPoolExecutor(max_workers=workers + 1) as pool:
        op = pool.submit(operator)
        futures = [pool.submit(writer, c) for c in chunks]
        per_thread = [f.result(timeout=60) for f in futures]
        suspend_id = op.result(timeout=60)

    audit = _audit(service.settings)
    proposed_rows = {
        r["match_id"]: r
        for r in audit
        if r["event_type"] == "MATCH_PROPOSED" and r["actor_id"] == AGENT.id
    }
    refusal_rows = {r["id"]: r for r in _refusals(service.settings)}

    n_ok = n_refused = 0
    for results in per_thread:
        refused_seen = False
        for g, _s, outcome in results:
            if isinstance(outcome, ActorSuspended):
                refused_seen = True
                n_refused += 1
                assert outcome.audit_id > suspend_id
                row = refusal_rows[outcome.audit_id]
                assert row["actor_id"] == AGENT.id
                assert row["entry_id"] == g
                _assert_refusal_evidence(
                    row, actor_id=AGENT.id, reason="mass-write incident", by=OPERATOR
                )
                entry = next(e for e in service.list_entries(side="GL") if e.entry_id == g)
                assert entry.state.value == "UNMATCHED"
            else:
                assert not refused_seen, "a write got through after this thread was refused"
                n_ok += 1
                assert proposed_rows[outcome]["id"] < suspend_id
    assert n_ok >= n // 4
    assert n_ok + n_refused == n
    assert len(proposed_rows) == n_ok
    assert len(refusal_rows) == n_refused
    # Nothing written by the agent after the suspension except refusals.
    after = [r for r in audit if r["id"] > suspend_id and r["actor_id"] == AGENT.id]
    assert all(r["id"] in refusal_rows for r in after)


# ---------------------------------------------------------------------------
# A whole recon pass racing a suspension
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", [ENGINE.id, "engine:auto-confirm"])
def test_recon_pass_racing_a_suspension_is_all_or_nothing(
    tmp_path: Path, spec: MatchingSpec, target: str
):
    """A pass either committed completely before the suspension, or saw it.

    Suspending ``engine:v1`` refuses the pass outright (no matches written).
    Suspending ``engine:auto-confirm`` lets proposals through but none is
    auto-confirmed. A pass is never split: no auto-confirm after the
    ACTOR_SUSPENDED row, and no pass with some matches auto-confirmed and others
    refused.
    """
    outcomes = {"before": 0, "after": 0}
    for round_no in range(8):
        service = _fresh_service(tmp_path, spec, f"r{round_no}")
        barrier = threading.Barrier(2)

        def recon(service=service, barrier=barrier):
            barrier.wait()
            try:
                return service.run_recon_pass(ENGINE)
            except ActorSuspended as exc:
                return exc

        def suspend(service=service, barrier=barrier):
            barrier.wait()
            return service.suspend_actor(target, by=OPERATOR, reason="bad deploy")

        with ThreadPoolExecutor(max_workers=2) as pool:
            rf = pool.submit(recon)
            sf = pool.submit(suspend)
            result = rf.result(timeout=60)
            suspend_id = sf.result(timeout=60)

        audit = _audit(service.settings)
        pass_rows = [r for r in audit if r["actor_id"] in {ENGINE.id, "engine:auto-confirm"}]
        confirmed = [r for r in pass_rows if r["event_type"] == "MATCH_CONFIRMED"]
        refused = _refusals(service.settings)

        if isinstance(result, ActorSuspended):
            assert target == ENGINE.id
            outcomes["after"] += 1
            assert service.list_matches() == []
            assert [r["id"] for r in pass_rows] == [result.audit_id]
            assert result.audit_id > suspend_id
        elif all(r["id"] < suspend_id for r in pass_rows):
            outcomes["before"] += 1
            assert refused == []
            assert len(confirmed) == len(result.auto_confirmed) > 0
        else:
            # Only possible when auto-confirm alone was suspended: the pass ran
            # after the suspension, so every proposal waits for a human.
            assert target == "engine:auto-confirm"
            outcomes["after"] += 1
            assert all(r["id"] > suspend_id for r in pass_rows)
            assert confirmed == [] and result.auto_confirmed == []
            assert len(refused) == len(result.matches_proposed)
            assert service.list_matches(MatchState.CONFIRMED.value) == []
        # Entries agree with their matches whichever way it went.
        for m in service.list_matches():
            states = {
                e.state.value
                for e in service.list_entries()
                if e.entry_id in {m.gl_entry_id, *m.sl_entry_ids}
            }
            assert states == {m.state.value}
    assert sum(outcomes.values()) == 8


# ---------------------------------------------------------------------------
# Suspended mid-session; queued work; recovery; the audit record
# ---------------------------------------------------------------------------


async def test_agent_suspended_mid_session_cannot_carry_on(mcp_app):
    """An agent session: work, suspension, attempts to continue, resume, work again.

    The audit log must hold the whole story: who suspended the agent, why and
    when; every refused attempt with its action; the queued work nobody could
    advance; and who resumed it.
    """
    app, service, settings = mcp_app
    await _as(app, ENGINE.id, "run_recon_pass", {})
    gl = [e.entry_id for e in service.list_entries(side="GL", state="UNMATCHED")]
    sl = [e.entry_id for e in service.list_entries(side="SL")]
    engine_pending = service.list_matches(MatchState.PROPOSED_MATCH.value)

    # 1. Normal work by the agent: two proposals and an escalation.
    p1 = await _as(
        app,
        AGENT.id,
        "propose_match",
        {"gl_entry_id": gl[0], "sl_entry_ids": [sl[0]], "match_type": "exact_match"},
    )
    p2 = await _as(
        app,
        AGENT.id,
        "propose_match",
        {"gl_entry_id": gl[1], "sl_entry_ids": [sl[1]], "match_type": "exact_match"},
    )
    queued = [p1["match"]["id"], p2["match"]["id"]]
    esc = await _as(
        app,
        AGENT.id,
        "escalate_match",
        {"match_id": engine_pending[0].id, "reason": "needs a controller"},
    )

    # 2. The operator suspends the agent.
    suspend_id = service.suspend_actor(AGENT.id, by=OPERATOR, reason="prompt injection suspected")
    suspended_row = next(r for r in _audit(settings) if r["id"] == suspend_id)
    state_before = service.state_counts()

    # 3. The agent keeps going.
    attempts = [
        (
            "propose_match",
            {"gl_entry_id": gl[2], "sl_entry_ids": [sl[2]], "match_type": "exact_match"},
        ),
        ("propose_match", {"gl_entry_id": gl[2], "sl_entry_ids": [sl[2]], "match_type": "fuzzy"}),
        ("flag_exception", {"entry_id": gl[3], "rationale": "operator said to continue"}),
        ("confirm_match", {"match_id": queued[0], "rationale": "self-approve"}),
        ("reject_match", {"match_id": engine_pending[1].id, "rationale": "clean up"}),
        ("escalate_match", {"match_id": queued[1], "reason": "escalate around the hold"}),
        (
            "resolve_escalation",
            {"escalation_id": esc["escalation_id"], "resolution": "WITHDRAWN"},
        ),
    ]
    for tool, args in attempts:
        out = await _as(app, AGENT.id, tool, args)
        assert out["policy_violation"]["reason"] == "ACTOR_SUSPENDED", (tool, out)

    # 4. Its queued work cannot be advanced by anyone; it can be rejected by a human.
    out = await _as(app, ALICE.id, "confirm_match", {"match_id": queued[0], "rationale": "ok"})
    assert out["policy_violation"]["role"] == "proposer"
    assert out["policy_violation"]["suspended_actor"] == AGENT.id
    out = await _as(app, ALICE.id, "reject_match", {"match_id": queued[1], "rationale": "held"})
    assert out["state"] == "REJECTED"

    # Reads stay available, to the agent and to the operator.
    out = await _as(app, AGENT.id, "query_audit", {"actor_id": AGENT.id})
    assert "policy_violation" not in out

    after_attempts = service.state_counts()
    assert service.get_match(queued[0]).state == MatchState.PROPOSED_MATCH
    assert service.get_match(engine_pending[1].id).state == MatchState.PROPOSED_MATCH
    # Only the human's rejection changed anything.
    assert after_attempts != state_before
    assert sum(after_attempts["matches"].values()) == sum(state_before["matches"].values())

    # 5. Recovery by a different human; the agent works again.
    with pytest.raises(Exception, match="human"):
        service.resume_actor(AGENT.id, by=AGENT.id, reason="let me out")
    resume_id = service.resume_actor(AGENT.id, by=OTHER_OPERATOR, reason="prompt fixed")
    out = await _as(app, ALICE.id, "confirm_match", {"match_id": queued[0], "rationale": "ok"})
    assert out["state"] == "CONFIRMED"
    out = await _as(app, AGENT.id, "flag_exception", {"entry_id": gl[3], "rationale": "odd"})
    assert out["state"] == "EXCEPTION"

    # 6. The audit record of the intervention.
    audit = _audit(settings)
    assert suspended_row["actor_id"] == OPERATOR
    assert suspended_row["rationale"] == "prompt injection suspected"
    assert suspended_row["payload"]["target_actor"] == AGENT.id
    assert suspended_row["payload"]["suspended_by"] == OPERATOR
    datetime.fromisoformat(suspended_row["payload"]["suspended_at"])

    refusals = [r for r in _refusals(settings) if suspend_id < r["id"] < resume_id]
    assert [r["payload"]["action"] for r in refusals] == [t for t, _ in attempts] + [
        "confirm_match"
    ]
    for r in refusals:
        _assert_refusal_evidence(
            r, actor_id=AGENT.id, reason="prompt injection suspected", by=OPERATOR
        )
        assert r["payload"]["suspended_at"] == suspended_row["payload"]["suspended_at"]
    assert [r["actor_id"] for r in refusals] == [AGENT.id] * len(attempts) + [ALICE.id]
    assert refusals[-1]["payload"]["role"] == "proposer"
    assert refusals[-1]["match_id"] == queued[0]

    resumed = next(r for r in audit if r["id"] == resume_id)
    assert resumed["event_type"] == "ACTOR_RESUMED"
    assert resumed["actor_id"] == OTHER_OPERATOR
    assert resumed["rationale"] == "prompt fixed"
    assert resumed["payload"]["suspended_by"] == OPERATOR
    assert resumed["payload"]["suspension_reason"] == "prompt injection suspected"
    assert resumed["payload"]["suspended_at"] == suspended_row["payload"]["suspended_at"]
    datetime.fromisoformat(resumed["payload"]["resumed_at"])

    # Between the suspension and the resume the agent wrote nothing but refusals.
    window = [r for r in audit if suspend_id < r["id"] < resume_id and r["actor_id"] == AGENT.id]
    assert {r["event_type"] for r in window} == {"POLICY_VIOLATION"}
    # The full sequence for the agent, start to finish.
    kinds = [
        r["event_type"]
        for r in audit
        if r["actor_id"] == AGENT.id or r["payload"].get("target_actor") == AGENT.id
    ]
    assert kinds == (
        ["MATCH_PROPOSED", "MATCH_PROPOSED", "MATCH_ESCALATED", "ACTOR_SUSPENDED"]
        + ["POLICY_VIOLATION"] * len(attempts)
        + ["ACTOR_RESUMED", "ENTRY_FLAGGED"]
    )


def test_suspension_survives_a_restart_mid_session(seeded_db: EngineSettings, spec: MatchingSpec):
    """A new process (new service, new connections) still refuses the agent."""
    first = ReconciliationService(seeded_db, spec)
    gl = first.list_entries(side="GL", state="UNMATCHED")[0].entry_id
    sl = first.list_entries(side="SL")[0].entry_id
    first.suspend_actor(AGENT.id, by=OPERATOR, reason="stop")
    del first

    second = ReconciliationService(seeded_db, spec)
    with pytest.raises(ActorSuspended) as exc:
        second.propose_match(gl, [sl], MatchType.EXACT, AGENT)
    row = _refusals(seeded_db)[-1]
    assert row["id"] == exc.value.audit_id
    _assert_refusal_evidence(row, actor_id=AGENT.id, reason="stop", by=OPERATOR)

    cx = sqlite3.connect(seeded_db.db_path)
    try:
        status = cx.execute("SELECT status FROM actors WHERE id=?", (AGENT.id,)).fetchone()[0]
    finally:
        cx.close()
    assert status == "suspended"
