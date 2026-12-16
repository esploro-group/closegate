"""API key checks in closegate-agent doctor."""

from pathlib import Path

import httpx
import pytest
from closegate_agent.cli import app
from typer.testing import CliRunner

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolate_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLOSEGATE_AGENT_DB_PATH", str(tmp_path / "agent.db"))
    monkeypatch.setattr(httpx.Client, "get", lambda self, url: httpx.Response(200))


@pytest.mark.parametrize("key", ["sk-ant-...", "prefix...suffix"])
def test_placeholder_key(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    result = runner.invoke(app, ["doctor"])
    output = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "ANTHROPIC_API_KEY is still the placeholder from .env.example" in output
    assert "set a real key in .env" in output
    assert "ANTHROPIC_API_KEY set" not in output
    assert "DOCTOR: OK" not in output
    assert key not in output


def test_empty_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    result = runner.invoke(app, ["doctor"])
    assert "ANTHROPIC_API_KEY missing — set in .env" in result.output
    assert "ANTHROPIC_API_KEY set" not in result.output


@pytest.mark.parametrize("key", ["sk-ant-example-secret", "tinykey"])
def test_non_placeholder_key(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    result = runner.invoke(app, ["doctor"])
    assert "ANTHROPIC_API_KEY set (" in result.output
    assert key not in result.output
