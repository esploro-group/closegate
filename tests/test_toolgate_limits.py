"""Tool-gate map limits (#113): per-rule ``max_amount``, ``when`` conditions and
rolling ``window`` sums computed from the audit log."""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from closegate_engine.cli import app
from closegate_engine.config import EngineSettings
from closegate_engine.store import db as dbmod
from closegate_engine.toolgate import ToolCall, ToolGate, ToolGateError, load_map
from closegate_policy.clock import fake_now
from hypothesis import given
from hypothesis import settings as settings_hyp
from hypothesis import strategies as st
from typer.testing import CliRunner

AGENT = "llm:trader"
SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

ORDER_MAP = """
tools:
  "broker__place_order":
    - effect: deny
      when:
        - {path: venue, op: in, value: [DARK1, DARK2]}
    - effect: write
      amount: notional
      max_amount: 5000
      when:
        - {path: side, op: eq, value: sell}
        - {path: quantity, op: gt, value: 1000}
    - effect: write
      amount: notional
      max_amount: 50000
  "broker__wire":
    effect: write
    amount: amount
    max_amount: 100000
    window: {sum: amount, period: P1D, max: 50000}
  "broker__pay":
    effect: write
    amount: amount
    max_amount: 100000
    window: {sum: amount, per: [counterparty], period: PT4H, max: "30000"}
"""


def _map(tmp_path: Path, text: str = ORDER_MAP) -> Path:
    path = tmp_path / "tool-gate.yaml"
    path.write_text(text)
    return path


@pytest.fixture
def map_path(tmp_path: Path) -> Path:
    return _map(tmp_path)


@pytest.fixture
def gate(settings: EngineSettings, map_path: Path):
    with ToolGate(settings, load_map(map_path)) as g:
        yield g


def _order(**fields) -> ToolCall:
    base = {"side": "buy", "quantity": 10, "venue": "XNAS", "notional": 1000}
    return ToolCall(tool_name="broker__place_order", tool_input=base | fields, actor_id=AGENT)


def _wire(amount, **fields) -> ToolCall:
    return ToolCall(
        tool_name="broker__wire", tool_input={"amount": amount} | fields, actor_id=AGENT
    )


def _pay(amount, counterparty: str | None = "ACME") -> ToolCall:
    tool_input: dict = {"amount": amount}
    if counterparty is not None:
        tool_input["counterparty"] = counterparty
    return ToolCall(tool_name="broker__pay", tool_input=tool_input, actor_id=AGENT)


def _events(settings: EngineSettings) -> list[str]:
    cx = dbmod.connect(settings.db_path)
    try:
        rows = cx.execute(
            "SELECT event_type FROM audit_events WHERE event_type LIKE 'TOOL_CALL_%' ORDER BY id"
        ).fetchall()
        return [r["event_type"] for r in rows]
    finally:
        cx.close()


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def test_map_without_new_keys_loads_exactly_as_before():
    gate_map = load_map(
        Path(__file__).resolve().parent.parent / "examples/harness-hook/tool-gate.yaml"
    )
    for rule in gate_map.rules:
        assert (rule.max_amount, rule.when, rule.window, rule.index) == (None, (), None, None)
    post = gate_map.rule_for("mcp__ledger__post_journal")
    assert gate_map.source(post, "amount").endswith("#/tools/mcp__ledger__post_journal/amount")


def test_new_keys_load_as_decimal_and_list_rules_keep_their_index(map_path: Path):
    gate_map = load_map(map_path)
    sell, normal = gate_map.rules[1], gate_map.rules[2]
    assert (sell.index, normal.index) == (1, 2)
    assert sell.max_amount == Decimal("5000") and isinstance(sell.max_amount, Decimal)
    assert sell.when[1].value == Decimal("1000")
    assert gate_map.source(sell, "max_amount").endswith("#/tools/broker__place_order/1/max_amount")
    pay = gate_map.rule_for("broker__pay")
    assert pay.window.max == Decimal("30000") and pay.window.period == timedelta(hours=4)
    assert pay.window.per == ("counterparty",)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("effect: write\n    max_amount: 10", "needs an amount"),
        ("effect: read\n    amount: a\n    max_amount: 10", "needs effect: write"),
        ("effect: write\n    amount: a\n    max_amount: -1", "zero or more"),
        ("effect: write\n    amount: a\n    max_amount: true", "zero or more"),
        ("effect: write\n    amount: a\n    max_amount: lots", "zero or more"),
        ("effect: write\n    when: {path: a, op: eq, value: 1}", "must be a list"),
        ("effect: write\n    when: [{path: a, op: like, value: 1}]", "op must be one of"),
        ("effect: write\n    when: [{path: a, op: eq}]", "exactly path, op and value"),
        ("effect: write\n    when: [{path: a, op: gt, value: big}]", "must be a number"),
        ("effect: write\n    when: [{path: a, op: in, value: x}]", "non-empty list"),
        ("effect: write\n    when: [{path: a, op: eq, value: null}]", "string, number"),
        ("effect: deny\n    window: {sum: a, period: P1D, max: 1}", "needs effect: write"),
        ("effect: write\n    window: {sum: a, period: P1M, max: 1}", "ISO 8601 duration"),
        ("effect: write\n    window: {sum: a, period: PT0S, max: 1}", "ISO 8601 duration"),
        ("effect: write\n    window: {sum: a, period: P1D}", "missing ['max']"),
        ("effect: write\n    window: {sum: a, period: P1D, max: 1, by: x}", "unknown keys"),
        ("effect: write\n    window: {sum: a, per: [1], period: P1D, max: 1}", "field paths"),
    ],
)
def test_bad_new_keys_are_rejected(tmp_path: Path, spec: str, message: str):
    path = _map(tmp_path, f"tools:\n  t:\n    {spec}\n")
    with pytest.raises(ToolGateError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_map(path)


def test_empty_rule_list_is_rejected(tmp_path: Path):
    with pytest.raises(ToolGateError, match="at least one rule"):
        load_map(_map(tmp_path, "tools:\n  t: []\n"))


def test_toolgate_check_prints_the_limits(map_path: Path, monkeypatch):
    from closegate_engine import cli

    monkeypatch.setattr(cli.console, "width", 400)
    result = CliRunner().invoke(app, ["toolgate", "check", str(map_path)])
    assert result.exit_code == 0, result.output
    assert "broker__place_order [1]" in result.output
    assert "max_amount 5000" in result.output
    assert "when venue in [DARK1, DARK2]" in result.output


# ---------------------------------------------------------------------------
# max_amount
# ---------------------------------------------------------------------------


def test_max_amount_replaces_the_policy_threshold_allow(gate):
    # 25,000 is above the policy's 10,000 threshold but within this tool's 50,000.
    decision = gate.decide(_order(notional=25000))
    assert (decision.decision, decision.reason) == ("allow", "WITHIN_POLICY")


def test_max_amount_hold_quotes_the_rule(gate, map_path):
    decision = gate.decide(_order(notional="50,000.01"))
    assert (decision.decision, decision.reason) == (
        "requires_human_approval",
        "MAP_AMOUNT_OVER_LIMIT",
    )
    assert decision.rule_text == "max_amount: 50000"
    assert decision.rule_source == f"{map_path}#/tools/broker__place_order/2/max_amount"
    assert "50000.01" in decision.detail
    assert decision.request_id


def test_max_amount_deny_when_the_amount_cannot_be_read(gate):
    decision = gate.decide(_order(notional="n/a"))
    assert (decision.decision, decision.reason) == ("deny", "AMOUNT_UNREADABLE")


def test_max_amount_hold_can_be_approved_and_used_once(gate):
    held = gate.decide(_order(notional=60000))
    gate.approve(held.request_id, "human:desk-head", "Client block trade, confirmed")
    used = gate.decide(_order(notional=60000))
    assert (used.decision, used.reason) == ("allow", "APPROVED_BY_HUMAN")
    again = gate.decide(_order(notional=60000))
    assert again.decision == "requires_human_approval"


# ---------------------------------------------------------------------------
# when
# ---------------------------------------------------------------------------


def test_when_rule_that_does_not_hold_falls_through_allow(gate):
    # A large buy skips the sell rule and gets the general 50,000 limit.
    decision = gate.decide(_order(side="buy", quantity=5000, notional=20000))
    assert (decision.decision, decision.reason) == ("allow", "WITHIN_POLICY")


def test_when_rule_that_holds_applies_its_own_limit_hold(gate, map_path):
    decision = gate.decide(_order(side="sell", quantity=5000, notional=20000))
    assert (decision.decision, decision.reason) == (
        "requires_human_approval",
        "MAP_AMOUNT_OVER_LIMIT",
    )
    assert decision.rule_source == f"{map_path}#/tools/broker__place_order/1/max_amount"
    small = gate.decide(_order(side="sell", quantity=5000, notional=4000))
    assert small.decision == "allow"


def test_when_rule_with_effect_deny(gate, map_path):
    decision = gate.decide(_order(venue="DARK2"))
    assert (decision.decision, decision.reason) == ("deny", "MAP_DENIES_TOOL")
    assert decision.rule_source == f"{map_path}#/tools/broker__place_order/0/effect"


def test_when_field_that_cannot_be_read_denies(gate, map_path, settings):
    call = ToolCall(
        tool_name="broker__place_order",
        tool_input={"side": "sell", "notional": 10},
        actor_id=AGENT,
    )
    decision = gate.decide(call)
    assert (decision.decision, decision.reason) == ("deny", "CONDITION_UNREADABLE")
    assert decision.rule_source == f"{map_path}#/tools/broker__place_order/0/when/0"
    assert "`venue`" in decision.detail
    # quantity is not a number: the sell rule cannot decide, so the call is denied.
    bad_qty = gate.decide(_order(side="sell", quantity="many"))
    assert bad_qty.reason == "CONDITION_UNREADABLE"
    assert bad_qty.rule_source.endswith("#/tools/broker__place_order/1/when/1")
    assert _events(settings) == ["TOOL_CALL_DENIED"] * 2


def test_when_that_no_rule_satisfies_is_unmapped(tmp_path, settings):
    path = _map(
        tmp_path,
        "tools:\n  t:\n    effect: write\n    when: [{path: side, op: eq, value: buy}]\n",
    )
    with ToolGate(settings, load_map(path)) as gate:
        decision = gate.decide(ToolCall(tool_name="t", tool_input={"side": "sell"}, actor_id=AGENT))
    assert (decision.decision, decision.reason) == ("deny", "UNMAPPED_TOOL")
    assert "whose `when` conditions hold" in decision.detail


@pytest.mark.parametrize(
    ("op", "value", "field", "expected"),
    [
        ("eq", "sell", "sell", True),
        ("eq", "sell", "buy", False),
        ("ne", "sell", "buy", True),
        ("eq", 1000, "1,000", True),
        ("eq", 1000, "1000.00", True),
        ("eq", "1030", 1030, True),
        ("eq", True, True, True),
        ("eq", True, "true", False),
        ("gt", 1000, 1000, False),
        ("gte", 1000, 1000, True),
        ("lt", "0.1", "0.05", True),
        ("lte", 5, 6, False),
        ("in", ["XNAS", "XNYS"], "XNYS", True),
        ("in", ["XNAS", "XNYS"], "XLON", False),
        ("in", [1, 2], "2", True),
        ("gt", 1, "abc", None),
        ("gt", 1, True, None),
        ("eq", 1000, "abc", None),
        ("in", [1, 2], "abc", None),
        ("eq", "x", None, None),
        ("eq", "x", {"a": 1}, None),
        ("gt", 1, "NaN", None),
    ],
)
def test_condition_operators(tmp_path, op, value, field, expected):
    spec = json.dumps({"path": "f", "op": op, "value": value})
    gate_map = load_map(_map(tmp_path, f"tools:\n  t:\n    effect: read\n    when: [{spec}]\n"))
    rule, unreadable = gate_map.select("t", {"f": field})
    if expected is None:
        assert unreadable is not None
    else:
        assert unreadable is None
        assert (rule is not None) is expected


def test_condition_over_a_list_needs_every_value(tmp_path):
    spec = '{path: "lines[].account", op: in, value: ["4000", "4010"]}'
    gate_map = load_map(_map(tmp_path, f"tools:\n  t:\n    effect: read\n    when: [{spec}]\n"))
    ok = {"lines": [{"account": "4000"}, {"account": 4010}]}
    mixed = {"lines": [{"account": "4000"}, {"account": "1030"}]}
    assert gate_map.rule_for("t", ok) is not None
    assert gate_map.rule_for("t", mixed) is None
    assert gate_map.select("t", {"lines": []})[1] is not None


# ---------------------------------------------------------------------------
# window
# ---------------------------------------------------------------------------


def test_window_allows_until_the_call_that_would_go_over(gate, map_path, settings):
    with fake_now(T0):
        assert gate.decide(_wire(9000)).decision == "allow"
    with fake_now(T0 + timedelta(hours=1)):
        assert gate.decide(_wire(9000)).decision == "allow"
    with fake_now(T0 + timedelta(hours=2)):
        assert gate.decide(_wire(9000)).decision == "allow"
    with fake_now(T0 + timedelta(hours=3)):
        assert gate.decide(_wire(9000)).decision == "allow"
    with fake_now(T0 + timedelta(hours=4)):
        assert gate.decide(_wire(9000)).decision == "allow"  # 45,000 so far
        held = gate.decide(_wire(9000))  # would make 54,000
        exact = gate.decide(_wire(5000))  # exactly 50,000 is within the limit
    assert (held.decision, held.reason) == ("requires_human_approval", "WINDOW_OVER_LIMIT")
    assert held.rule_text == "window: {sum: amount, period: P1D, max: 50000}"
    assert held.rule_source == f"{map_path}#/tools/broker__wire/window"
    assert "total 45000" in held.detail and "makes 54000" in held.detail
    assert held.request_id
    assert exact.decision == "allow"
    assert _events(settings).count("TOOL_CALL_APPROVAL_REQUIRED") == 1


def test_window_sum_survives_a_restart_and_rolls_off(settings, map_path):
    with fake_now(T0), ToolGate(settings, load_map(map_path)) as gate:
        assert gate.decide(_wire(40000)).decision == "allow"
    # A new process on the same book sees the earlier call.
    with fake_now(T0 + timedelta(hours=23)), ToolGate(settings, load_map(map_path)) as gate:
        assert gate.decide(_wire(20000)).reason == "WINDOW_OVER_LIMIT"
    with fake_now(T0 + timedelta(days=1)), ToolGate(settings, load_map(map_path)) as gate:
        # The 40,000 call is now exactly one period old and out of the window.
        assert gate.decide(_wire(20000)).decision == "allow"


def test_window_cannot_be_reset_from_the_tool_input(gate):
    with fake_now(T0):
        gate.decide(_wire(45000))
        held = gate.decide(_wire(10000, decided_at="2000-01-01T00:00:00.000000+00:00"))
    assert held.reason == "WINDOW_OVER_LIMIT"


def test_window_counts_sizes_not_net_amounts(gate):
    with fake_now(T0):
        assert gate.decide(_wire(-30000)).decision == "allow"
        assert gate.decide(_wire(30000)).reason == "WINDOW_OVER_LIMIT"


def test_window_ignores_held_and_denied_calls(gate):
    with fake_now(T0):
        assert gate.decide(_wire(60000)).reason == "WINDOW_OVER_LIMIT"
        assert gate.decide(_wire("bad")).reason == "AMOUNT_UNREADABLE"
        assert gate.decide(_wire(50000)).decision == "allow"


def test_window_counts_an_approved_call_once_it_is_used(gate):
    with fake_now(T0):
        gate.decide(_wire(45000))
        held = gate.decide(_wire(10000))
        gate.approve(held.request_id, "human:treasurer", "Payroll top-up, expected")
        used = gate.decide(_wire(10000))
        assert (used.decision, used.reason) == ("allow", "APPROVED_BY_HUMAN")
        # 55,000 used: even a small wire now needs a human.
        assert gate.decide(_wire(1)).reason == "WINDOW_OVER_LIMIT"


def test_window_per_field_keeps_separate_totals(gate):
    with fake_now(T0):
        assert gate.decide(_pay(25000, "ACME")).decision == "allow"
        assert gate.decide(_pay(25000, "GLOBEX")).decision == "allow"
        held = gate.decide(_pay(10000, "ACME"))
    assert held.reason == "WINDOW_OVER_LIMIT"
    assert 'counterparty = ["ACME"]' in held.detail
    with fake_now(T0 + timedelta(hours=4, seconds=1)):
        assert gate.decide(_pay(10000, "ACME")).decision == "allow"


def test_window_max_amount_hold_comes_first(gate):
    with fake_now(T0):
        decision = gate.decide(_pay(150000, "ACME"))
    assert decision.reason == "MAP_AMOUNT_OVER_LIMIT"


def test_window_deny_when_its_fields_cannot_be_read(gate, map_path):
    with fake_now(T0):
        missing_per = gate.decide(_pay(100, counterparty=None))
    assert (missing_per.decision, missing_per.reason) == ("deny", "WINDOW_UNREADABLE")
    assert missing_per.rule_source == f"{map_path}#/tools/broker__pay/window"
    assert "`counterparty`" in missing_per.detail


def test_window_sum_path_can_differ_from_amount(tmp_path, settings):
    path = _map(
        tmp_path,
        "tools:\n  t:\n    effect: write\n    amount: fee\n"
        "    window: {sum: notional, period: P1D, max: 100}\n",
    )
    with fake_now(T0), ToolGate(settings, load_map(path)) as gate:
        unreadable = gate.decide(ToolCall(tool_name="t", tool_input={"fee": 1}, actor_id=AGENT))
        assert unreadable.reason == "WINDOW_UNREADABLE"
        ok = gate.decide(
            ToolCall(tool_name="t", tool_input={"fee": 1, "notional": 90}, actor_id=AGENT)
        )
        assert ok.decision == "allow"
        held = gate.decide(
            ToolCall(tool_name="t", tool_input={"fee": 1, "notional": 20}, actor_id=AGENT)
        )
        assert held.reason == "WINDOW_OVER_LIMIT"


def test_window_only_counts_calls_sent_to_the_same_rule(tmp_path, settings):
    path = _map(
        tmp_path,
        """
tools:
  "t":
    - effect: write
      amount: amount
      when: [{path: side, op: eq, value: sell}]
      window: {sum: amount, period: P1D, max: 1000}
    - effect: write
      amount: amount
""",
    )
    with fake_now(T0), ToolGate(settings, load_map(path)) as gate:
        buy = ToolCall(tool_name="t", tool_input={"side": "buy", "amount": 5000}, actor_id=AGENT)
        sell = ToolCall(tool_name="t", tool_input={"side": "sell", "amount": 900}, actor_id=AGENT)
        assert gate.decide(buy).decision == "allow"
        assert gate.decide(sell).decision == "allow"
        big_sell = ToolCall(
            tool_name="t", tool_input={"side": "sell", "amount": 200}, actor_id=AGENT
        )
        assert gate.decide(big_sell).reason == "WINDOW_OVER_LIMIT"


def test_window_counts_rows_written_before_decided_at_existed(settings, map_path):
    """Older allowed rows have no decided_at; the row's own UTC ts is used for them."""
    from closegate_engine.domain.models import AuditEvent
    from closegate_engine.store.repos import AuditRepo

    cx = dbmod.connect(settings.db_path)
    try:
        dbmod.apply_schema(cx)
        with dbmod.tx(cx):
            AuditRepo.write(
                cx,
                AuditEvent(
                    actor_id="engine:v1",
                    event_type="TOOL_CALL_ALLOWED",
                    payload_json={"tool_name": "broker__wire", "tool_input": {"amount": 45000}},
                ),
            )
    finally:
        cx.close()
    with ToolGate(settings, load_map(map_path)) as gate:
        # No fake_now here: the legacy row's ts is SQLite's real UTC clock.
        assert gate.decide(_wire(10000)).reason == "WINDOW_OVER_LIMIT"


def test_window_suspended_actor_is_still_denied(gate, settings):
    from closegate_engine.engine.actor_control import suspend_actor

    with fake_now(T0):
        gate.decide(_wire(1))
        cx = dbmod.connect(settings.db_path)
        try:
            suspend_actor(cx, AGENT, by="human:ops", reason="incident")
        finally:
            cx.close()
        decision = gate.decide(_wire(60000))
    assert (decision.decision, decision.reason) == ("deny", "ACTOR_SUSPENDED")


@settings_hyp(max_examples=25, deadline=None)
@given(
    steps=st.lists(
        st.tuples(st.integers(min_value=-20000, max_value=20000), st.integers(0, 600)),
        min_size=1,
        max_size=12,
    )
)
def test_window_allowed_total_never_exceeds_max(steps):
    """Without a human approval, allowed wires in any rolling day stay within the max."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        s = EngineSettings(db_path=root / "recon.db", seed_dir=SEED_DIR)
        gate_map = load_map(_map(root))
        allowed: list[tuple[datetime, Decimal]] = []
        when = T0
        with ToolGate(s, gate_map) as gate:
            for amount, minutes in steps:
                when += timedelta(minutes=minutes * 5)
                with fake_now(when):
                    if gate.decide(_wire(amount)).decision == "allow":
                        allowed.append((when, abs(Decimal(amount))))
        for end, _ in allowed:
            in_window = sum(
                (a for t, a in allowed if end - timedelta(days=1) < t <= end), Decimal(0)
            )
            assert in_window <= Decimal("50000")
