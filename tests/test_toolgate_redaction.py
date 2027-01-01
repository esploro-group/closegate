"""Redaction of tool-call arguments before they reach the append-only audit log (#175)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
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
from rich.console import Console
from typer.testing import CliRunner

AGENT = "llm:agent"
APPROVER = "human:approver"
IBAN = "GB82 WEST 1234 5698 7654 32"
EMAIL = "alice@example.com"


def _write_map(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "tool-gate.yaml"
    p.write_text(body, encoding="utf-8")
    return p


def _audit(settings: EngineSettings) -> list[dict]:
    cx = dbmod.connect(settings.db_path)
    try:
        rows = cx.execute(
            "SELECT event_type, payload_json FROM audit_events "
            "WHERE event_type LIKE 'TOOL_CALL_%' ORDER BY id"
        ).fetchall()
        return [
            {"event_type": r["event_type"], "payload": json.loads(r["payload_json"])} for r in rows
        ]
    finally:
        cx.close()


WIRE_MAP = """\
redact_patterns: [email, iban]
tools:
  "broker__wire":
    effect: write
    amount: amount
    max_amount: 10
    require_approval: true
    redact: [$.iban, $.counterparty.email]
"""


def test_redacted_path_stores_marker_and_fingerprint_is_full_arguments(
    tmp_path: Path, settings: EngineSettings
):
    gate_map = load_map(_write_map(tmp_path, WIRE_MAP))
    call = ToolCall(
        tool_name="broker__wire",
        tool_input={
            "amount": 20,
            "iban": IBAN,
            "counterparty": {"email": EMAIL, "name": "Acme"},
        },
        actor_id=AGENT,
    )
    original = json.dumps(call.tool_input, sort_keys=True)
    with ToolGate(settings, gate_map) as gate:
        d = gate.decide(call)
    assert d.decision == "requires_human_approval"
    # The caller's dict is never mutated: policy evaluation and the fingerprint see full args.
    assert json.dumps(call.tool_input, sort_keys=True) == original
    payload = _audit(settings)[0]["payload"]
    assert payload["tool_input"] == {
        "amount": 20,
        "iban": "[redacted:iban]",
        "counterparty": {"email": "[redacted:counterparty.email]", "name": "Acme"},
    }
    assert IBAN not in json.dumps(payload) and EMAIL not in json.dumps(payload)
    assert "sha256" not in json.dumps(payload["tool_input"])
    assert payload["fingerprint"] == approval_key(call) == call.fingerprint


def test_approval_still_binds_the_changed_redacted_field(tmp_path: Path, settings: EngineSettings):
    gate_map = load_map(_write_map(tmp_path, WIRE_MAP))
    base = {"amount": 20, "iban": IBAN, "counterparty": {"email": EMAIL}}
    call = ToolCall(tool_name="broker__wire", tool_input=base, actor_id=AGENT)
    with ToolGate(settings, gate_map) as gate:
        held = gate.decide(call)
        assert held.decision == "requires_human_approval"
        gate.approve(held.request_id, APPROVER, "checked with treasury")
        released = gate.decide(call)
        assert released.decision == "allow"
        assert released.reason == "APPROVED_BY_HUMAN"

        changed = ToolCall(
            tool_name="broker__wire",
            tool_input={**base, "iban": "DE89370400440532013000"},
            actor_id=AGENT,
        )
        new_hold = gate.decide(changed)
        assert new_hold.decision == "requires_human_approval"
        assert new_hold.request_id != held.request_id
    for row in _audit(settings):
        stored = row["payload"].get("tool_input")
        if stored is not None:
            assert IBAN not in json.dumps(stored)
            assert "DE89370400440532013000" not in json.dumps(stored)


def test_pattern_defaults_catch_unlisted_email_and_iban(tmp_path: Path, settings: EngineSettings):
    gate_map = load_map(
        _write_map(
            tmp_path,
            """\
redact_patterns: [email, iban]
tools:
  "broker__wire":
    effect: write
    require_approval: true
""",
        )
    )
    call = ToolCall(
        tool_name="broker__wire",
        tool_input={
            "amount": 5,
            "primary_contact": EMAIL,
            "settlement_account": IBAN,
            "contacts": [{"email": "bob@example.org"}],
            "note": f"wire to {EMAIL}",  # not a whole-value match: left alone
        },
        actor_id=AGENT,
    )
    with ToolGate(settings, gate_map) as gate:
        assert gate.decide(call).decision == "requires_human_approval"
    stored = _audit(settings)[0]["payload"]["tool_input"]
    assert stored["primary_contact"] == "[redacted:email]"
    assert stored["settlement_account"] == "[redacted:iban]"
    assert stored["contacts"] == [{"email": "[redacted:email]"}]
    assert stored["note"] == f"wire to {EMAIL}"


def test_no_redaction_configured_is_byte_for_byte_unchanged(settings: EngineSettings):
    gate_map = load_map(
        Path(__file__).resolve().parent.parent / "examples/harness-hook/tool-gate.yaml"
    )
    call = ToolCall(
        tool_name="mcp__ledger__post_journal",
        tool_input={"lines": [{"account": "1010", "debit": 100}], "memo": EMAIL},
        actor_id=AGENT,
    )
    with ToolGate(settings, gate_map) as gate:
        gate.decide(call)
    stored = _audit(settings)[0]["payload"]["tool_input"]
    assert json.dumps(stored, sort_keys=True) == json.dumps(call.tool_input, sort_keys=True)


def test_list_paths_and_pending_cli_show_redacted_input_and_fingerprint(
    tmp_path: Path, settings: EngineSettings, monkeypatch
):
    from closegate_engine.cli import app as cli_app

    gate_map = load_map(
        _write_map(
            tmp_path,
            """\
tools:
  "broker__batch":
    effect: write
    require_approval: true
    redact: ["lines[].account"]
""",
        )
    )
    call = ToolCall(
        tool_name="broker__batch",
        tool_input={"lines": [{"account": "1030", "debit": 5}, {"account": "2010", "debit": 7}]},
        actor_id=AGENT,
    )
    with ToolGate(settings, gate_map) as gate:
        d = gate.decide(call)
        pending = gate.pending()
    assert d.decision == "requires_human_approval"
    assert pending[0]["tool_input"]["lines"] == [
        {"account": "[redacted:lines[].account]", "debit": 5},
        {"account": "[redacted:lines[].account]", "debit": 7},
    ]
    assert pending[0]["fingerprint"] == call.fingerprint

    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(settings.db_path))
    res = CliRunner().invoke(cli_app, ["toolgate", "pending", "--json"])
    assert res.exit_code == 0, res.output
    rows = json.loads(res.output)
    assert rows[0]["tool_input"] == pending[0]["tool_input"]
    assert rows[0]["fingerprint"] == call.fingerprint
    assert "1030" not in res.output and "2010" not in res.output

    from closegate_engine import cli as cli_module

    # A fixed wide console: on CI a narrow terminal would wrap the table cell.
    monkeypatch.setattr(cli_module, "console", Console(width=200, color_system=None))
    check = CliRunner().invoke(cli_app, ["toolgate", "check", str(gate_map.path)])
    assert check.exit_code == 0, check.output
    assert "redact lines[].account" in check.output


@pytest.mark.parametrize(
    "body",
    [
        "redact_patterns: [ssn]\ntools:\n  x: {effect: read}\n",
        "redact_patterns: email\ntools:\n  x: {effect: read}\n",
        "unknown_top: true\ntools:\n  x: {effect: read}\n",
        "tools:\n  x: {effect: read, redact: [$.]}\n",
        "tools:\n  x: {effect: read, redact: [123]}\n",
    ],
)
def test_invalid_redaction_config_fails_closed(tmp_path: Path, body: str):
    with pytest.raises(ToolGateError):
        load_map(_write_map(tmp_path, body))


def _wire_call(amount: int, counterparty_iban: str, contact_iban: str = IBAN) -> ToolCall:
    return ToolCall(
        tool_name="broker__wire",
        tool_input={
            "amount": amount,
            "counterparty_iban": counterparty_iban,
            "contact_iban": contact_iban,
        },
        actor_id=AGENT,
    )


def test_redact_patterns_skip_the_fields_a_rolling_window_reads(
    tmp_path: Path, settings: EngineSettings
):
    """A per-IBAN window still counts with ``redact_patterns: [iban]`` (review of #175)."""
    gate_map = load_map(
        _write_map(
            tmp_path,
            """\
redact_patterns: [iban]
tools:
  "broker__wire":
    effect: write
    amount: amount
    max_amount: 1000000
    window: {sum: amount, per: [counterparty_iban], period: P1D, max: 250000}
""",
        )
    )
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    other_iban = "DE89370400440532013000"
    with fake_now(t0), ToolGate(settings, gate_map) as gate:
        assert gate.decide(_wire_call(100000, IBAN)).decision == "allow"
        assert gate.decide(_wire_call(100000, IBAN)).decision == "allow"
        held = gate.decide(_wire_call(60000, IBAN))
        assert (held.decision, held.reason) == ("requires_human_approval", "WINDOW_OVER_LIMIT")
        assert "total 200000" in held.detail and "makes 260000" in held.detail
        # Another counterparty has its own window total.
        assert gate.decide(_wire_call(60000, other_iban)).decision == "allow"
    allowed = [
        row["payload"]["tool_input"]
        for row in _audit(settings)
        if row["event_type"] == "TOOL_CALL_ALLOWED"
    ]
    # The window reads counterparty_iban, so the pattern leaves it raw; a field the gate
    # does not read is still redacted by the same pattern.
    assert allowed[0]["counterparty_iban"] == IBAN
    assert allowed[0]["contact_iban"] == "[redacted:iban]"
    assert allowed[2]["counterparty_iban"] == other_iban


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        (
            "tools:\n  t:\n    effect: write\n    amount: amount\n    max_amount: 10\n"
            "    redact: [$.amount]\n",
            "'amount'",
        ),
        (
            "tools:\n  t:\n    effect: write\n    amount: amount\n    max_amount: 10\n"
            "    when: [{path: counterparty, op: eq, value: Acme}]\n"
            "    redact: [counterparty]\n",
            "'counterparty'",
        ),
        (
            "tools:\n  t:\n    effect: read\n"
            "    when: [{path: iban, op: eq, value: x}]\n    redact: [iban]\n",
            "'iban'",
        ),
        (
            "tools:\n  t:\n    effect: write\n    accounts: [from_account]\n"
            "    redact: [$.from_account]\n",
            "'from_account'",
        ),
        (
            "tools:\n  t:\n    effect: write\n    amount: amount\n"
            "    window: {sum: amount, per: [counterparty], period: P1D, max: 10}\n"
            "    redact: [counterparty]\n",
            "'counterparty'",
        ),
        (
            # redacting a parent would hide the decision field below it
            "tools:\n  t:\n    effect: write\n    amount: amount\n    max_amount: 10\n"
            "    when: [{path: counterparty.name, op: eq, value: Acme}]\n"
            "    redact: [$.counterparty]\n",
            "'counterparty.name'",
        ),
        (
            # another rule for the same tool pattern reads the field to select
            "tools:\n  t:\n    - effect: deny\n"
            "      when: [{path: channel, op: eq, value: internal}]\n"
            "    - effect: read\n      redact: [channel]\n",
            "'channel'",
        ),
        (
            # two globs can select the same tool without either matching the other
            "tools:\n  'pay_*':\n    effect: write\n    amount: amount\n    max_amount: 10\n"
            "    redact: [account]\n"
            "  '*_out':\n    effect: deny\n"
            "    when: [{path: account, op: eq, value: x}]\n",
            "'account'",
        ),
    ],
)
def test_redact_path_overlapping_a_decision_field_is_refused(
    tmp_path: Path, body: str, needle: str
):
    with pytest.raises(ToolGateError) as exc:
        load_map(_write_map(tmp_path, body))
    message = str(exc.value)
    assert "overlaps" in message and "cannot be redacted" in message
    assert needle in message
