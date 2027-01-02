"""Per-entity materiality and currency conversion in the tool-call gate (#94)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from closegate_engine.cli import app
from closegate_engine.config import EngineSettings
from closegate_engine.toolgate import (
    ToolCall,
    ToolGate,
    ToolGateError,
    load_map,
)
from closegate_policy.clock import gate_now_utc
from closegate_policy.fx import FxRate
from typer.testing import CliRunner

REPO = Path(__file__).resolve().parent.parent
AGENT = "llm:trader"

EXCHANGE_MAP = """\
tools:
  broker__wire:
    effect: write
    amount: amount
    currency: currency
    entity: entity
"""


def _map(tmp_path: Path, body: str = EXCHANGE_MAP) -> Path:
    path = tmp_path / "tool-gate.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _wire(**fields) -> ToolCall:
    base = {"amount": 100, "currency": "USD", "entity": "us"}
    return ToolCall(tool_name="broker__wire", tool_input=base | fields, actor_id=AGENT)


@pytest.fixture
def entity_settings(settings: EngineSettings, tmp_path: Path) -> EngineSettings:
    """Settings whose policy.yaml sets a global threshold and one entity override."""
    seed = tmp_path / "seed"
    seed.mkdir()
    shutil.copy(REPO / "seed" / "matching_spec.json", seed / "matching_spec.json")
    (seed / "entities.json").write_text('[{"entity_id":"uk"},{"entity_id":"us"}]')
    (seed / "gl_entries.json").write_text("[]")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        'materiality_threshold_usd: "10000"\nentity_materiality_overrides: {uk: "5000"}\n'
    )
    return settings.model_copy(update={"seed_dir": seed, "policy_path": policy})


@pytest.fixture
def gate(entity_settings: EngineSettings, tmp_path: Path):
    with ToolGate(entity_settings, load_map(_map(tmp_path))) as g:
        yield g


def test_without_the_new_keys_nothing_changes(settings: EngineSettings, tmp_path: Path):
    gate_map = load_map(_map(tmp_path, "tools:\n  t:\n    effect: write\n    amount: a\n"))
    (rule,) = gate_map.rules
    assert (rule.entity, rule.currency) == (None, None)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("effect: write\n    currency: currency", "needs an amount"),
        ("effect: write\n    entity: entity", "needs an amount"),
        ("effect: read\n    amount: a\n    entity: entity", "needs effect: write"),
        ("effect: deny\n    amount: a\n    currency: currency", "needs effect: write"),
        ("effect: write\n    amount: a\n    entity: 5", "must be a field path"),
        ("effect: write\n    amount: a\n    currency: []", "must be a field path"),
        ("effect: write\n    amount: a\n    currency: ' '", "must be a field path"),
        (
            "effect: write\n    amount: a\n    currency: currency\n    window: "
            "{sum: a, period: P1D, max: 10}",
            "cannot be combined with window",
        ),
    ],
)
def test_bad_new_keys_are_rejected(tmp_path: Path, spec: str, message: str):
    path = _map(tmp_path, f"tools:\n  t:\n    {spec}\n")
    with pytest.raises(ToolGateError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_map(path)


def test_entity_and_currency_paths_cannot_be_redacted(tmp_path: Path):
    path = _map(
        tmp_path,
        "tools:\n  t:\n    effect: write\n    amount: a\n    entity: entity\n"
        "    currency: currency\n    redact: [entity]\n",
    )
    with pytest.raises(ToolGateError, match="cannot be redacted"):
        load_map(path)
    path = _map(
        tmp_path,
        "tools:\n  t:\n    effect: write\n    amount: a\n    currency: currency\n"
        "    redact: [currency]\n",
    )
    with pytest.raises(ToolGateError, match="cannot be redacted"):
        load_map(path)


def test_new_fields_load_and_toolgate_check_prints_them(tmp_path: Path, monkeypatch):
    gate_map = load_map(_map(tmp_path))
    (rule,) = gate_map.rules
    assert (rule.entity, rule.currency) == ("entity", "currency")
    from closegate_engine import cli

    monkeypatch.setattr(cli.console, "width", 400)
    result = CliRunner().invoke(app, ["toolgate", "check", str(tmp_path / "tool-gate.yaml")])
    assert result.exit_code == 0, result.output
    assert "entity entity" in result.output
    assert "currency currency" in result.output


# ---------------------------------------------------------------------------
# Per-entity thresholds
# ---------------------------------------------------------------------------


def test_entity_override_is_the_threshold(gate):
    assert gate.decide(_wire(amount=4000, entity="uk")).decision == "allow"
    held = gate.decide(_wire(amount=6000, entity="uk"))
    assert (held.decision, held.reason) == (
        "requires_human_approval",
        "MATERIALITY_OVER_THRESHOLD",
    )
    assert "uk" in held.rule_text and "5000" in held.rule_text
    assert held.rule_source.endswith("#/entity_materiality_overrides/uk")
    assert "5000" in held.detail and "6000" in held.detail


def test_entity_without_an_override_uses_the_global_threshold(gate):
    assert gate.decide(_wire(amount=9000, entity="us")).decision == "allow"
    held = gate.decide(_wire(amount=11000, entity="us"))
    assert (held.decision, held.reason) == (
        "requires_human_approval",
        "MATERIALITY_OVER_THRESHOLD",
    )
    assert "10000" in held.detail
    assert held.rule_source.endswith("policy.yaml#/materiality_threshold_usd")


def test_unknown_entity_gets_the_strictest_threshold(gate):
    # The policy knows uk and us; a typo must not pick up the higher global limit.
    assert gate.decide(_wire(amount=4000, entity="xx")).decision == "allow"
    held = gate.decide(_wire(amount=6000, entity="xx"))
    assert (held.decision, held.reason) == (
        "requires_human_approval",
        "MATERIALITY_OVER_THRESHOLD",
    )
    assert "xx" in held.rule_text and "5000" in held.rule_text
    assert held.rule_source.endswith("#/entity_materiality_overrides")


def test_entity_rule_without_any_overrides_uses_the_global_policy_clause(
    settings: EngineSettings, tmp_path: Path
):
    # The default seed has no policy.yaml: no per-entity thresholds exist.
    with ToolGate(settings, load_map(_map(tmp_path))) as gate:
        assert gate.decide(_wire(amount=9000, entity="uk")).decision == "allow"
        held = gate.decide(_wire(amount=11000, entity="uk"))
        assert (held.decision, held.reason) == (
            "requires_human_approval",
            "MATERIALITY_OVER_THRESHOLD",
        )
        assert "10000" in held.detail


def test_unreadable_or_ambiguous_entity_is_denied(gate):
    missing = ToolCall(
        tool_name="broker__wire",
        tool_input={"amount": 100, "currency": "USD"},
        actor_id=AGENT,
    )
    denied = gate.decide(missing)
    assert (denied.decision, denied.reason) == ("deny", "ENTITY_UNREADABLE")
    assert "entity" in denied.detail
    number = gate.decide(_wire(entity=7))
    assert (number.decision, number.reason) == ("deny", "ENTITY_UNREADABLE")
    disagree = ToolCall(
        tool_name="broker__wire",
        tool_input={"amount": 100, "currency": "USD", "entity": ["uk", "us"]},
        actor_id=AGENT,
    )
    denied = gate.decide(disagree)
    assert (denied.decision, denied.reason) == ("deny", "ENTITY_UNREADABLE")
    assert "not a string" in denied.detail


def test_disagreeing_entity_values_are_denied(gate, tmp_path: Path):
    body = (
        "tools:\n  broker__pay:\n    effect: write\n    amount: lines[].amount\n"
        "    entity: lines[].entity\n"
    )
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as multi:
        call = ToolCall(
            tool_name="broker__pay",
            tool_input={
                "lines": [
                    {"amount": 10, "entity": "uk"},
                    {"amount": 10, "entity": "us"},
                ]
            },
            actor_id=AGENT,
        )
        denied = multi.decide(call)
        assert (denied.decision, denied.reason) == ("deny", "ENTITY_UNREADABLE")
        assert "disagree" in denied.detail


# ---------------------------------------------------------------------------
# Currency conversion
# ---------------------------------------------------------------------------


def test_amount_is_converted_before_the_threshold(gate):
    # 10000 EUR at 1.10 is 11000 USD: above the us global threshold.
    held = gate.decide(_wire(amount=10000, currency="EUR", entity="us"))
    assert (held.decision, held.reason) == (
        "requires_human_approval",
        "MATERIALITY_OVER_THRESHOLD",
    )
    assert "10000 EUR" in held.detail and "11000" in held.detail and "USD" in held.detail
    # 4000 EUR is 4400 USD: within it.
    assert gate.decide(_wire(amount=4000, currency="EUR", entity="us")).decision == "allow"
    # The conversion is compared with the entity's threshold, not the global one.
    held = gate.decide(_wire(amount=5000, currency="EUR", entity="uk"))
    assert held.reason == "MATERIALITY_OVER_THRESHOLD"
    assert "5000 EUR" in held.detail and "5500" in held.detail and "USD" in held.detail


def test_lowercase_currency_is_normalised(gate):
    assert gate.decide(_wire(amount=4000, currency="eur", entity="us")).decision == "allow"


def test_unknown_currency_is_denied(gate):
    # XZZ has no rate in any table, so this cannot pass by accident on a shared registry.
    denied = gate.decide(_wire(amount=100, currency="XZZ", entity="us"))
    assert (denied.decision, denied.reason) == ("deny", "CURRENCY_UNKNOWN")
    assert "XZZ" in denied.detail
    assert denied.rule_source.endswith("#/tools/broker__wire/currency")


def test_unreadable_currency_is_denied(gate):
    missing = ToolCall(
        tool_name="broker__wire",
        tool_input={"amount": 100, "entity": "us"},
        actor_id=AGENT,
    )
    denied = gate.decide(missing)
    assert (denied.decision, denied.reason) == ("deny", "CURRENCY_UNREADABLE")
    assert "currency" in denied.detail
    number = gate.decide(_wire(currency=978))
    assert (number.decision, number.reason) == ("deny", "CURRENCY_UNREADABLE")


def test_mixed_currencies_in_one_call_are_denied(gate, tmp_path: Path):
    body = (
        "tools:\n  broker__pay:\n    effect: write\n    amount: lines[].amount\n"
        "    currency: lines[].currency\n"
    )
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as multi:
        call = ToolCall(
            tool_name="broker__pay",
            tool_input={
                "lines": [{"amount": 10, "currency": "EUR"}, {"amount": 10, "currency": "USD"}]
            },
            actor_id=AGENT,
        )
        denied = multi.decide(call)
        assert (denied.decision, denied.reason) == ("deny", "CURRENCY_UNREADABLE")
        assert "disagree" in denied.detail
        same = ToolCall(
            tool_name="broker__pay",
            tool_input={
                "lines": [{"amount": 10, "currency": "EUR"}, {"amount": 10, "currency": "EUR"}]
            },
            actor_id=AGENT,
        )
        assert multi.decide(same).decision == "allow"


def test_max_amount_still_wins_over_the_entity_threshold(gate, tmp_path: Path):
    body = (
        "tools:\n  broker__wire:\n    effect: write\n    amount: amount\n"
        "    currency: currency\n    entity: entity\n    max_amount: 20000\n"
    )
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as capped:
        # Above the uk entity threshold (5000) but below max_amount (20000).
        assert capped.decide(_wire(amount=6000, entity="uk")).decision == "allow"
        # 19000 EUR is 20900 USD: above max_amount.
        held = capped.decide(_wire(amount=19000, currency="EUR", entity="uk"))
        assert (held.decision, held.reason) == (
            "requires_human_approval",
            "MAP_AMOUNT_OVER_LIMIT",
        )
        assert held.rule_text == "max_amount: 20000"
        assert "19000 EUR" in held.detail and "20900" in held.detail and "USD" in held.detail


# ---------------------------------------------------------------------------
# Auditable conversion record and value date
# ---------------------------------------------------------------------------


def _audit_payload(gate, audit_id: int) -> dict:
    cx = sqlite3.connect(gate.settings.db_path)
    try:
        row = cx.execute("SELECT payload_json FROM audit_events WHERE id=?", (audit_id,)).fetchone()
    finally:
        cx.close()
    return json.loads(row[0])


def test_conversion_is_recorded_on_the_decision_and_in_audit_events(gate):
    decision = gate.decide(_wire(amount=10000, currency="EUR", entity="us"))
    today = gate_now_utc().date().isoformat()
    expected = {
        "currency": "EUR",
        "amount": "10000",
        "usd_amount": "11000",
        "rate": "1.10",
        "as_of": today,
        "source": "fixed",
        "date_source": "decision_date",
    }
    assert set(decision.currency_conversion) == set(expected)
    assert decision.currency_conversion["currency"] == "EUR"
    assert Decimal(decision.currency_conversion["amount"]) == Decimal("10000")
    assert Decimal(decision.currency_conversion["usd_amount"]) == Decimal("11000")
    assert Decimal(decision.currency_conversion["rate"]) == Decimal("1.10")
    assert decision.currency_conversion["as_of"] == today
    assert decision.currency_conversion["source"] == "fixed"
    assert decision.currency_conversion["date_source"] == "decision_date"
    assert decision.to_payload()["currency_conversion"] == decision.currency_conversion
    assert (
        _audit_payload(gate, decision.audit_id)["currency_conversion"]
        == decision.currency_conversion
    )


def test_usd_conversion_record_uses_the_identity_rate(gate):
    decision = gate.decide(_wire(amount=100, currency="USD", entity="us"))
    assert decision.currency_conversion == {
        "currency": "USD",
        "amount": "100",
        "usd_amount": "100",
        "rate": "1",
        "as_of": gate_now_utc().date().isoformat(),
        "source": "identity",
        "date_source": "decision_date",
    }


def test_no_conversion_key_without_currency(settings: EngineSettings, tmp_path: Path):
    path = _map(tmp_path, "tools:\n  t:\n    effect: write\n    amount: a\n")
    with ToolGate(settings, load_map(path)) as plain:
        call = ToolCall(tool_name="t", tool_input={"a": 100}, actor_id=AGENT)
        decision = plain.decide(call)
    assert decision.currency_conversion is None
    assert "currency_conversion" not in decision.to_payload()
    assert "currency_conversion" not in _audit_payload(plain, decision.audit_id)


class _DatedFx:
    """FX adapter whose rate depends on the quote date, for value-date tests."""

    name = "dated"

    def get_rate(self, from_currency: str, to_currency: str, as_of: date) -> FxRate:
        rate = (
            Decimal("1.20")
            if as_of == gate_now_utc().date() - timedelta(days=2)
            else Decimal("1.10")
        )
        return FxRate(from_currency, to_currency, rate, as_of, self.name)


def test_value_date_selects_the_rate_for_that_date(gate, tmp_path: Path):
    earlier = (gate_now_utc().date() - timedelta(days=2)).isoformat()
    body = (
        "tools:\n  broker__wire:\n    effect: write\n    amount: amount\n"
        "    currency: currency\n    value_date: value_date\n"
    )
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as dated:
        dated.fx = _DatedFx()
        held = dated.decide(_wire(amount=9000, currency="EUR", entity="us", value_date=earlier))
        assert (held.decision, held.reason) == (
            "requires_human_approval",
            "MATERIALITY_OVER_THRESHOLD",
        )
        assert held.currency_conversion["currency"] == "EUR"
        assert Decimal(held.currency_conversion["amount"]) == Decimal("9000")
        assert Decimal(held.currency_conversion["usd_amount"]) == Decimal("10800")
        assert Decimal(held.currency_conversion["rate"]) == Decimal("1.20")
        assert held.currency_conversion["as_of"] == earlier
        assert held.currency_conversion["source"] == "dated"
        assert held.currency_conversion["date_source"] == "value_date"
        assert (
            _audit_payload(dated, held.audit_id)["currency_conversion"] == held.currency_conversion
        )
        # Without a value date, the decision date's rate (1.10) applies.
        allowed = dated.decide(_wire(amount=9000, currency="EUR", entity="us"))
        assert allowed.decision == "allow"
        assert Decimal(allowed.currency_conversion["rate"]) == Decimal("1.10")
        assert allowed.currency_conversion["date_source"] == "decision_date"


@pytest.mark.parametrize(
    ("value", "reason", "message"),
    [
        (None, "VALUE_DATE_UNREADABLE", "ISO date"),
        ("2027-13-01", "VALUE_DATE_UNREADABLE", "valid date"),
        ("02/01/2027", "VALUE_DATE_UNREADABLE", "ISO date"),
        (123, "VALUE_DATE_UNREADABLE", "ISO date"),
    ],
)
def test_unreadable_value_date_is_denied(gate, tmp_path: Path, value, reason: str, message: str):
    body = (
        "tools:\n  broker__wire:\n    effect: write\n    amount: amount\n"
        "    currency: currency\n    value_date: value_date\n"
    )
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as dated:
        fields = {"amount": 100, "currency": "EUR", "entity": "us", "value_date": value}
        call = ToolCall(tool_name="broker__wire", tool_input=fields, actor_id=AGENT)
        denied = dated.decide(call)
        assert (denied.decision, denied.reason) == ("deny", reason)
        assert message in denied.detail
        assert denied.rule_source.endswith("#/tools/broker__wire/value_date")


def test_disagreeing_value_dates_are_denied(gate, tmp_path: Path):
    body = (
        "tools:\n  broker__pay:\n    effect: write\n    amount: lines[].amount\n"
        "    currency: lines[].currency\n    value_date: lines[].value_date\n"
    )
    earlier = (gate_now_utc().date() - timedelta(days=2)).isoformat()
    earlier_still = (gate_now_utc().date() - timedelta(days=3)).isoformat()
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as dated:
        call = ToolCall(
            tool_name="broker__pay",
            tool_input={
                "lines": [
                    {"amount": 10, "currency": "EUR", "value_date": earlier},
                    {"amount": 10, "currency": "EUR", "value_date": earlier_still},
                ]
            },
            actor_id=AGENT,
        )
        denied = dated.decide(call)
        assert (denied.decision, denied.reason) == ("deny", "VALUE_DATE_UNREADABLE")
        assert "disagree" in denied.detail


def test_future_value_date_is_denied(gate, tmp_path: Path):
    tomorrow = (gate_now_utc().date() + timedelta(days=1)).isoformat()
    body = (
        "tools:\n  broker__wire:\n    effect: write\n    amount: amount\n"
        "    currency: currency\n    value_date: value_date\n"
    )
    with ToolGate(gate.settings, load_map(_map(tmp_path, body))) as dated:
        denied = dated.decide(_wire(amount=100, currency="EUR", entity="us", value_date=tomorrow))
        assert (denied.decision, denied.reason) == ("deny", "VALUE_DATE_FUTURE")
        assert tomorrow in denied.detail


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("effect: write\n    amount: a\n    value_date: d", "needs a currency"),
        ("effect: read\n    amount: a\n    currency: c\n    value_date: d", "needs effect: write"),
        (
            "effect: write\n    amount: a\n    currency: c\n    value_date: 5",
            "must be a field path",
        ),
    ],
)
def test_bad_value_date_key_is_rejected(tmp_path: Path, spec: str, message: str):
    path = _map(tmp_path, f"tools:\n  t:\n    {spec}\n")
    with pytest.raises(ToolGateError, match=message):
        load_map(path)


def test_value_date_cannot_be_redacted_and_prints_in_cli(tmp_path: Path, monkeypatch):
    body = (
        "tools:\n  t:\n    effect: write\n    amount: a\n    currency: c\n"
        "    value_date: d\n    redact: [d]\n"
    )
    with pytest.raises(ToolGateError, match="cannot be redacted"):
        load_map(_map(tmp_path, body))
    from closegate_engine import cli

    monkeypatch.setattr(cli.console, "width", 400)
    result = CliRunner().invoke(
        app, ["toolgate", "check", str(_map(tmp_path, body.replace("    redact: [d]\n", "")))]
    )
    assert result.exit_code == 0, result.output
    assert "value_date d" in result.output
