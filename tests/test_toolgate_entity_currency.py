"""Per-entity materiality and currency conversion in the tool-call gate (#94)."""

from __future__ import annotations

import shutil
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
