"""Tool-gate field binding and per-rule approval TTL (#114).

A rule's `bind` scopes what an approval covers to the listed input paths,
the recorded top-level key set guards against fields the tool grows later,
and `approval_ttl` replaces the default approval lifetime for a rule's
approvals, fixed on the approval record at approval time.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from closegate_engine.config import EngineSettings
from closegate_engine.store import db as dbmod
from closegate_engine.toolgate import (
    ToolCall,
    ToolGate,
    ToolGateError,
    approval_key,
    load_map,
)
from closegate_policy.clock import fake_now

AGENT = "llm:claude-code"
START = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

MAP = """\
tools:
  "mcp__bank__pay":
    effect: write
    amount: amount
    require_approval: true
    bind: [amount, account]
    approval_ttl: PT5M
  "mcp__bank__wire":
    effect: write
    amount: amount
    require_approval: true
    approval_ttl: PT1H
"""


def _write_map(tmp_path: Path, text: str = MAP, name: str = "map.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


@pytest.fixture
def gate(settings: EngineSettings, tmp_path: Path) -> ToolGate:
    with ToolGate(settings, load_map(_write_map(tmp_path))) as g:
        yield g


def _pay(**overrides) -> ToolCall:
    tool_input = {"amount": 500, "account": "1010", "client_id": "run-1"}
    tool_input.update(overrides)
    return ToolCall(tool_name="mcp__bank__pay", tool_input=tool_input, actor_id=AGENT)


def _audit(settings: EngineSettings) -> list[dict]:
    cx = dbmod.connect(settings.db_path)
    try:
        rows = cx.execute(
            "SELECT id, actor_id, event_type, payload_json FROM audit_events "
            "WHERE event_type LIKE 'TOOL_CALL_%' ORDER BY id"
        ).fetchall()
        return [dict(r) | {"payload": json.loads(r["payload_json"])} for r in rows]
    finally:
        cx.close()


def _payloads(settings: EngineSettings, event_type: str) -> list[dict]:
    return [r["payload"] for r in _audit(settings) if r["event_type"] == event_type]


# -- Map loading ---------------------------------------------------------------


def test_bind_and_ttl_load_onto_the_rule(tmp_path: Path):
    gate_map = load_map(_write_map(tmp_path))
    pay = gate_map.rule_for("mcp__bank__pay")
    assert pay.bind == ("amount", "account")
    assert pay.approval_ttl == timedelta(minutes=5)
    assert pay.approval_ttl_text == "PT5M"
    wire = gate_map.rule_for("mcp__bank__wire")
    assert wire.bind is None
    assert wire.approval_ttl == timedelta(hours=1)


def test_empty_bind_is_rejected_at_load(tmp_path: Path):
    path = _write_map(
        tmp_path,
        'tools:\n  "mcp__bank__pay":\n    effect: write\n    require_approval: true\n'
        "    bind: []\n",
    )
    with pytest.raises(ToolGateError, match="empty bind"):
        load_map(path)


def test_bind_must_be_a_list_of_field_paths(tmp_path: Path):
    path = _write_map(
        tmp_path,
        'tools:\n  "mcp__bank__pay":\n    effect: write\n    bind: amount\n',
    )
    with pytest.raises(ToolGateError, match="list of field paths"):
        load_map(path)
    path = _write_map(
        tmp_path,
        'tools:\n  "mcp__bank__pay":\n    effect: write\n    bind: [""]\n',
        name="map2.yaml",
    )
    with pytest.raises(ToolGateError, match="field paths"):
        load_map(path)


def test_bad_approval_ttl_is_rejected_at_load(tmp_path: Path):
    for i, ttl in enumerate(("soon", "P1Y", "PT0S", "5")):
        path = _write_map(
            tmp_path,
            f'tools:\n  "mcp__bank__pay":\n    effect: write\n    approval_ttl: {ttl}\n',
            name=f"map{i}.yaml",
        )
        with pytest.raises(ToolGateError, match="ISO 8601 duration"):
            load_map(path)


def test_approval_key_scoping(tmp_path: Path):
    gate_map = load_map(_write_map(tmp_path))
    rule = gate_map.rule_for("mcp__bank__pay")
    call = _pay()
    assert approval_key(call) == call.fingerprint
    scoped = approval_key(call, rule)
    assert scoped != call.fingerprint
    assert approval_key(_pay(client_id="run-2"), rule) == scoped
    assert approval_key(_pay(amount=600), rule) != scoped


# -- Binding behaviour ---------------------------------------------------------


def test_retry_changing_only_an_unbound_field_uses_the_approval(gate):
    first = gate.decide(_pay())
    assert first.decision == "requires_human_approval"
    # Still pending: a retry with a fresh client id is the same request.
    assert gate.decide(_pay(client_id="run-2")).request_id == first.request_id

    gate.approve(first.request_id, "human:alice", "Invoice 12, checked")
    retry = gate.decide(_pay(client_id="run-3"))
    assert (retry.decision, retry.reason) == ("allow", "APPROVED_BY_HUMAN")
    # Single use still holds.
    assert gate.decide(_pay()).decision == "requires_human_approval"


def test_retry_changing_a_bound_field_needs_a_new_approval(gate):
    first = gate.decide(_pay())
    gate.approve(first.request_id, "human:alice", "ok")
    changed = gate.decide(_pay(amount=600))
    assert changed.decision == "requires_human_approval"
    assert changed.request_id != first.request_id
    # The changed retry did not consume the approval it did not match.
    assert gate.decide(_pay()).decision == "allow"


def test_new_top_level_key_on_retry_does_not_match(gate):
    first = gate.decide(_pay())
    gate.approve(first.request_id, "human:alice", "ok")
    grown = gate.decide(_pay(destination_account="9999"))
    assert grown.decision == "requires_human_approval"
    assert grown.request_id != first.request_id
    # The approval still covers the shape it was recorded for.
    assert gate.decide(_pay()).decision == "allow"


def test_new_top_level_key_while_pending_opens_its_own_request(gate):
    first = gate.decide(_pay())
    grown = gate.decide(_pay(destination_account="9999"))
    assert grown.decision == "requires_human_approval"
    assert grown.request_id != first.request_id
    assert {r["request_id"] for r in gate.pending()} == {first.request_id, grown.request_id}


def test_removing_an_unbound_field_still_matches(gate):
    first = gate.decide(_pay())
    gate.approve(first.request_id, "human:alice", "ok")
    leaner = ToolCall(
        tool_name="mcp__bank__pay",
        tool_input={"amount": 500, "account": "1010"},
        actor_id=AGENT,
    )
    assert gate.decide(leaner).decision == "allow"


def test_without_bind_the_whole_input_still_binds(gate):
    call = ToolCall(
        tool_name="mcp__bank__wire",
        tool_input={"amount": 500, "client_id": "run-1"},
        actor_id=AGENT,
    )
    first = gate.decide(call)
    gate.approve(first.request_id, "human:alice", "ok")
    changed = ToolCall(
        tool_name="mcp__bank__wire",
        tool_input={"amount": 500, "client_id": "run-2"},
        actor_id=AGENT,
    )
    assert gate.decide(changed).decision == "requires_human_approval"
    assert gate.decide(call).decision == "allow"


# -- TTL behaviour -------------------------------------------------------------


def test_map_ttl_expires_the_approval(gate, settings):
    with fake_now(START):
        rid = gate.decide(_pay()).request_id
        gate.approve(rid, "human:alice", "ok")
    with fake_now(START + timedelta(minutes=4)):
        assert gate.decide(_pay()).decision == "allow"

    with fake_now(START):
        rid = gate.decide(_pay()).request_id
        gate.approve(rid, "human:alice", "ok")
    with fake_now(START + timedelta(minutes=6)):
        late = gate.decide(_pay())
    assert late.decision == "requires_human_approval"
    assert "expired" in late.detail
    assert _payloads(settings, "TOOL_CALL_APPROVAL_REQUIRED")[-1]["approval_status"] == "expired"


def test_recorded_ttl_survives_a_map_change(settings: EngineSettings, tmp_path: Path):
    short = _write_map(tmp_path, MAP, name="short.yaml")
    long = _write_map(
        tmp_path, MAP.replace("approval_ttl: PT5M", "approval_ttl: PT2H"), name="long.yaml"
    )
    # Approved under PT5M; the map now says PT2H. The recorded TTL governs.
    with ToolGate(settings, load_map(short)) as gate:
        with fake_now(START):
            rid = gate.decide(_pay()).request_id
            gate.approve(rid, "human:alice", "ok")
    with ToolGate(settings, load_map(long)) as gate:
        with fake_now(START + timedelta(minutes=10)):
            late = gate.decide(_pay())
    assert late.decision == "requires_human_approval"
    assert "expired" in late.detail

    # Approved under PT2H; the map now says PT5M. Still usable at +10 minutes.
    other = ToolCall(
        tool_name="mcp__bank__pay",
        tool_input={"amount": 700, "account": "1010", "client_id": "run-9"},
        actor_id=AGENT,
    )
    with ToolGate(settings, load_map(long)) as gate:
        with fake_now(START):
            rid = gate.decide(other).request_id
            gate.approve(rid, "human:alice", "ok")
    with ToolGate(settings, load_map(short)) as gate:
        with fake_now(START + timedelta(minutes=10)):
            assert gate.decide(other).decision == "allow"


def test_approval_record_carries_the_contract(gate, settings):
    with fake_now(START):
        rid = gate.decide(_pay()).request_id
        gate.approve(rid, "human:alice", "ok")

    request = _payloads(settings, "TOOL_CALL_APPROVAL_REQUIRED")[0]
    assert request["bind"] == ["amount", "account"]
    assert request["approval_ttl"] == "PT5M"
    assert request["input_keys"] == ["account", "amount", "client_id"]

    approved = _payloads(settings, "TOOL_CALL_APPROVED")[0]
    assert approved["bind"] == ["amount", "account"]
    assert approved["approval_ttl"] == "PT5M"
    assert approved["input_keys"] == ["account", "amount", "client_id"]
    assert approved["expires_at"] == (START + timedelta(minutes=5)).isoformat()

    cx = dbmod.connect(settings.db_path)
    try:
        row = cx.execute(
            "SELECT expires_at FROM toolgate_approvals WHERE request_id=?", (rid,)
        ).fetchone()
    finally:
        cx.close()
    assert row["expires_at"] == (START + timedelta(minutes=5)).isoformat()

    pending = gate.pending()
    assert pending == []  # the request was decided above
    with fake_now(START):
        held = gate.decide(_pay(amount=900))
    entry = next(r for r in gate.pending() if r["request_id"] == held.request_id)
    assert entry["bind"] == ["amount", "account"]
    assert entry["approval_ttl"] == "PT5M"
    assert entry["input_keys"] == ["account", "amount", "client_id"]
