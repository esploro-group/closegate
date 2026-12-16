"""Operator commands should handle an unseeded database cleanly."""

from pathlib import Path

import pytest
from closegate_engine.cli import app
from typer.testing import CliRunner

runner = CliRunner()


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "recon.db"
    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(path))
    return path


@pytest.mark.parametrize("args", [["recon"], ["state"], ["audit", "tail"]])
@pytest.mark.parametrize("existing", [False, True], ids=["missing", "empty"])
def test_unseeded_database(db_path: Path, args: list[str], existing: bool) -> None:
    if existing:
        db_path.touch()
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "closegate-engine seed" in result.output
    assert "Traceback" not in result.output
    assert db_path.exists() == existing
    if existing:
        assert "missing tables" in result.output


def test_validate_empty_database(db_path: Path) -> None:
    db_path.touch()
    result = runner.invoke(app, ["validate"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "missing tables" in result.output
    assert "Traceback" not in result.output
