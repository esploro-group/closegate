"""Reconciliation policy discovery, validation and audit provenance."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path, PureWindowsPath

import pytest
from closegate_engine.cli import app
from closegate_engine.config import load_matching_spec
from closegate_engine.domain.errors import PolicyViolation
from closegate_engine.domain.models import Actor, ActorKind, Match
from closegate_engine.engine.policy import Action, Allow, Policy, RequireHumanApproval
from closegate_engine.engine.service import ReconciliationService
from closegate_policy.clauses import PolicyReason
from typer.testing import CliRunner

ENGINE = Actor(id="engine:review", kind=ActorKind.ENGINE, display_name="Review")


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLOSEGATE_POLICY_PATH", raising=False)
    Path("policy").mkdir()
    return Path("policy/policy.yaml")


def _match(gl="gl", entity=None):
    return Match(
        id="match",
        gl_entry_id=gl,
        entity_id=entity,
        sl_entry_ids=["sl"],
        match_type="exact_match",
        source="engine",
        proposed_by="engine:v1",
        state="PROPOSED_MATCH",
        amount_usd="12000",
    )


def _confirm(settings, account="1010", gl="gl", entity=None):
    gate = Policy(load_matching_spec(settings.matching_spec_path))
    return gate.gate(Action.CONFIRM, _match(gl, entity), ENGINE, {account})


def test_policy_precedence_and_legacy_fallback(settings, project, caplog):
    legacy = _confirm(settings)
    assert isinstance(legacy, RequireHumanApproval)
    assert legacy.clause.rule_source.startswith("matching_spec.json#")
    project.write_text('materiality_threshold_usd: "12000"\n')
    assert isinstance(_confirm(settings), Allow)
    assert "overrides matching_spec.json" in caplog.text
    project.write_text("materiality_threshold_usd: 11999.99\n")
    blocked = _confirm(settings)
    assert isinstance(blocked, RequireHumanApproval)
    assert blocked.clause.rule_source == "policy/policy.yaml#/materiality_threshold_usd"


def test_yaml_rule_source_uses_forward_slashes_on_windows(settings, project):
    project.write_text("materiality_threshold_usd: 11999.99\n")
    spec = load_matching_spec(settings.matching_spec_path)
    # Load the real file first, then simulate a Windows path even on POSIX.
    assert spec._policy is not None
    spec._policy = spec._policy.model_copy(update={"path": PureWindowsPath(r"policy\policy.yaml")})
    gate = Policy(spec)
    blocked = gate.gate(Action.CONFIRM, _match(), ENGINE, {"1010"})
    assert isinstance(blocked, RequireHumanApproval)
    assert blocked.clause.rule_source == "policy/policy.yaml#/materiality_threshold_usd"
    unresolved = gate.clauses[PolicyReason.ENTITY_UNRESOLVED]
    assert unresolved.rule_source == "policy/policy.yaml#/entity_materiality_overrides"


def test_threshold_only_keeps_customer_funds(settings, project):
    project.write_text("materiality_threshold_usd: 20000\n")
    decision = _confirm(settings, "1030")
    assert isinstance(decision, RequireHumanApproval)
    assert decision.clause.rule_source == "matching_spec.json#/constraint_hard_rules/3"
    assert "Customer Funds" in decision.clause.rule_text


def test_threshold_only_rejects_drifted_sensitive_rule(settings, project, tmp_path):
    spec = json.loads(settings.matching_spec_path.read_bytes())
    spec["constraint_hard_rules"][3] = "Account (1030) requires manual approval."
    settings.seed_dir = tmp_path
    settings.matching_spec_path.write_text(json.dumps(spec))
    project.write_text("materiality_threshold_usd: 20000\n")

    with pytest.raises(ValueError, match=r"matching_spec\.json drift: no .*human review"):
        load_matching_spec(settings.matching_spec_path)


@pytest.mark.parametrize(
    "extra",
    ["", "strategies: [{name: fuzzy_match, auto_confirm: false}]\n"],
)
def test_omitted_exact_keeps_spec_restriction(settings, project, tmp_path, extra):
    spec = json.loads(settings.matching_spec_path.read_bytes())
    exact = spec["strategies"][0]
    assert exact["name"] == "exact_match"
    exact.update(auto_confirm=False, auto_confirm_limit_usd=500)
    settings.seed_dir = tmp_path
    settings.matching_spec_path.write_text(json.dumps(spec))
    project.write_text("materiality_threshold_usd: 20000\n" + extra)

    merged = load_matching_spec(settings.matching_spec_path)
    assert merged.strategies[0].auto_confirm is False
    assert merged.strategies[0].auto_confirm_limit_usd == 500
    decision = _confirm(settings)
    assert isinstance(decision, RequireHumanApproval)
    assert decision.clause.rule_source == "matching_spec.json#/strategies/0/auto_confirm"


def test_explicit_yaml_can_enable_disabled_exact(settings, project, tmp_path):
    spec = json.loads(settings.matching_spec_path.read_bytes())
    exact = next(s for s in spec["strategies"] if s["name"] == "exact_match")
    exact["auto_confirm"] = False
    settings.seed_dir = tmp_path
    settings.matching_spec_path.write_text(json.dumps(spec))
    project.write_text(
        "materiality_threshold_usd: 20000\nstrategies: [{name: exact_match, auto_confirm: true}]\n"
    )
    assert isinstance(_confirm(settings), Allow)
    assert isinstance(_confirm(settings, "1030"), RequireHumanApproval)


@pytest.mark.parametrize(
    ("extra", "days"),
    [
        ("", 2),
        ("aged_exception: {calendar: US_FEDERAL}", 2),
        ("aged_exception: {threshold_business_days: 0}", 0),
    ],
)
def test_partial_policy_preserves_spec_rules(settings, project, tmp_path, extra, days):
    spec = json.loads(settings.matching_spec_path.read_bytes())
    spec["constraint_hard_rules"][2] = "Escalate exceptions older than 2 business days."
    settings.seed_dir = tmp_path
    settings.matching_spec_path.write_text(json.dumps(spec))
    project.write_text("materiality_threshold_usd: 20000\n" + extra)
    merged = load_matching_spec(settings.matching_spec_path)
    assert merged.aged_exception_business_days == days
    assert merged.constraint_hard_rules == spec["constraint_hard_rules"]
    clause = Policy(merged).clauses[PolicyReason.LLM_PROPOSAL_REQUIRES_HUMAN]
    assert clause.rule_text == spec["override_policy"]
    assert clause.rule_source == "matching_spec.json#/override_policy"


def test_exact_restriction_without_spec_entry(settings, project, tmp_path):
    spec = json.loads(settings.matching_spec_path.read_bytes())
    spec["strategies"] = [s for s in spec["strategies"] if s["name"] != "exact_match"]
    settings.seed_dir = tmp_path
    settings.matching_spec_path.write_text(json.dumps(spec))
    project.write_text("materiality_threshold_usd: 20000\n")
    assert isinstance(_confirm(settings), RequireHumanApproval)
    project.write_text(
        "materiality_threshold_usd: 20000\nstrategies: [{name: exact_match, auto_confirm: false}]\n"
    )
    decision = _confirm(settings)
    assert isinstance(decision, RequireHumanApproval)
    assert decision.clause.rule_source == "policy/policy.yaml#/strategies/0/auto_confirm"


def test_entity_and_sensitive_accounts(settings, project, tmp_path):
    shutil.copy(settings.matching_spec_path, tmp_path)
    settings.seed_dir = tmp_path
    settings.entities_path.write_text('[{"entity_id":"uk"},{"entity_id":"us"}]')
    settings.gl_entries_path.write_text(
        '[{"entry_id":"gl-uk","entity_id":"uk"},{"entry_id":"gl","entity_id":"us"}]'
    )
    (tmp_path / "chart_of_accounts.json").write_text(
        '[{"code":"2030","sensitivity":"forced_human"}]'
    )
    project.write_text(
        'materiality_threshold_usd: "20000"\n'
        'entity_materiality_overrides: {uk: "500"}\n'
        'account_sensitivity: {"5030": {tier_override: T2, reason: "Review fees"}}\n'
    )
    assert isinstance(_confirm(settings), Allow)
    uk = _confirm(settings, gl="gl-uk")
    assert isinstance(uk, RequireHumanApproval)
    assert uk.clause.rule_source == "policy/policy.yaml#/entity_materiality_overrides/uk"
    fees = _confirm(settings, "5030")
    assert isinstance(fees, RequireHumanApproval)
    assert fees.clause.rule_text == "Review fees"
    assert fees.clause.rule_source == "policy/policy.yaml#/account_sensitivity/5030/tier_override"
    assert isinstance(_confirm(settings, "2030"), RequireHumanApproval)


@pytest.mark.parametrize(
    ("gl", "entity"), [("missing", None), ("untagged", None), ("bad", None), ("uk-gl", "us")]
)
def test_unresolved_entity_requires_review(settings, project, tmp_path, gl, entity):
    shutil.copy(settings.matching_spec_path, tmp_path)
    settings.seed_dir = tmp_path
    settings.gl_entries_path.write_text(
        '[{"entry_id":"untagged"},{"entry_id":"bad","entity_id":"typo"},'
        '{"entry_id":"uk-gl","entity_id":"uk"}]'
    )
    project.write_text(
        "materiality_threshold_usd: 20000\n"
        "entities: [{entity_id: uk}, {entity_id: us}]\n"
        "entity_materiality_overrides: {uk: 500}\n"
    )
    decision = _confirm(settings, gl=gl, entity=entity)
    assert isinstance(decision, RequireHumanApproval)
    assert decision.clause.reason.value == "ENTITY_UNRESOLVED"


def test_single_declaration_does_not_prove_ownership(seeded_db, project):
    project.write_text(
        "materiality_threshold_usd: 1000000\n"
        "entities: [{entity_id: parent}]\n"
        "entity_materiality_overrides: {parent: 900000}\n"
    )
    service = ReconciliationService(seeded_db, load_matching_spec(seeded_db.matching_spec_path))
    result = service.run_recon_pass(ENGINE)
    assert not result.auto_confirmed
    match, clause = result.requires_approval[0]
    assert clause.reason.value == "ENTITY_UNRESOLVED"
    second = Actor(id="engine:second", kind=ActorKind.ENGINE, display_name="Second")
    assert service.confirm_match(match.id, second).requires_human_approval


def test_duplicate_gl_ownership_stops_startup(settings, project, tmp_path):
    shutil.copy(settings.matching_spec_path, tmp_path)
    settings.seed_dir = tmp_path
    settings.gl_entries_path.write_text(
        '[{"entry_id":"gl","entity_id":"uk"},{"entry_id":"gl","entity_id":"us"}]'
    )
    project.write_text(
        "materiality_threshold_usd: 20000\n"
        "entities: [{entity_id: uk}, {entity_id: us}]\n"
        "entity_materiality_overrides: {uk: 500}\n"
    )
    with pytest.raises(ValueError, match="duplicate GL entry_id"):
        _confirm(settings)


def test_unresolved_entity_uses_strictest_rationale_threshold(seeded_db, project):
    project.write_text(
        "materiality_threshold_usd: 1000000\n"
        "entities: [{entity_id: uk}, {entity_id: us}]\n"
        "entity_materiality_overrides: {uk: 0}\n"
    )
    service = ReconciliationService(seeded_db, load_matching_spec(seeded_db.matching_spec_path))
    result = service.run_recon_pass(ENGINE)
    match = next(m for m, _ in result.requires_approval if 0 < m.amount_usd < 1000000)
    human = Actor(id="human:review", kind=ActorKind.HUMAN, display_name="Reviewer")
    with pytest.raises(PolicyViolation):
        service.confirm_match(match.id, human)
    service.confirm_match(match.id, human, "Verified ownership")
    event = service.get_audit_trail(match_id=match.id, event_type="MATCH_CONFIRMED")[0]
    assert event.payload_json["entity_id"] is None
    assert event.payload_json["materiality_threshold_usd"] == "0"


@pytest.mark.parametrize("amount", ["1e100", "1000000000000000.01", "1.001", "1e-100"])
@pytest.mark.parametrize("override", [False, True])
def test_threshold_bounds(settings, project, amount, override):
    if override:
        project.write_text(
            "materiality_threshold_usd: 20000\nentities: [{entity_id: uk}]\n"
            f"entity_materiality_overrides: {{uk: {amount}}}\n"
        )
    else:
        project.write_text(f"materiality_threshold_usd: {amount}\n")
    with pytest.raises(ValueError, match="entity_materiality" if override else "materiality"):
        _confirm(settings)


@pytest.mark.parametrize("amount", ["1e100", "1000000000000000.01", "1.001", "1e-100"])
def test_strategy_limit_bounds(settings, project, amount):
    project.write_text(
        "materiality_threshold_usd: 20000\n"
        "strategies:\n"
        "  - name: exact_match\n"
        "    auto_confirm: true\n"
        f"    auto_confirm_limit_usd: {amount}\n"
    )
    with pytest.raises(ValueError, match="auto_confirm_limit_usd"):
        _confirm(settings)


def test_absolute_policy_size_limit(settings, project, monkeypatch):
    monkeypatch.setenv("CLOSEGATE_POLICY_PATH", str(project.resolve()))
    data = b"materiality_threshold_usd: 1000000000000000.00\n#"
    project.write_bytes(data.ljust(1024 * 1024, b"x"))
    assert isinstance(_confirm(settings), Allow)
    with project.open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(ValueError, match="1 MiB"):
        _confirm(settings)


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("materiality_threshold_usd: 1\ntypo: 4", "typo"),
        ("materiality_threshold_usd: -1", "materiality_threshold_usd"),
        ("materiality_threshold_usd: [", "expected"),
        ("materiality_threshold_usd: &cap 1\nfx_rates: {EUR_USD: *cap}", "aliases"),
        ("materiality_threshold_usd: " + "[" * 40 + "1" + "]" * 40, "nesting"),
        ("materiality_threshold_usd: 1\nmateriality_threshold_usd: 2", "duplicate"),
        ("version: '99.0'", "99.0"),
        ("{}", "materiality_threshold_usd"),
        ("materiality_threshold_usd: 1\nentity_materiality_overrides: {uk: -1}", "uk"),
        (
            "materiality_threshold_usd: 1\nentities: [{entity_id: us}]\n"
            "entity_materiality_overrides: {uk: 2}",
            "unknown entities",
        ),
        ('materiality_threshold_usd: 1\naccount_sensitivity: {"1010": {tier_override: X}}', "X"),
    ],
)
def test_invalid_policy_stops_startup(settings, project, content, problem):
    project.write_text(content)
    with pytest.raises(ValueError) as error:
        _confirm(settings)
    assert str(project) in str(error.value)
    assert problem in str(error.value)


def test_explicit_policy_is_required(settings, project, monkeypatch):
    project.write_text("materiality_threshold_usd: 0")
    monkeypatch.setenv("CLOSEGATE_POLICY_PATH", "custom.yaml")
    with pytest.raises(ValueError, match="custom.yaml"):
        _confirm(settings)
    Path("custom.yaml").write_text("materiality_threshold_usd: 15000")
    assert isinstance(_confirm(settings), Allow)


def test_decision_audit_uses_loaded_bytes(seeded_db, project):
    project.write_text("materiality_threshold_usd: 1000000\n")
    digest = hashlib.sha256(project.read_bytes()).hexdigest()
    service = ReconciliationService(seeded_db, load_matching_spec(seeded_db.matching_spec_path))
    project.write_text("materiality_threshold_usd: 0\n")
    result = service.run_recon_pass(ENGINE)
    assert result.auto_confirmed
    event = service.get_audit_trail(event_type="MATCH_CONFIRMED")[0]
    assert event.payload_json["policy_source"] == str(project)
    assert event.payload_json["policy_sha256"] == digest
    assert event.payload_json["materiality_threshold_usd"] == "1000000"


def test_entity_override_survives_match_reload(seeded_db, project, tmp_path):
    entries = json.loads(seeded_db.gl_entries_path.read_bytes())
    shutil.copy(seeded_db.matching_spec_path, tmp_path)
    seeded_db.seed_dir = tmp_path
    seeded_db.gl_entries_path.write_text(
        json.dumps([{"entry_id": row["entry_id"], "entity_id": "parent"} for row in entries])
    )
    project.write_text(
        "materiality_threshold_usd: 1000000\n"
        "entities: [{entity_id: parent}]\n"
        "entity_materiality_overrides: {parent: 0}\n"
    )
    service = ReconciliationService(seeded_db, load_matching_spec(seeded_db.matching_spec_path))
    result = service.run_recon_pass(ENGINE)
    match, clause = next(
        (m, c) for m, c in result.requires_approval if c.rule_source.endswith("/parent")
    )
    human = Actor(id="human:review", kind=ActorKind.HUMAN, display_name="Reviewer")
    with pytest.raises(PolicyViolation):
        service.confirm_match(match.id, human)
    service.confirm_match(match.id, human, "Verified")
    events = {e.event_type: e.payload_json for e in service.get_audit_trail(match_id=match.id)}
    assert events["APPROVAL_REQUIRED"]["rule_source"] == clause.rule_source
    assert events["POLICY_VIOLATION"]["entity_id"] == "parent"
    assert events["MATCH_CONFIRMED"]["override"] is True
    assert events["MATCH_CONFIRMED"]["materiality_threshold_usd"] == "0"


def test_validate_reports_init_policy_and_fallback(seeded_db, monkeypatch):
    runner = CliRunner()
    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    monkeypatch.setenv("CLOSEGATE_SEED_DIR", str(seeded_db.seed_dir))
    assert "matching_spec.json governs" in runner.invoke(app, ["validate"]).output
    assert runner.invoke(app, ["init", "company"]).exit_code == 0
    monkeypatch.chdir("company")
    path = Path("policy/policy.yaml")
    path.write_text(path.read_text().replace('"10000"', '"1000000"'))
    result = runner.invoke(app, ["validate"])
    assert result.exit_code == 0, result.output
    assert str(path) in result.output
    assert "materiality=$1,000,000" in result.output
