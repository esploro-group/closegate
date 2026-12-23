"""SQLite repositories. Thin DAOs returning domain models.

All write methods take a connection so the caller can wrap them in a
transaction with `db.tx(cx)`.

Monetary fields are stored as TEXT (Decimal canonical string) — never REAL.
On read, every monetary column is reconstructed via Decimal(...).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Any

from closegate_engine.domain.models import (
    Actor,
    ActorKind,
    ActorRecord,
    ActorStatus,
    AuditEvent,
    Entry,
    EntrySide,
    EntryState,
    Match,
    MatchSource,
    MatchState,
    MatchType,
)
from closegate_engine.store.audit_chain import (
    CONTENT_FIELDS,
    compute_row_hash,
    migrate_audit_chain,
)
from closegate_engine.store.audit_chain import head_hash as audit_head_hash


def _to_decimal(v: Any) -> Decimal:
    """Coerce a SQLite value (TEXT canonical Decimal, or legacy REAL) to Decimal.

    During the M0 transition both schemas coexist briefly: TEXT amounts are
    parsed directly; REAL amounts go through str() to avoid float bleed.
    """
    if v is None:
        # Caller should guard; reaching here would lose schema-NOT-NULL semantics.
        raise ValueError("Cannot coerce None to Decimal")
    if isinstance(v, Decimal):
        return v
    if isinstance(v, str):
        return Decimal(v)
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        # Legacy REAL row from a pre-migration DB. str(float) is safe for the
        # 2dp values our seed contains.
        return Decimal(str(v))
    raise TypeError(f"Cannot coerce {type(v).__name__} to Decimal")


def _to_decimal_or_none(v: Any) -> Decimal | None:
    return None if v is None else _to_decimal(v)


def _json_default(obj: Any) -> Any:
    """JSON encoder default that round-trips Decimal as string.

    Used for audit-event payload_json so monetary values in payloads survive
    persistence without a float intermediate.
    """
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _payload_to_str(payload: dict | None) -> str | None:
    return None if payload is None else json.dumps(payload, default=_json_default)


def _row_to_entry(row: sqlite3.Row) -> Entry:
    return Entry(
        entry_id=row["entry_id"],
        side=EntrySide(row["side"]),
        account_code=row["account_code"],
        account_name=row["account_name"],
        amount=_to_decimal(row["amount"]),
        currency=row["currency"],
        counterparty=row["counterparty"],
        reference=row["reference"],
        ts=datetime.fromisoformat(row["ts"].replace("Z", "+00:00")),
        state=EntryState(row["state"]),
    )


def _row_to_match(row: sqlite3.Row) -> Match:
    return Match(
        id=row["id"],
        gl_entry_id=row["gl_entry_id"],
        sl_entry_ids=json.loads(row["sl_entry_ids"]),
        match_type=MatchType(row["match_type"]),
        source=MatchSource(row["source"]),
        proposed_by=row["proposed_by"],
        state=MatchState(row["state"]),
        amount_usd=_to_decimal(row["amount_usd"]),
        amount_diff=_to_decimal(row["amount_diff"]),
        confidence=_to_decimal_or_none(row["confidence"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        resolved_at=(datetime.fromisoformat(row["resolved_at"]) if row["resolved_at"] else None),
        resolved_by=row["resolved_by"],
    )


class EntryRepo:
    @staticmethod
    def list_all(cx: sqlite3.Connection) -> list[Entry]:
        rows = cx.execute("SELECT * FROM entries").fetchall()
        return [_row_to_entry(r) for r in rows]

    @staticmethod
    def list_by_side(cx: sqlite3.Connection, side: EntrySide) -> list[Entry]:
        rows = cx.execute("SELECT * FROM entries WHERE side=?", (side.value,)).fetchall()
        return [_row_to_entry(r) for r in rows]

    @staticmethod
    def list_by_state(cx: sqlite3.Connection, state: EntryState) -> list[Entry]:
        rows = cx.execute("SELECT * FROM entries WHERE state=?", (state.value,)).fetchall()
        return [_row_to_entry(r) for r in rows]

    @staticmethod
    def get(cx: sqlite3.Connection, entry_id: str) -> Entry | None:
        row = cx.execute("SELECT * FROM entries WHERE entry_id=?", (entry_id,)).fetchone()
        return _row_to_entry(row) if row else None

    @staticmethod
    def set_state(cx: sqlite3.Connection, entry_ids: Iterable[str], state: EntryState) -> None:
        ids = list(entry_ids)
        if not ids:
            return
        placeholders = ",".join("?" * len(ids))
        cx.execute(
            f"UPDATE entries SET state=? WHERE entry_id IN ({placeholders})",
            (state.value, *ids),
        )

    @staticmethod
    def state_counts(cx: sqlite3.Connection) -> dict[str, int]:
        rows = cx.execute("SELECT state, COUNT(*) c FROM entries GROUP BY state").fetchall()
        return {r["state"]: r["c"] for r in rows}


class MatchRepo:
    @staticmethod
    def insert(cx: sqlite3.Connection, m: Match) -> None:
        # Decimals stored as canonical TEXT — never as REAL. SQLite will coerce
        # on the legacy schema (REAL columns) by parsing the string; the M0.4
        # schema migration switches the column type to TEXT explicitly.
        cx.execute(
            """
            INSERT INTO matches(id, gl_entry_id, sl_entry_ids, match_type, source,
                                proposed_by, state, amount_usd, amount_diff, confidence)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                m.id,
                m.gl_entry_id,
                json.dumps(m.sl_entry_ids),
                m.match_type.value,
                m.source.value,
                m.proposed_by,
                m.state.value,
                str(m.amount_usd),
                str(m.amount_diff),
                str(m.confidence) if m.confidence is not None else None,
            ),
        )

    @staticmethod
    def get(cx: sqlite3.Connection, match_id: str) -> Match | None:
        row = cx.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
        return _row_to_match(row) if row else None

    @staticmethod
    def list_by_state(cx: sqlite3.Connection, state: MatchState) -> list[Match]:
        rows = cx.execute("SELECT * FROM matches WHERE state=?", (state.value,)).fetchall()
        return [_row_to_match(r) for r in rows]

    @staticmethod
    def list_all(cx: sqlite3.Connection) -> list[Match]:
        rows = cx.execute("SELECT * FROM matches").fetchall()
        return [_row_to_match(r) for r in rows]

    @staticmethod
    def transition(
        cx: sqlite3.Connection,
        match_id: str,
        new_state: MatchState,
        resolved_by: str | None,
    ) -> None:
        cx.execute(
            """
            UPDATE matches SET state=?, resolved_at=datetime('now'), resolved_by=?
            WHERE id=?
            """,
            (new_state.value, resolved_by, match_id),
        )

    @staticmethod
    def state_counts(cx: sqlite3.Connection) -> dict[str, int]:
        rows = cx.execute("SELECT state, COUNT(*) c FROM matches GROUP BY state").fetchall()
        return {r["state"]: r["c"] for r in rows}

    @staticmethod
    def aggregate_by_period(
        cx: sqlite3.Connection,
        *,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Group matches by ``YYYY-MM`` of their linked GL entry's ts.

        Powers KPI sparklines (M2 polish). Returns the most-recent
        ``limit`` periods in ascending order (oldest first, so a
        left-to-right sparkline reads chronologically).

        Each row: ``{period, confirmed, proposed, exposure_usd}``.
        ``exposure_usd`` is the sum of ``matches.amount_usd`` (already
        USD-normalized at write time) as a Decimal-canonical string.
        """
        # Sub-select: per-period stats. Newest periods first.
        rows = cx.execute(
            """
            SELECT
              substr(e.ts, 1, 7) AS period,
              SUM(CASE WHEN m.state = 'CONFIRMED' THEN 1 ELSE 0 END)        AS confirmed,
              SUM(CASE WHEN m.state = 'PROPOSED_MATCH' THEN 1 ELSE 0 END)   AS proposed,
              SUM(CAST(m.amount_usd AS REAL))                                AS exposure_real
            FROM matches m
            JOIN entries e ON e.entry_id = m.gl_entry_id
            GROUP BY period
            ORDER BY period DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        # Reverse to ascending (sparkline reads left-to-right chronologically).
        out: list[dict[str, Any]] = []
        for r in reversed(rows):
            out.append(
                {
                    "period": r["period"],
                    "confirmed": int(r["confirmed"] or 0),
                    "proposed": int(r["proposed"] or 0),
                    # Cast back to Decimal-canonical string. SQLite's SUM over a
                    # TEXT column requires CAST AS REAL — we accept the tiny float
                    # round-trip here because sparklines display, not transact.
                    "exposure_usd": str(r["exposure_real"] or 0),
                }
            )
        return out


def _row_to_actor_record(row: sqlite3.Row) -> ActorRecord:
    return ActorRecord(
        id=row["id"],
        kind=ActorKind(row["kind"]),
        display_name=row["display_name"],
        created_at=row["created_at"],
        status=ActorStatus(row["status"]),
        suspended_by=row["suspended_by"],
        suspended_at=row["suspended_at"],
        suspension_reason=row["suspension_reason"],
    )


class ActorRepo:
    @staticmethod
    def upsert(cx: sqlite3.Connection, actor: Actor) -> None:
        """Register ``actor`` if it is new. Never touches an existing row.

        ``INSERT OR IGNORE`` on purpose: the service methods and the MCP auth
        layer call this on every request, so it must not reset ``status`` or
        any other column of a known actor. A suspended actor stays suspended
        (#81); only :meth:`suspend` and :meth:`resume` change the status.
        """
        cx.execute(
            "INSERT OR IGNORE INTO actors(id, kind, display_name) VALUES (?, ?, ?)",
            (actor.id, actor.kind.value, actor.display_name),
        )

    @staticmethod
    def get(cx: sqlite3.Connection, actor_id: str) -> Actor | None:
        row = cx.execute("SELECT * FROM actors WHERE id=?", (actor_id,)).fetchone()
        if not row:
            return None
        return Actor(id=row["id"], kind=ActorKind(row["kind"]), display_name=row["display_name"])

    @staticmethod
    def get_record(cx: sqlite3.Connection, actor_id: str) -> ActorRecord | None:
        """The stored row for ``actor_id``, with its kill-switch status."""
        row = cx.execute("SELECT * FROM actors WHERE id=?", (actor_id,)).fetchone()
        return _row_to_actor_record(row) if row else None

    @staticmethod
    def list_records(
        cx: sqlite3.Connection, *, status: ActorStatus | None = None
    ) -> list[ActorRecord]:
        sql = "SELECT * FROM actors"
        params: tuple = ()
        if status is not None:
            sql += " WHERE status=?"
            params = (status.value,)
        rows = cx.execute(sql + " ORDER BY id", params).fetchall()
        return [_row_to_actor_record(r) for r in rows]

    @staticmethod
    def suspend(cx: sqlite3.Connection, actor_id: str, *, by: str, at: str, reason: str) -> None:
        cx.execute(
            "UPDATE actors SET status='suspended', suspended_by=?, suspended_at=?, "
            "suspension_reason=? WHERE id=?",
            (by, at, reason, actor_id),
        )

    @staticmethod
    def resume(cx: sqlite3.Connection, actor_id: str) -> None:
        """Clear the suspension. Its history stays in ``audit_events``."""
        cx.execute(
            "UPDATE actors SET status='active', suspended_by=NULL, suspended_at=NULL, "
            "suspension_reason=NULL WHERE id=?",
            (actor_id,),
        )


class AuditRepo:
    @staticmethod
    def write(cx: sqlite3.Connection, event: AuditEvent) -> int:
        """Append one hash-chained row (#111) and return its id.

        The previous row's hash is read and the new row inserted in one
        ``BEGIN IMMEDIATE`` transaction: the caller's, or one opened here when
        the connection is in autocommit mode, so two writers cannot both chain
        onto the same row. ``ts`` is taken from SQLite's ``datetime('now')``
        (the column default) before hashing, because the hash covers it.
        """
        own_tx = not cx.in_transaction
        if own_tx:
            migrate_audit_chain(cx)
            cx.execute("BEGIN IMMEDIATE")
        try:
            if not own_tx:
                migrate_audit_chain(cx)
            ts = cx.execute("SELECT datetime('now')").fetchone()[0]
            row = {
                "ts": ts,
                "actor_id": event.actor_id,
                "session_id": event.session_id,
                "event_type": event.event_type,
                "match_id": event.match_id,
                "entry_id": event.entry_id,
                "before_state": event.before_state,
                "after_state": event.after_state,
                "rationale": event.rationale,
                "payload_json": _payload_to_str(event.payload_json),
            }
            prev_hash = audit_head_hash(cx)
            row_hash = compute_row_hash(row, prev_hash)
            cur = cx.execute(
                """
                INSERT INTO audit_events(ts, actor_id, session_id, event_type, match_id,
                                         entry_id, before_state, after_state, rationale,
                                         payload_json, prev_hash, row_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*(row[name] for name in CONTENT_FIELDS), prev_hash, row_hash),
            )
            if own_tx:
                cx.execute("COMMIT")
        except BaseException:
            if own_tx:
                cx.execute("ROLLBACK")
            raise
        return cur.lastrowid

    @staticmethod
    def tail(cx: sqlite3.Connection, n: int = 50) -> list[AuditEvent]:
        rows = cx.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        out: list[AuditEvent] = []
        for r in reversed(rows):
            out.append(
                AuditEvent(
                    id=r["id"],
                    ts=datetime.fromisoformat(r["ts"]),
                    actor_id=r["actor_id"],
                    session_id=r["session_id"],
                    event_type=r["event_type"],
                    match_id=r["match_id"],
                    entry_id=r["entry_id"],
                    before_state=r["before_state"],
                    after_state=r["after_state"],
                    rationale=r["rationale"],
                    payload_json=json.loads(r["payload_json"]) if r["payload_json"] else None,
                )
            )
        return out

    @staticmethod
    def filter(
        cx: sqlite3.Connection,
        match_id: str | None = None,
        actor_id: str | None = None,
        event_type: str | None = None,
        since: str | None = None,  # ISO-8601, inclusive lower bound on ts
        until: str | None = None,  # ISO-8601, exclusive upper bound on ts
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditEvent]:
        where: list[str] = []
        params: list = []
        if match_id:
            where.append("match_id=?")
            params.append(match_id)
        if actor_id:
            where.append("actor_id=?")
            params.append(actor_id)
        if event_type:
            where.append("event_type=?")
            params.append(event_type)
        if since:
            where.append("ts >= ?")
            params.append(since)
        if until:
            where.append("ts < ?")
            params.append(until)
        sql = "SELECT * FROM audit_events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        rows = cx.execute(sql, params).fetchall()
        out: list[AuditEvent] = []
        for r in rows:
            out.append(
                AuditEvent(
                    id=r["id"],
                    ts=datetime.fromisoformat(r["ts"]),
                    actor_id=r["actor_id"],
                    session_id=r["session_id"],
                    event_type=r["event_type"],
                    match_id=r["match_id"],
                    entry_id=r["entry_id"],
                    before_state=r["before_state"],
                    after_state=r["after_state"],
                    rationale=r["rationale"],
                    payload_json=json.loads(r["payload_json"]) if r["payload_json"] else None,
                )
            )
        return out


# ---------------------------------------------------------------------------
# M2.6 escalations
# ---------------------------------------------------------------------------


class EscalationRepo:
    """CRUD for the `escalations` table.

    The escalation is **metadata** — the actual confirm/reject decision still
    goes through the gate's normal path (the target_approver acts on the
    linked match). The row records who escalated, who they asked, why, and
    when it was resolved.
    """

    @staticmethod
    def insert(
        cx: sqlite3.Connection,
        *,
        escalation_id: str,
        match_id: str,
        escalated_by: str,
        escalated_to: str | None,
        reason: str,
    ) -> None:
        cx.execute(
            "INSERT INTO escalations(id, match_id, escalated_by, escalated_to, reason) "
            "VALUES (?, ?, ?, ?, ?)",
            (escalation_id, match_id, escalated_by, escalated_to, reason),
        )

    @staticmethod
    def list_pending(
        cx: sqlite3.Connection, *, escalated_to: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM escalations WHERE status = 'PENDING'"
        params: list[Any] = []
        if escalated_to is not None:
            sql += " AND escalated_to = ?"
            params.append(escalated_to)
        sql += " ORDER BY created_at_utc DESC LIMIT ?"
        params.append(limit)
        rows = cx.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def list_for_match(cx: sqlite3.Connection, match_id: str) -> list[dict[str, Any]]:
        rows = cx.execute(
            "SELECT * FROM escalations WHERE match_id = ? ORDER BY created_at_utc DESC",
            (match_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def resolve(
        cx: sqlite3.Connection,
        escalation_id: str,
        *,
        status: str,
        resolved_by: str,
    ) -> None:
        if status not in ("RESOLVED_CONFIRM", "RESOLVED_REJECT", "WITHDRAWN"):
            raise ValueError(f"invalid escalation resolution status: {status!r}")
        cx.execute(
            "UPDATE escalations "
            "SET status = ?, resolved_at_utc = datetime('now'), resolved_by = ? "
            "WHERE id = ? AND status = 'PENDING'",
            (status, resolved_by, escalation_id),
        )
