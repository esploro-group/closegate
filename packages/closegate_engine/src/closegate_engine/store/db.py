"""SQLite connection factory + schema bootstrap."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from closegate_engine.store.audit_chain import migrate_audit_chain

SCHEMA_FILE = Path(__file__).parent / "schema.sql"


def connect(db_path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open a connection with sane defaults. Creates parent dir if needed."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(
        db_path,
        detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
        isolation_level=None,  # we manage transactions explicitly
        check_same_thread=check_same_thread,
    )
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA foreign_keys=ON;")
    cx.execute("PRAGMA journal_mode=WAL;")
    cx.execute("PRAGMA synchronous=NORMAL;")
    return cx


def apply_schema(cx: sqlite3.Connection) -> None:
    """Apply schema.sql idempotently, then upgrade tables created by older releases."""
    cx.executescript(SCHEMA_FILE.read_text())
    migrate_actor_status(cx)
    migrate_audit_chain(cx)


#: Columns added to ``actors`` for the operator kill switch (#81). ``CREATE TABLE
#: IF NOT EXISTS`` leaves an existing table alone, so a database created before
#: #81 gets them from :func:`migrate_actor_status`. Keep in step with schema.sql.
_ACTOR_STATUS_COLUMNS: tuple[tuple[str, str], ...] = (
    (
        "status",
        "TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended'))",
    ),
    ("suspended_by", "TEXT"),
    ("suspended_at", "TEXT"),
    ("suspension_reason", "TEXT"),
)


def migrate_actor_status(cx: sqlite3.Connection) -> None:
    """Add the #81 status columns to an ``actors`` table that predates them.

    Idempotent and cheap (one ``PRAGMA table_info``), so the write path calls
    it too: a server started on an old database without ``apply_schema`` still
    gets the columns before its first gated write. Existing actors become
    ``active``. Does nothing when the table does not exist yet.
    """
    have = {row[1] for row in cx.execute("PRAGMA table_info(actors)").fetchall()}
    if not have:
        return
    for name, decl in _ACTOR_STATUS_COLUMNS:
        if name not in have:
            try:
                cx.execute(f"ALTER TABLE actors ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as exc:
                # Another connection added it between our PRAGMA and ALTER.
                if "duplicate column" not in str(exc):
                    raise


@contextmanager
def tx(cx: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Transactional scope using BEGIN IMMEDIATE for write coordination.

    SoD enforcement, audit writes, and state transitions all go through this so
    that a crash mid-operation leaves the DB consistent.
    """
    cx.execute("BEGIN IMMEDIATE")
    try:
        yield cx
        cx.execute("COMMIT")
    except Exception:
        cx.execute("ROLLBACK")
        raise
