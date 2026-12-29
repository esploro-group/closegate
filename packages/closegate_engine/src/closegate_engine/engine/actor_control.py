"""Operator kill switch: suspend and resume actors, and refuse their writes (#81).

An operator suspends an actor (typically an ``llm:`` agent) with
``closegate-engine actor suspend``. From the moment that transaction commits,
the engine refuses every state change the actor attempts, whichever transport
it arrives on (MCP stdio, MCP HTTP, the tool-call gate, the Python API). Only a
different, active ``human:`` actor can resume it.

How the check holds:

* **Same transaction as the write.** :func:`actor_tx` opens the
  ``BEGIN IMMEDIATE`` transaction, reads the actor's status inside it, and only
  then runs the caller's body (the gate and the state change). SQLite allows one
  writer at a time, and suspend/resume are writes too, so a request either
  committed before the suspension or sees it. Nothing is half-applied.
* **Refusals are audited.** A refused call writes a ``POLICY_VIOLATION`` row
  with reason ``ACTOR_SUSPENDED``, commits it, then raises
  :class:`~closegate_engine.domain.errors.ActorSuspended`, the same order the
  gate's own denials use.
* **The database is the only source.** The status is read from ``actors``;
  nothing the caller passes in can claim it is active. ``ActorRepo.upsert()``
  and auto-provisioning in ``resolve_actor()`` are ``INSERT OR IGNORE`` and
  cannot reset it.
* **Work already proposed.** A match proposed by an actor that is now suspended
  stays ``PROPOSED_MATCH``. Nobody can confirm it until the proposer is resumed
  (refused with role ``proposer``); a human can still reject it, which returns
  its entries to ``UNMATCHED``. The same holds for an AP payment run requested by
  a suspended actor: it cannot be approved or submitted.
* **Restarts.** The status is a column, so it survives restarts and applies to
  every process that opens the database.

Reads (resources, ``query_audit``, ``investigate_exception``) stay available so
an operator and the agent's user can see what happened.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from closegate_policy.clauses import ACTOR_SUSPENDED_CLAUSE
from closegate_policy.clock import gate_now_utc

from closegate_engine.domain.errors import ActorControlError, ActorSuspended
from closegate_engine.domain.models import Actor, ActorRecord, ActorStatus, AuditEvent
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo, AuditRepo

#: Audit event types written by suspend and resume. A refusal is a
#: ``POLICY_VIOLATION`` row whose payload ``reason`` is ``ACTOR_SUSPENDED``.
EVENT_SUSPENDED = "ACTOR_SUSPENDED"
EVENT_RESUMED = "ACTOR_RESUMED"
EVENT_REFUSED = "POLICY_VIOLATION"


def _exists(cx: sqlite3.Connection, table: str, column: str, value: str | None) -> bool:
    if value is None:
        return False
    return cx.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (value,)).fetchone() is not None


def refuse_if_suspended(
    cx: sqlite3.Connection,
    subject_id: str,
    *,
    acting_actor_id: str,
    action: str,
    role: str = "actor",
    match_id: str | None = None,
    entry_id: str | None = None,
    session_id: str | None = None,
) -> ActorSuspended | None:
    """If ``subject_id`` is suspended, write the refusal row and return the error.

    Call inside an open write transaction. The caller must let that
    transaction commit (so the audit row persists) and then raise the returned
    error, without making any other change. Returns ``None`` when the subject is
    active or unknown (an unknown actor has never been suspended).

    ``acting_actor_id`` owns the audit row and must exist in ``actors``.
    ``match_id`` and ``entry_id`` are recorded in their columns only when they
    exist, so a refusal for a bad id cannot fail on a foreign key.
    """
    record = ActorRepo.get_record(cx, subject_id)
    if record is None or not record.is_suspended:
        return None
    payload = {
        **ACTOR_SUSPENDED_CLAUSE.to_payload(),
        "action": action,
        "role": role,
        "suspended_actor": record.id,
        "suspended_by": record.suspended_by,
        "suspended_at": record.suspended_at,
        "suspension_reason": record.suspension_reason,
    }
    if match_id is not None:
        payload["match_id"] = match_id
    if entry_id is not None:
        payload["entry_id"] = entry_id
    audit_id = AuditRepo.write(
        cx,
        AuditEvent(
            actor_id=acting_actor_id,
            session_id=session_id,
            event_type=EVENT_REFUSED,
            match_id=match_id if _exists(cx, "matches", "id", match_id) else None,
            entry_id=entry_id if _exists(cx, "entries", "entry_id", entry_id) else None,
            rationale=f"{action} refused: {record.id} is suspended",
            payload_json=payload,
        ),
    )
    return ActorSuspended(
        ACTOR_SUSPENDED_CLAUSE.reason.value,
        rule_text=ACTOR_SUSPENDED_CLAUSE.rule_text,
        rule_source=ACTOR_SUSPENDED_CLAUSE.rule_source,
        actor_id=record.id,
        action=action,
        role=role,
        audit_id=audit_id,
    )


@contextmanager
def actor_tx(
    cx: sqlite3.Connection,
    actor_id: str,
    *,
    action: str,
    match_id: str | None = None,
    entry_id: str | None = None,
    session_id: str | None = None,
) -> Iterator[sqlite3.Connection]:
    """``dbmod.tx()`` that first refuses a suspended ``actor_id``.

    Opens ``BEGIN IMMEDIATE``, checks the actor's status inside that
    transaction, and only then runs the body, so the check and the write are
    atomic with respect to a concurrent suspend. If the actor is suspended, the
    refusal row is committed and :class:`ActorSuspended` is raised before the
    body runs.

    With ``CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT=refuse`` an actor whose access
    review is stale or revoked is refused the same way, with
    :class:`~closegate_engine.domain.errors.AccessReviewLapsed` (#80).
    """
    dbmod.migrate_actor_status(cx)
    cx.execute("BEGIN IMMEDIATE")
    try:
        refusal = refuse_if_suspended(
            cx,
            actor_id,
            acting_actor_id=actor_id,
            action=action,
            match_id=match_id,
            entry_id=entry_id,
            session_id=session_id,
        )
        if refusal is None:
            from closegate_engine.engine.access_review import refuse_if_review_lapsed

            refusal = refuse_if_review_lapsed(cx, actor_id, action=action, session_id=session_id)
    except Exception:
        cx.execute("ROLLBACK")
        raise
    if refusal is not None:
        cx.execute("COMMIT")
        raise refusal
    try:
        yield cx
        cx.execute("COMMIT")
    except Exception:
        cx.execute("ROLLBACK")
        raise


def _review_lapsed(cx: sqlite3.Connection, actor_id: str) -> bool:
    """True when access reviews are enforced and ``actor_id``'s review lapsed (#80)."""
    from closegate_engine.config import load_access_review_settings
    from closegate_engine.engine.access_review import ReviewState, review_state_of

    settings = load_access_review_settings()
    if settings.access_review_enforcement != "refuse":
        return False
    state = review_state_of(cx, actor_id, settings=settings)
    return state is not None and state != ReviewState.CURRENT


def refuse_suspended_caller(
    db_path: Path, actor_id: str | None, *, action: str
) -> ActorSuspended | None:
    """Refuse a suspended caller before a write tool looks at its arguments (#83).

    Write tools check ids, enums and payloads before they open their
    :func:`actor_tx`. Without this check a suspended agent probing with bad
    arguments would get a not-found or invalid-argument answer, with no audit
    row, instead of the refusal. The MCP catalog runs this first for every write
    tool (:func:`closegate_engine.mcp_server.catalog.catalog_tool`).

    It does not replace the check inside the write transaction: an actor
    suspended after this returns ``None`` is still refused there. Returns the
    error (its refusal row already committed) or ``None`` when ``actor_id`` is
    missing, unknown or active. With access reviews enforced (#80), an actor
    whose review lapsed is refused here too.
    """
    if not actor_id:
        return None
    cx = dbmod.connect(db_path)
    try:
        dbmod.migrate_actor_status(cx)
        record = ActorRepo.get_record(cx, actor_id)
        if record is None:
            return None
        if not record.is_suspended and not _review_lapsed(cx, actor_id):
            return None
        try:
            with actor_tx(cx, actor_id, action=action):
                pass  # resumed in between: nothing to refuse
        except ActorSuspended as exc:
            return exc
        return None
    finally:
        cx.close()


# ---------------------------------------------------------------------------
# Operator control
# ---------------------------------------------------------------------------


def _check_operator(cx: sqlite3.Connection, by: str, action: str) -> None:
    if not by.startswith("human:"):
        raise ActorControlError(f"Only a human: actor can {action} an actor (got {by!r}).")
    record = ActorRepo.get_record(cx, by)
    if record is not None and record.is_suspended:
        raise ActorControlError(f"{by} is suspended and cannot {action} actors.")


def _kind_for(actor_id: str):
    from closegate_engine.mcp_server.auth import derive_actor_kind

    try:
        return derive_actor_kind(actor_id)
    except ValueError as exc:
        raise ActorControlError(str(exc)) from exc


def suspend_actor(cx: sqlite3.Connection, actor_id: str, *, by: str, reason: str) -> int:
    """Suspend ``actor_id`` and write an ``ACTOR_SUSPENDED`` audit row.

    ``by`` must be an active ``human:`` actor and ``reason`` must not be empty.
    An id the engine has not seen yet is registered as suspended, so an agent
    can be blocked before its first call. Returns the audit row id.
    """
    if not reason.strip():
        raise ActorControlError("A suspension needs a reason.")
    kind = _kind_for(actor_id)
    dbmod.migrate_actor_status(cx)
    with dbmod.tx(cx):
        _check_operator(cx, by, "suspend")
        record = ActorRepo.get_record(cx, actor_id)
        if record is not None and record.is_suspended:
            raise ActorControlError(
                f"{actor_id} is already suspended (by {record.suspended_by} at "
                f"{record.suspended_at})."
            )
        ActorRepo.upsert(cx, Actor(id=by, kind=_kind_for(by), display_name=by))
        ActorRepo.upsert(cx, Actor(id=actor_id, kind=kind, display_name=actor_id))
        at = gate_now_utc().isoformat()
        ActorRepo.suspend(cx, actor_id, by=by, at=at, reason=reason)
        return AuditRepo.write(
            cx,
            AuditEvent(
                actor_id=by,
                event_type=EVENT_SUSPENDED,
                before_state=ActorStatus.ACTIVE.value,
                after_state=ActorStatus.SUSPENDED.value,
                rationale=reason,
                payload_json={
                    "target_actor": actor_id,
                    "suspended_by": by,
                    "suspended_at": at,
                    "newly_registered": record is None,
                },
            ),
        )


def resume_actor(cx: sqlite3.Connection, actor_id: str, *, by: str, reason: str) -> int:
    """Resume a suspended actor and write an ``ACTOR_RESUMED`` audit row.

    ``by`` must be an active ``human:`` actor other than ``actor_id`` itself,
    and ``reason`` must not be empty. Returns the audit row id.
    """
    if not reason.strip():
        raise ActorControlError("Resuming an actor needs a reason.")
    if by == actor_id:
        raise ActorControlError(f"{by} cannot resume itself; another human must.")
    dbmod.migrate_actor_status(cx)
    with dbmod.tx(cx):
        _check_operator(cx, by, "resume")
        record = ActorRepo.get_record(cx, actor_id)
        if record is None or not record.is_suspended:
            raise ActorControlError(f"{actor_id} is not suspended.")
        ActorRepo.upsert(cx, Actor(id=by, kind=_kind_for(by), display_name=by))
        ActorRepo.resume(cx, actor_id)
        return AuditRepo.write(
            cx,
            AuditEvent(
                actor_id=by,
                event_type=EVENT_RESUMED,
                before_state=ActorStatus.SUSPENDED.value,
                after_state=ActorStatus.ACTIVE.value,
                rationale=reason,
                payload_json={
                    "target_actor": actor_id,
                    "resumed_by": by,
                    "resumed_at": gate_now_utc().isoformat(),
                    "suspended_by": record.suspended_by,
                    "suspended_at": record.suspended_at,
                    "suspension_reason": record.suspension_reason,
                },
            ),
        )


def get_actor_record(cx: sqlite3.Connection, actor_id: str) -> ActorRecord | None:
    dbmod.migrate_actor_status(cx)
    return ActorRepo.get_record(cx, actor_id)


def list_actor_records(
    cx: sqlite3.Connection, *, status: ActorStatus | None = None
) -> list[ActorRecord]:
    dbmod.migrate_actor_status(cx)
    return ActorRepo.list_records(cx, status=status)


__all__ = [
    "EVENT_REFUSED",
    "EVENT_RESUMED",
    "EVENT_SUSPENDED",
    "actor_tx",
    "get_actor_record",
    "list_actor_records",
    "refuse_if_suspended",
    "refuse_suspended_caller",
    "resume_actor",
    "suspend_actor",
]
