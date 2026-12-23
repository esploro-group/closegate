"""Hash chain over ``audit_events`` (#111).

Every row written through :meth:`closegate_engine.store.repos.AuditRepo.write`
carries two extra columns:

- ``prev_hash``: the ``row_hash`` of the previous chained row, or
  :data:`GENESIS_HASH` for the first chained row in the table.
- ``row_hash``: lowercase hex SHA-256 of :func:`canonical_bytes` for the row.

The canonical form is a JSON object, serialized as described in
``documentation/concepts/audit-trail.md`` ("Canonical form"). It is pinned by
``tests/fixtures/audit_chain_v1.json``: change either and the fixture test
fails, because a second implementation of the verifier depends on these exact
bytes. A future format must get a new ``format`` value, not a silent change.

The chain detects a row edited in place, a row removed from the middle, and
rows reordered. It does not detect rows removed from the end: the shorter
chain is still valid. Catching that needs the head hash recorded outside the
database, which ``closegate-engine audit verify`` prints for that purpose.

The row's ``id`` is not hashed: position is covered by ``prev_hash``. Signing
is not done here; ``row_hash`` is the value a later signature column would
sign.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: Value of ``prev_hash`` on the first chained row.
GENESIS_HASH = "0" * 64

#: Written into every canonical object so a later format can be told apart.
CHAIN_FORMAT = "closegate.audit_events.v1"

#: ``audit_events`` columns covered by ``row_hash``, besides ``prev_hash``.
CONTENT_FIELDS: tuple[str, ...] = (
    "ts",
    "actor_id",
    "session_id",
    "event_type",
    "match_id",
    "entry_id",
    "before_state",
    "after_state",
    "rationale",
    "payload_json",
)

#: Columns added for the chain. ``CREATE TABLE IF NOT EXISTS`` leaves an
#: existing table alone, so :func:`migrate_audit_chain` adds them to databases
#: created before #111. Keep in step with schema.sql.
CHAIN_COLUMNS: tuple[str, ...] = ("prev_hash", "row_hash")


def canonical_bytes(row: Mapping[str, Any], prev_hash: str) -> bytes:
    """Return the exact bytes ``row_hash`` is computed over.

    ``row`` maps every name in :data:`CONTENT_FIELDS` to the value stored in
    the column: a ``str`` or ``None``. Every key is always present; SQL NULL
    becomes JSON ``null``, never an absent key. Values are hashed as stored
    (``payload_json`` is the stored JSON text, not re-parsed), so there are no
    numbers in the object and no number format to agree on.

    Serialization: keys sorted by code point, no whitespace (``,`` and ``:``
    separators), strings escaped as RFC 8785 does (only ``"``, ``\\`` and
    U+0000 to U+001F are escaped; everything else is literal), encoded UTF-8.
    """
    obj: dict[str, str | None] = {"format": CHAIN_FORMAT, "prev_hash": prev_hash}
    for name in CONTENT_FIELDS:
        value = row[name]
        if value is not None and not isinstance(value, str):
            raise TypeError(f"audit_events.{name} must be TEXT or NULL, got {type(value).__name__}")
        obj[name] = value
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def compute_row_hash(row: Mapping[str, Any], prev_hash: str) -> str:
    """Lowercase hex SHA-256 of :func:`canonical_bytes`."""
    return hashlib.sha256(canonical_bytes(row, prev_hash)).hexdigest()


def has_chain_columns(cx: sqlite3.Connection) -> bool:
    have = {row[1] for row in cx.execute("PRAGMA table_info(audit_events)").fetchall()}
    return all(name in have for name in CHAIN_COLUMNS)


def migrate_audit_chain(cx: sqlite3.Connection) -> None:
    """Add ``prev_hash`` and ``row_hash`` to an ``audit_events`` that predates #111.

    Idempotent and cheap (one ``PRAGMA table_info``). Rows already in the
    table keep NULL hashes: the table is append-only, so they cannot be
    back-filled, and ``audit verify`` reports them as written before the chain
    started. Does nothing when the table does not exist yet.
    """
    have = {row[1] for row in cx.execute("PRAGMA table_info(audit_events)").fetchall()}
    if not have:
        return
    for name in CHAIN_COLUMNS:
        if name not in have:
            try:
                cx.execute(f"ALTER TABLE audit_events ADD COLUMN {name} TEXT")
            except sqlite3.OperationalError as exc:
                # Another connection added it between our PRAGMA and ALTER.
                if "duplicate column" not in str(exc):
                    raise


def head_hash(cx: sqlite3.Connection) -> str:
    """``row_hash`` of the last chained row, or :data:`GENESIS_HASH` if none.

    Call it inside the write transaction (``BEGIN IMMEDIATE``) so no other
    writer can append between this read and the insert.
    """
    row = cx.execute(
        "SELECT row_hash FROM audit_events WHERE row_hash IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else GENESIS_HASH


# --- verification -----------------------------------------------------------

#: The append-only triggers as SQLite stores them in ``sqlite_master`` (it
#: drops ``IF NOT EXISTS`` and the final ``;``). Compared with whitespace
#: collapsed, so ``audit verify`` can check them without writing anything.
EXPECTED_TRIGGERS: dict[str, tuple[str, str]] = {
    "audit_no_update": (
        "UPDATE",
        "CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END",
    ),
    "audit_no_delete": (
        "DELETE",
        "CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END",
    ),
}


def _squash(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip().rstrip(";").strip()


def check_triggers(cx: sqlite3.Connection) -> dict[str, str]:
    """Return ``{trigger_name: "ok" | "missing" | "altered"}`` without writing."""
    found = {
        name: sql
        for name, sql in cx.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'"
        ).fetchall()
    }
    out: dict[str, str] = {}
    for name, (_op, expected) in EXPECTED_TRIGGERS.items():
        if name not in found:
            out[name] = "missing"
        elif _squash(found[name] or "") != _squash(expected):
            out[name] = "altered"
        else:
            out[name] = "ok"
    return out


@dataclass
class ChainReport:
    """Result of :func:`verify_chain`."""

    total_rows: int = 0
    #: Rows with no hashes before the first chained row (written before #111).
    unchained_prefix: int = 0
    chained_rows: int = 0
    #: ``row_hash`` of the last row checked, or GENESIS_HASH if none.
    head_hash: str = GENESIS_HASH
    head_id: int | None = None
    #: First failure, if any: (row id, reason).
    broken_id: int | None = None
    broken_reason: str | None = None
    columns_missing: bool = False

    @property
    def ok(self) -> bool:
        return self.broken_id is None


def verify_chain(cx: sqlite3.Connection) -> ChainReport:
    """Walk ``audit_events`` in ``id`` order and check every link. Read-only.

    Stops at the first broken row. A row with no hashes is accepted only
    before the first chained row; after it, a missing hash is a break (a row
    inserted around ``AuditRepo.write`` or a hash stripped off).
    """
    report = ChainReport()
    if not has_chain_columns(cx):
        report.columns_missing = True
        report.total_rows = cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        report.unchained_prefix = report.total_rows
        return report

    cols = ", ".join(("id", *CONTENT_FIELDS, *CHAIN_COLUMNS))
    expected_prev = GENESIS_HASH
    chain_started = False
    cur = cx.execute(f"SELECT {cols} FROM audit_events ORDER BY id")
    for raw in cur:
        row = dict(zip(("id", *CONTENT_FIELDS, *CHAIN_COLUMNS), raw, strict=True))
        report.total_rows += 1
        rid = row["id"]
        if row["row_hash"] is None and row["prev_hash"] is None and not chain_started:
            report.unchained_prefix += 1
            continue
        chain_started = True
        if row["row_hash"] is None or row["prev_hash"] is None:
            report.broken_id, report.broken_reason = rid, "hash columns are empty"
            break
        if row["prev_hash"] != expected_prev:
            report.broken_id, report.broken_reason = (
                rid,
                "prev_hash does not match the previous row "
                "(a row was removed, inserted or moved before this one)",
            )
            break
        try:
            actual = compute_row_hash(row, row["prev_hash"])
        except TypeError as exc:
            report.broken_id, report.broken_reason = rid, str(exc)
            break
        if actual != row["row_hash"]:
            report.broken_id, report.broken_reason = (
                rid,
                "row_hash does not match the row's content (the row was edited)",
            )
            break
        report.chained_rows += 1
        expected_prev = row["row_hash"]
        report.head_hash = row["row_hash"]
        report.head_id = rid
    return report
