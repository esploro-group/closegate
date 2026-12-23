"""Tamper-evidence: the audit_events triggers reject UPDATE and DELETE."""

from __future__ import annotations

import sqlite3

import pytest
from closegate_engine.store import db as dbmod


def test_audit_events_blocks_update(seeded_db):
    cx = dbmod.connect(seeded_db.db_path)
    cx.execute(
        "INSERT INTO audit_events(actor_id, event_type) VALUES (?, ?)", ("engine:v1", "TEST")
    )
    audit_id = cx.execute("SELECT last_insert_rowid()").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        cx.execute("UPDATE audit_events SET rationale='hacked' WHERE id=?", (audit_id,))
    cx.close()


def test_audit_events_blocks_delete(seeded_db):
    cx = dbmod.connect(seeded_db.db_path)
    cx.execute(
        "INSERT INTO audit_events(actor_id, event_type) VALUES (?, ?)", ("engine:v1", "TEST")
    )
    audit_id = cx.execute("SELECT last_insert_rowid()").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        cx.execute("DELETE FROM audit_events WHERE id=?", (audit_id,))
    cx.close()


def test_audit_events_accepts_insert(seeded_db):
    cx = dbmod.connect(seeded_db.db_path)
    before = cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    cx.execute(
        "INSERT INTO audit_events(actor_id, event_type) VALUES (?, ?)", ("engine:v1", "TEST")
    )
    after = cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    assert after == before + 1
    cx.close()


def _audit_verify(seeded_db, monkeypatch):
    from closegate_engine.cli import app
    from typer.testing import CliRunner

    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(seeded_db.db_path))
    return CliRunner().invoke(app, ["audit", "verify"])


def _audit_counts(db_path):
    cx = dbmod.connect(db_path)
    try:
        total = cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        probes = cx.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='AUDIT_VERIFY_PROBE'"
        ).fetchone()[0]
        return total, probes
    finally:
        cx.close()


def test_audit_verify_leaves_no_probe_rows(seeded_db, monkeypatch):
    before, _ = _audit_counts(seeded_db.db_path)

    for _ in range(2):
        result = _audit_verify(seeded_db, monkeypatch)
        assert result.exit_code == 0, result.output
        assert "UPDATE blocked" in result.output
        assert "DELETE blocked" in result.output

    assert _audit_counts(seeded_db.db_path) == (before, 0)


@pytest.mark.parametrize(
    ("trigger", "operation"),
    [("audit_no_update", "UPDATE"), ("audit_no_delete", "DELETE")],
)
def test_audit_verify_fails_when_trigger_missing(seeded_db, monkeypatch, trigger, operation):
    cx = dbmod.connect(seeded_db.db_path)
    before = cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    cx.execute(f"DROP TRIGGER {trigger}")
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code != 0
    assert f"{trigger} trigger missing: {operation} on audit_events is not blocked" in result.output
    assert _audit_counts(seeded_db.db_path) == (before, 0)
