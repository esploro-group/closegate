"""Tests for `closegate-engine init` — the adopter project bootstrap.

Covers: directory creation, placeholder substitution, --force overwrite,
data/ scaffolding, and refusal to overwrite without --force.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml
from closegate_engine.cli import app
from typer.testing import CliRunner

runner = CliRunner()


def _invoke_init(tmp_path: Path, *args: str) -> tuple[int, Path]:
    """Run `init` from inside tmp_path so the project lands there."""
    target = tmp_path / "myproject"
    result = runner.invoke(
        app,
        ["init", str(target), *args],
    )
    return result.exit_code, target


def test_init_creates_project_with_default_options(tmp_path: Path) -> None:
    exit_code, target = _invoke_init(tmp_path)
    assert exit_code == 0
    assert target.is_dir()
    assert (target / "policy" / "policy.yaml").is_file()
    assert (target / "README.md").is_file()
    assert (target / ".env.example").is_file()
    assert (target / ".gitignore").is_file()
    assert (target / "data").is_dir()
    assert (target / "data" / ".gitkeep").is_file()


def test_init_substitutes_placeholders_in_policy(tmp_path: Path) -> None:
    _, target = _invoke_init(
        tmp_path,
        "--company",
        "Acme Corp",
        "--entity-id",
        "acme-us",
        "--timezone",
        "America/Chicago",
    )
    policy = (target / "policy" / "policy.yaml").read_text()

    assert "Acme Corp" in policy
    assert "acme-us" in policy
    assert "America/Chicago" in policy
    assert date.today().isoformat() in policy

    assert "${COMPANY_NAME}" not in policy
    assert "${ENTITY_ID}" not in policy
    assert "${TIMEZONE}" not in policy
    assert "${INIT_DATE}" not in policy


def test_init_substitutes_placeholders_in_readme(tmp_path: Path) -> None:
    _, target = _invoke_init(tmp_path, "--company", "Acme Corp")
    readme = (target / "README.md").read_text()

    assert "Acme Corp" in readme
    assert "myproject" in readme
    assert date.today().isoformat() in readme

    assert "${COMPANY_NAME}" not in readme
    assert "${PROJECT_NAME}" not in readme
    assert "${INIT_DATE}" not in readme


@pytest.mark.parametrize("company", ["Acme Corp", "Café 東京"])
def test_init_templates_are_utf8_with_a_non_utf8_locale(tmp_path: Path, monkeypatch, company):
    """The generated policy must be loadable even when text I/O defaults to CP1252."""
    original_open = Path.open

    def locale_open(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if "b" not in mode and encoding in (None, "locale"):
            encoding = "cp1252"
        return original_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", locale_open)
    target = tmp_path / "myproject"
    result = runner.invoke(app, ["init", str(target), "--company", company])
    assert result.exit_code == 0, result.exception

    policy_text = (target / "policy" / "policy.yaml").read_text(encoding="utf-8")
    readme = (target / "README.md").read_text(encoding="utf-8")
    assert company in yaml.safe_load(policy_text)["description"]
    assert company in readme
    assert policy_text.startswith(f"# policy.yaml — {company}")
    assert "${" not in policy_text


def test_init_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "myproject"
    target.mkdir()
    (target / "important.txt").write_text("preserve me")

    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code != 0
    assert (target / "important.txt").is_file(), "must not delete user data"


def test_init_overwrites_with_force(tmp_path: Path) -> None:
    target = tmp_path / "myproject"
    target.mkdir()
    (target / "old.txt").write_text("from previous init")

    result = runner.invoke(app, ["init", str(target), "--force"])
    assert result.exit_code == 0
    assert not (target / "old.txt").exists()
    assert (target / "policy" / "policy.yaml").is_file()


def test_init_template_dir_ships_with_package() -> None:
    """Regression: `init_template/` must be inside the installed package.

    If hatch ever drops the `artifacts` directive, this test catches it
    before the wheel ships broken.
    """
    import closegate_engine

    template_dir = Path(closegate_engine.__file__).parent / "init_template"
    assert template_dir.is_dir()
    assert (template_dir / "policy" / "policy.yaml").is_file()
    assert (template_dir / "README.md").is_file()
    assert (template_dir / ".env.example").is_file()


@pytest.mark.parametrize(
    "placeholder",
    [
        "${PROJECT_NAME}",
        "${COMPANY_NAME}",
        "${ENTITY_ID}",
        "${TIMEZONE}",
        "${INIT_DATE}",
        "${WORKFLOW_BLOCK}",
    ],
)
def test_no_placeholders_leak_into_output(tmp_path: Path, placeholder: str) -> None:
    _, target = _invoke_init(tmp_path)
    for path in (target / "policy" / "policy.yaml", target / "README.md"):
        assert placeholder not in path.read_text(), f"{placeholder} not substituted in {path.name}"


# ---------------------------------------------------------------------------
# M4.4 — workflow flag
# ---------------------------------------------------------------------------


def test_init_default_workflow_is_both(tmp_path: Path) -> None:
    _, target = _invoke_init(tmp_path)
    policy = (target / "policy" / "policy.yaml").read_text()
    assert "reconciliation:" in policy
    assert "ap_three_way:" in policy


def test_init_reconciliation_only_omits_ap_block(tmp_path: Path) -> None:
    _, target = _invoke_init(tmp_path, "--workflow", "reconciliation")
    policy = (target / "policy" / "policy.yaml").read_text()
    assert "reconciliation:" in policy
    assert "ap_three_way:" not in policy


def test_init_ap_only_omits_reconciliation_block(tmp_path: Path) -> None:
    _, target = _invoke_init(tmp_path, "--workflow", "ap-three-way")
    policy = (target / "policy" / "policy.yaml").read_text()
    assert "ap_three_way:" in policy
    assert "reconciliation:" not in policy


def test_init_unknown_workflow_rejected(tmp_path: Path) -> None:
    target = tmp_path / "myproject"
    result = runner.invoke(
        app,
        ["init", str(target), "--workflow", "treasury"],
    )
    assert result.exit_code != 0
    assert (
        "unknown --workflow" in result.stdout.lower() or "expected one of" in result.stdout.lower()
    )


def test_init_workflow_next_steps_reflect_selection(tmp_path: Path) -> None:
    target_recon = tmp_path / "recon-only"
    result_recon = runner.invoke(
        app,
        ["init", str(target_recon), "--workflow", "reconciliation"],
    )
    assert "closegate-engine recon" in result_recon.stdout
    assert "ap seed" not in result_recon.stdout

    target_ap = tmp_path / "ap-only"
    result_ap = runner.invoke(
        app,
        ["init", str(target_ap), "--workflow", "ap-three-way"],
    )
    assert "ap seed" in result_ap.stdout
    assert "closegate-engine recon" not in result_ap.stdout
