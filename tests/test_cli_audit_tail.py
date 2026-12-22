"""CLI tests for the audit tail time-window filters."""

from __future__ import annotations

import pytest
from closegate_engine.cli import app
from closegate_engine.store import db as dbmod
from typer.testing import CliRunner

runner = CliRunner()

EVENTS = [
    ("2025-03-31 23:59:59", "before-range"),
    ("2025-04-01 00:00:00", "range-start"),
    ("2025-04-15 12:00:00", "range-mid"),
    ("2025-04-30 23:59:59", "range-end"),
    ("2025-05-01 00:00:00", "at-until"),
    ("2025-05-02 00:00:00", "after-range"),
]


@pytest.fixture
def audit_db(seeded_db, monkeypatch):
    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    cx = dbmod.connect(seeded_db.db_path)
    for ts, label in EVENTS:
        cx.execute(
            "INSERT INTO audit_events(actor_id, event_type, ts, rationale) VALUES (?, ?, ?, ?)",
            ("engine:v1", "WINDOW_TEST", ts, label),
        )
    cx.close()
    return seeded_db


def _output_events(output: str) -> list[str]:
    return [label for _, label in EVENTS if label in output]


def test_date_window_is_inclusive_start_and_exclusive_end(audit_db):
    result = runner.invoke(
        app,
        ["audit", "tail", "--since", "2025-04-01", "--until", "2025-05-01"],
    )

    assert result.exit_code == 0, result.output
    assert _output_events(result.output) == ["range-start", "range-mid", "range-end"]


def test_timestamp_window_with_timezone_converts_to_utc(audit_db):
    result = runner.invoke(
        app,
        [
            "audit",
            "tail",
            "--since",
            "2025-04-01T02:00:00+02:00",
            "--until",
            "2025-04-01T00:00:01Z",
        ],
    )

    assert result.exit_code == 0, result.output
    assert _output_events(result.output) == ["range-start"]


def test_empty_window_prints_no_events(audit_db):
    result = runner.invoke(
        app,
        ["audit", "tail", "--since", "2000-01-01", "--until", "2000-01-02"],
    )

    assert result.exit_code == 0, result.output
    assert _output_events(result.output) == []


def test_since_only_uses_ascending_order_and_limit(audit_db):
    result = runner.invoke(app, ["audit", "tail", "--since", "2025-04-01", "-n", "2"])

    assert result.exit_code == 0, result.output
    assert _output_events(result.output) == ["range-start", "range-mid"]


def test_default_tail_still_prints_last_n_events_oldest_first(audit_db, seeded_db):
    cx = dbmod.connect(seeded_db.db_path)
    for index in range(1, 8):
        cx.execute(
            "INSERT INTO audit_events(actor_id, event_type, ts, rationale) VALUES (?, ?, ?, ?)",
            ("engine:v1", "LEGACY_TEST", f"2024-01-0{index} 00:00:00", f"legacy-{index}"),
        )
    cx.close()

    result = runner.invoke(app, ["audit", "tail", "-n", "5"])

    assert result.exit_code == 0, result.output
    assert "legacy-1" not in result.output
    assert "legacy-2" not in result.output
    positions = [result.output.index(f"legacy-{index}") for index in range(3, 8)]
    assert positions == sorted(positions)


@pytest.mark.parametrize("option", ["--since", "--until"])
def test_bad_date_exits_2_without_traceback(audit_db, option):
    result = runner.invoke(app, ["audit", "tail", option, "not-a-date"])

    assert result.exit_code == 2
    assert "ISO 8601 date or timestamp" in result.output
    assert "Traceback" not in result.output
