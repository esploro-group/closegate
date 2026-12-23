"""Hash chain over audit_events (#111): canonical form, write path, verify."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path

import pytest
from closegate_engine.domain.models import AuditEvent
from closegate_engine.store import audit_chain
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import AuditRepo

FIXTURE = Path(__file__).parent / "fixtures" / "audit_chain_v1.json"
CHAIN_FIELDS = ", ".join(("id", *audit_chain.CONTENT_FIELDS, "prev_hash", "row_hash"))


# --- canonical form ---------------------------------------------------------


def test_canonical_form_matches_pinned_fixture():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert data["format"] == audit_chain.CHAIN_FORMAT
    assert data["genesis_hash"] == audit_chain.GENESIS_HASH == "0" * 64
    prev = audit_chain.GENESIS_HASH
    for case in data["cases"]:
        assert case["prev_hash"] == prev
        expected = bytes.fromhex(case["canonical_hex"])
        assert expected == case["canonical_utf8"].encode("utf-8")
        assert audit_chain.canonical_bytes(case["row"], prev) == expected
        assert hashlib.sha256(expected).hexdigest() == case["row_hash"]
        assert audit_chain.compute_row_hash(case["row"], prev) == case["row_hash"]
        prev = case["row_hash"]


def test_canonical_form_rules_written_out():
    """The rules in the docs, checked against a hand-written string."""
    row = dict.fromkeys(audit_chain.CONTENT_FIELDS)
    row.update(
        ts="2026-01-02 03:04:05", actor_id="engine:v1", event_type="T", rationale='é"\\\n\x01'
    )
    expected = (
        '{"actor_id":"engine:v1","after_state":null,"before_state":null,"entry_id":null,'
        '"event_type":"T","format":"closegate.audit_events.v1","match_id":null,'
        '"payload_json":null,"prev_hash":"' + "0" * 64 + '",'
        '"rationale":"é\\"\\\\\\n\\u0001","session_id":null,"ts":"2026-01-02 03:04:05"}'
    ).encode()
    assert audit_chain.canonical_bytes(row, audit_chain.GENESIS_HASH) == expected


def test_canonical_form_rejects_non_text_values():
    row = dict.fromkeys(audit_chain.CONTENT_FIELDS, "x")
    row["payload_json"] = 3
    with pytest.raises(TypeError):
        audit_chain.canonical_bytes(row, audit_chain.GENESIS_HASH)


def test_canonical_form_requires_every_field():
    row = dict.fromkeys(audit_chain.CONTENT_FIELDS, "x")
    del row["session_id"]
    with pytest.raises(KeyError):
        audit_chain.canonical_bytes(row, audit_chain.GENESIS_HASH)


# --- write path -------------------------------------------------------------


def _write(cx, n=3, **kw):
    ids = []
    for i in range(n):
        ids.append(
            AuditRepo.write(
                cx,
                AuditEvent(
                    actor_id="engine:v1",
                    event_type=kw.get("event_type", "TEST"),
                    rationale=f"row {i}",
                    payload_json={"i": i, "amount": "10.00"},
                ),
            )
        )
    return ids


def _rows(cx):
    return [
        dict(zip(CHAIN_FIELDS.split(", "), r, strict=True))
        for r in cx.execute(f"SELECT {CHAIN_FIELDS} FROM audit_events ORDER BY id")
    ]


def _drop_triggers(cx):
    cx.execute("DROP TRIGGER audit_no_update")
    cx.execute("DROP TRIGGER audit_no_delete")


def _restore_triggers(cx):
    for _op, sql in audit_chain.EXPECTED_TRIGGERS.values():
        cx.execute(sql)


def test_every_new_row_is_chained(seeded_db):
    cx = dbmod.connect(seeded_db.db_path)
    try:
        _write(cx, 4)
        rows = _rows(cx)
        assert len(rows) == 4
        prev = audit_chain.GENESIS_HASH
        for row in rows:
            assert row["prev_hash"] == prev
            assert row["row_hash"] == audit_chain.compute_row_hash(row, prev)
            prev = row["row_hash"]
        report = audit_chain.verify_chain(cx)
        assert report.ok and report.chained_rows == 4 and report.head_hash == prev
    finally:
        cx.close()


def test_write_inside_caller_transaction_is_chained_and_rolls_back(seeded_db):
    cx = dbmod.connect(seeded_db.db_path)
    try:
        with dbmod.tx(cx):
            _write(cx, 2)
        with pytest.raises(RuntimeError), dbmod.tx(cx):
            _write(cx, 1)
            raise RuntimeError("abort")
        _write(cx, 1)
        assert len(_rows(cx)) == 3
        assert audit_chain.verify_chain(cx).ok
    finally:
        cx.close()


def test_concurrent_writers_keep_one_chain(seeded_db):
    errors: list[BaseException] = []

    def worker():
        cx = dbmod.connect(seeded_db.db_path, check_same_thread=False)
        cx.execute("PRAGMA busy_timeout=10000")
        try:
            _write(cx, 10)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            cx.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    cx = dbmod.connect(seeded_db.db_path)
    try:
        report = audit_chain.verify_chain(cx)
        assert report.ok and report.chained_rows == 40
    finally:
        cx.close()


# --- audit verify -----------------------------------------------------------


def _audit_verify(settings, monkeypatch):
    from closegate_engine.cli import app
    from typer.testing import CliRunner

    monkeypatch.setenv("CLOSEGATE_DB_PATH", str(settings.db_path))
    return CliRunner().invoke(app, ["audit", "verify"])


def test_verify_passes_on_honest_data_and_prints_head(seeded_db, monkeypatch):
    cx = dbmod.connect(seeded_db.db_path)
    _write(cx, 3)
    head = audit_chain.head_hash(cx)
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "hash chain intact: 3 chained row(s) of 3" in result.output
    assert head in result.output


def test_verify_fails_on_row_edited_offline(seeded_db, monkeypatch):
    cx = dbmod.connect(seeded_db.db_path)
    ids = _write(cx, 4)
    _drop_triggers(cx)
    cx.execute("UPDATE audit_events SET rationale='approved by CFO' WHERE id=?", (ids[1],))
    _restore_triggers(cx)
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code != 0
    assert f"hash chain broken at audit_events row {ids[1]}" in result.output
    assert "edited" in result.output
    # Triggers were put back, so only the chain catches it.
    assert "UPDATE blocked by audit_no_update trigger" in result.output


def test_verify_fails_on_reordered_rows(seeded_db, monkeypatch):
    cx = dbmod.connect(seeded_db.db_path)
    ids = _write(cx, 4)
    rows = {r["id"]: r for r in _rows(cx)}
    _drop_triggers(cx)
    a, b = rows[ids[1]], rows[ids[2]]
    cols = [*audit_chain.CONTENT_FIELDS, "prev_hash", "row_hash"]
    sets = ", ".join(f"{c}=?" for c in cols)
    # Swap the two rows' full contents, hashes included.
    cx.execute(f"UPDATE audit_events SET {sets} WHERE id=?", (*(b[c] for c in cols), ids[1]))
    cx.execute(f"UPDATE audit_events SET {sets} WHERE id=?", (*(a[c] for c in cols), ids[2]))
    _restore_triggers(cx)
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code != 0
    assert f"hash chain broken at audit_events row {ids[1]}" in result.output
    assert "prev_hash does not match" in result.output


def test_verify_fails_on_row_removed_from_middle(seeded_db, monkeypatch):
    cx = dbmod.connect(seeded_db.db_path)
    ids = _write(cx, 4)
    _drop_triggers(cx)
    cx.execute("DELETE FROM audit_events WHERE id=?", (ids[1],))
    _restore_triggers(cx)
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code != 0
    assert f"hash chain broken at audit_events row {ids[2]}" in result.output


def test_verify_fails_on_row_inserted_around_the_chain(seeded_db, monkeypatch):
    cx = dbmod.connect(seeded_db.db_path)
    _write(cx, 2)
    cx.execute("INSERT INTO audit_events(actor_id, event_type) VALUES ('engine:v1', 'FORGED')")
    forged = cx.execute("SELECT last_insert_rowid()").fetchone()[0]
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code != 0
    assert f"hash chain broken at audit_events row {forged}" in result.output


def test_truncated_tail_is_not_detected_by_the_chain_alone(seeded_db, monkeypatch):
    """Documented limit: cutting rows off the end leaves a valid, shorter chain.

    Only a head hash recorded elsewhere catches it, which is why verify prints it.
    """
    cx = dbmod.connect(seeded_db.db_path)
    ids = _write(cx, 4)
    head_before = audit_chain.head_hash(cx)
    _drop_triggers(cx)
    cx.execute("DELETE FROM audit_events WHERE id=?", (ids[-1],))
    _restore_triggers(cx)
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code == 0, result.output
    assert head_before not in result.output


def test_verify_writes_nothing(seeded_db, monkeypatch):
    cx = dbmod.connect(seeded_db.db_path)
    _write(cx, 2)
    cx.close()
    before = seeded_db.db_path.read_bytes()

    for _ in range(2):
        result = _audit_verify(seeded_db, monkeypatch)
        assert result.exit_code == 0, result.output

    cx = dbmod.connect(seeded_db.db_path)
    try:
        assert cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 2
    finally:
        cx.close()
    assert seeded_db.db_path.read_bytes() == before
    wal = seeded_db.db_path.with_name(seeded_db.db_path.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0


@pytest.mark.parametrize("trigger", ["audit_no_update", "audit_no_delete"])
def test_verify_fails_when_trigger_altered(seeded_db, monkeypatch, trigger):
    cx = dbmod.connect(seeded_db.db_path)
    cx.execute(f"DROP TRIGGER {trigger}")
    op = audit_chain.EXPECTED_TRIGGERS[trigger][0]
    cx.execute(
        f"CREATE TRIGGER {trigger} BEFORE {op} ON audit_events WHEN 0 "
        "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END"
    )
    cx.close()

    result = _audit_verify(seeded_db, monkeypatch)

    assert result.exit_code != 0
    assert f"{trigger} trigger altered" in result.output


# --- databases created before #111 ------------------------------------------


def _pre_111_db(path: Path) -> None:
    """An older database: today's schema.sql minus the hash columns, two legacy rows."""
    schema = dbmod.SCHEMA_FILE.read_text()
    start = schema.index("  -- Hash chain (#111)")
    end = schema.index("  row_hash      TEXT\n") + len("  row_hash      TEXT\n")
    old_schema = schema[:start].rstrip().rstrip(",") + "\n" + schema[end:]
    assert "prev_hash" not in old_schema
    cx = sqlite3.connect(path, isolation_level=None)
    cx.executescript(old_schema)
    cx.execute("INSERT INTO audit_events(actor_id, event_type) VALUES ('engine:v1', 'OLD')")
    cx.execute("INSERT INTO audit_events(actor_id, event_type) VALUES ('engine:v1', 'OLD')")
    cx.close()


def test_verify_on_pre_111_database_reports_unchained_rows(settings, monkeypatch):
    _pre_111_db(settings.db_path)

    result = _audit_verify(settings, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "no hash columns yet; 2 row(s) not chained" in result.output
    # verify is read-only: it does not migrate.
    cx = sqlite3.connect(settings.db_path)
    assert not audit_chain.has_chain_columns(cx)
    cx.close()


def test_pre_111_database_migrates_and_chains_new_rows(settings, monkeypatch):
    _pre_111_db(settings.db_path)
    cx = dbmod.connect(settings.db_path)
    try:
        dbmod.apply_schema(cx)
        dbmod.apply_schema(cx)  # idempotent
        assert audit_chain.has_chain_columns(cx)
        _write(cx, 2)
        rows = _rows(cx)
        assert [r["row_hash"] is None for r in rows] == [True, True, False, False]
        assert rows[2]["prev_hash"] == audit_chain.GENESIS_HASH
    finally:
        cx.close()

    result = _audit_verify(settings, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "2 row(s) written before the hash chain started" in result.output
    assert "hash chain intact: 2 chained row(s) of 4" in result.output


def test_write_path_migrates_without_apply_schema(settings):
    _pre_111_db(settings.db_path)
    cx = dbmod.connect(settings.db_path)
    try:
        _write(cx, 1)
        assert audit_chain.verify_chain(cx).chained_rows == 1
    finally:
        cx.close()
