"""Periodic access reviews for agent and human identities (#80).

``resolve_actor()`` registers any ``human:``, ``llm:`` or ``engine:`` id on
first use, and the tool-call gate registers ``service:`` ids the same way.
This module adds the recurring review on top of that:

* **Inventory.** :func:`inventory` lists every registered identity with its
  status, its activity in ``audit_events`` (event count, first and last seen,
  never used), its effective permissions, and its review state.
* **Attestation.** :func:`attest` records a reviewer's ``keep`` or ``revoke``
  decision for one or more identities, in one transaction, as one
  ``ACCESS_REVIEW_ATTESTED`` audit row per identity. The reviewer must be an
  active ``human:`` actor and cannot attest its own access. ``revoke``
  suspends the identity through the kill switch (#81), with its own
  ``ACTOR_SUSPENDED`` row, so it is refused from the next write whatever the
  enforcement setting says.
* **Stale detection.** An identity is ``current`` until one review interval
  after its latest ``keep`` (or after it was registered, if it was never
  reviewed), then ``stale``. An identity whose latest decision is ``revoke``
  is ``revoked`` until someone attests ``keep``, even after it is resumed.
* **Enforcement.** ``CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT`` (see
  :class:`~closegate_engine.config.AccessReviewSettings`) is ``flag`` (default:
  report only) or ``refuse`` (fail closed: :func:`refuse_if_review_lapsed`
  refuses the write inside :func:`~closegate_engine.engine.actor_control.actor_tx`).

The audit log is the only record of reviews: the latest attestation for an
identity is read back from its ``ACCESS_REVIEW_ATTESTED`` rows, which are
append-only and hash-chained, so a review cannot be backdated by editing a
table.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from closegate_policy.clauses import ACCESS_REVIEW_LAPSED_CLAUSE
from closegate_policy.clock import gate_now_utc
from pydantic import BaseModel

from closegate_engine.config import AccessReviewSettings, load_access_review_settings
from closegate_engine.domain.errors import AccessReviewError, AccessReviewLapsed
from closegate_engine.domain.models import (
    Actor,
    ActorKind,
    ActorRecord,
    ActorStatus,
    AuditEvent,
)
from closegate_engine.engine.access_inventory import (
    ExternalIdentity,
    read_inventories,
    validate_system,
)
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo, AuditRepo

#: Audit event type for one identity's review decision.
EVENT_ATTESTED = "ACCESS_REVIEW_ATTESTED"


class Decision(str, Enum):
    KEEP = "keep"
    REVOKE = "revoke"


class ReviewState(str, Enum):
    CURRENT = "current"
    STALE = "stale"
    REVOKED = "revoked"


#: Capabilities only a ``human:`` actor has, outside the MCP write tools.
HUMAN_ONLY_PERMISSIONS: tuple[str, ...] = (
    "toolgate_approve",
    "toolgate_reject",
    "actor_suspend_resume",
    "access_review_attest",
)

#: What the gate still requires of a non-human actor on every call.
NON_HUMAN_LIMITS: tuple[str, ...] = (
    "confirm_match and reject_match need a human above materiality, on "
    "always-human accounts, and for strategies that cannot auto-confirm",
    "cannot approve or reject tool calls, suspend or resume actors, or attest access reviews",
)


class IdentityAccess(BaseModel):
    """One identity in the access-review inventory."""

    id: str
    kind: ActorKind
    status: ActorStatus
    created_at: str | None = None
    event_count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    never_used: bool = True
    effective_permissions: list[str]
    limits: list[str]
    last_review_at: str | None = None
    last_reviewed_by: str | None = None
    last_decision: Decision | None = None
    review_due_at: str | None = None
    review_state: ReviewState

    @property
    def needs_review(self) -> bool:
        return self.review_state != ReviewState.CURRENT


def _write_tools() -> list[str]:
    from closegate_engine.mcp_server.catalog import TOOLS

    return [name for name, spec in TOOLS.items() if not spec.read_only]


def effective_permissions(record: ActorRecord) -> tuple[list[str], list[str]]:
    """What ``record`` can do today, and the limits the gate still applies.

    closegate has no per-identity grants yet (#55): every active identity can
    call every MCP write tool, and the gate and the workflow state machines
    decide each call by actor kind. A suspended identity has read access only.
    """
    if record.is_suspended:
        return [], ["suspended: reads only until a different human resumes it"]
    if record.kind == ActorKind.SERVICE:
        # A service: identity's only surface is asking the tool-call gate
        # about its own actions; resolve_actor() refuses it the MCP tools.
        return ["toolgate_decide"], [
            "cannot call MCP tools, approve or reject tool calls, suspend or "
            "resume actors, or attest access reviews"
        ]
    perms = _write_tools()
    if record.kind == ActorKind.HUMAN:
        return perms + list(HUMAN_ONLY_PERMISSIONS), []
    return perms, list(NON_HUMAN_LIMITS)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _latest_reviews(
    cx: sqlite3.Connection, actor_id: str | None = None, *, system: str = "closegate"
) -> dict[str, dict]:
    """The latest ``ACCESS_REVIEW_ATTESTED`` payload per target identity."""
    sql = "SELECT payload_json FROM audit_events WHERE event_type=?"
    # Historical rows predate external inventories and belong to closegate.
    sql += " AND COALESCE(json_extract(payload_json, '$.system'), 'closegate')=?"
    params: tuple = (EVENT_ATTESTED, system)
    if actor_id is not None:
        sql += " AND json_extract(payload_json, '$.target_actor')=?"
        params += (actor_id,)
    latest: dict[str, dict] = {}
    for row in cx.execute(sql + " ORDER BY id", params).fetchall():
        payload = json.loads(row[0]) if row[0] else {}
        target = payload.get("target_actor")
        if target:
            latest[target] = payload
    return latest


def _review_state(
    created_at: str | None, review: dict | None, *, now: datetime, interval: timedelta
) -> tuple[ReviewState, datetime | None]:
    if review is not None and review.get("decision") == Decision.REVOKE.value:
        return ReviewState.REVOKED, None
    baseline = _parse_ts(review.get("reviewed_at")) if review else _parse_ts(created_at)
    if baseline is None:
        return ReviewState.STALE, None  # no usable date: fail towards review
    due = baseline + interval
    return (ReviewState.STALE if now >= due else ReviewState.CURRENT), due


def _identity(
    record: ActorRecord,
    review: dict | None,
    activity: tuple[int, str | None, str | None],
    *,
    now: datetime,
    interval: timedelta,
) -> IdentityAccess:
    state, due = _review_state(record.created_at, review, now=now, interval=interval)
    perms, limits = effective_permissions(record)
    count, first, last = activity
    return IdentityAccess(
        id=record.id,
        kind=record.kind,
        status=record.status,
        created_at=record.created_at,
        event_count=count,
        first_seen=first,
        last_seen=last,
        never_used=count == 0,
        effective_permissions=perms,
        limits=limits,
        last_review_at=review.get("reviewed_at") if review else None,
        last_reviewed_by=review.get("reviewer") if review else None,
        last_decision=Decision(review["decision"]) if review else None,
        review_due_at=due.isoformat() if due else None,
        review_state=state,
    )


def inventory(
    cx: sqlite3.Connection, *, settings: AccessReviewSettings | None = None
) -> list[IdentityAccess]:
    """Every registered identity with its activity, permissions and review state."""
    settings = settings or load_access_review_settings()
    interval = timedelta(days=settings.access_review_interval_days)
    now = gate_now_utc()
    dbmod.migrate_actor_status(cx)
    activity = {
        r[0]: (r[1], r[2], r[3])
        for r in cx.execute(
            "SELECT actor_id, COUNT(*), MIN(ts), MAX(ts) FROM audit_events GROUP BY actor_id"
        ).fetchall()
    }
    reviews = _latest_reviews(cx)
    return [
        _identity(
            rec,
            reviews.get(rec.id),
            activity.get(rec.id, (0, None, None)),
            now=now,
            interval=interval,
        )
        for rec in ActorRepo.list_records(cx)
    ]


def review_state_of(
    cx: sqlite3.Connection, actor_id: str, *, settings: AccessReviewSettings
) -> ReviewState | None:
    """The review state of one identity, or ``None`` if it is not registered."""
    record = ActorRepo.get_record(cx, actor_id)
    if record is None:
        return None
    review = _latest_reviews(cx, actor_id).get(actor_id)
    state, _ = _review_state(
        record.created_at,
        review,
        now=gate_now_utc(),
        interval=timedelta(days=settings.access_review_interval_days),
    )
    return state


class ExternalAccess(ExternalIdentity):
    system: str
    review_state: ReviewState
    review_due_at: str | None
    last_review_at: str | None
    last_reviewed_by: str | None
    last_decision: Decision | None

    @property
    def needs_review(self) -> bool:
        return self.review_state != ReviewState.CURRENT


def external_inventory(cx: sqlite3.Connection, includes: list[str]) -> list[ExternalAccess]:
    """Apply the local review interval independently to each source."""
    interval = timedelta(days=load_access_review_settings().access_review_interval_days)
    now = gate_now_utc()
    rows = []
    for system, entries in read_inventories(includes).items():
        reviews = _latest_reviews(cx, system=system)
        for entry in entries:
            review = reviews.get(entry.id)
            state, due = _review_state(
                entry.created_at.isoformat(), review, now=now, interval=interval
            )
            if entry.revoked_at is not None:
                state, due = ReviewState.REVOKED, None
            rows.append(
                ExternalAccess(
                    **entry.model_dump(),
                    system=system,
                    review_state=state,
                    review_due_at=due.isoformat() if due else None,
                    last_review_at=review["reviewed_at"] if review else None,
                    last_reviewed_by=review["reviewer"] if review else None,
                    last_decision=Decision(review["decision"]) if review else None,
                )
            )
    return rows


def _kind_for(actor_id: str) -> ActorKind:
    from closegate_engine.mcp_server.auth import derive_actor_kind

    try:
        return derive_actor_kind(actor_id)
    except ValueError as exc:
        raise AccessReviewError(str(exc)) from exc


def attest(
    cx: sqlite3.Connection,
    decisions: dict[str, Decision | str],
    *,
    reviewer: str,
    note: str,
    system: str = "closegate",
    settings: AccessReviewSettings | None = None,
) -> list[int]:
    """Record ``reviewer``'s decision for each identity in ``decisions``.

    All decisions are written in one transaction, sharing one ``review_id``:
    either every row commits or none does. Each identity gets an
    ``ACCESS_REVIEW_ATTESTED`` row (``actor_id`` = the reviewer) whose payload
    records the reviewer, the time, the decision, the note, the effective
    permissions attested and the previous review. A ``revoke`` of an active
    local identity also suspends it and writes an ``ACTOR_SUSPENDED`` row.

    Refused with :class:`AccessReviewError` when the reviewer is not a
    ``human:`` actor, is suspended, appears among the identities reviewed
    (no self-review), when a local identity is not registered, or when ``note`` is
    empty. Returns the ids of the ``ACCESS_REVIEW_ATTESTED`` rows.
    """
    from closegate_engine.engine.actor_control import EVENT_SUSPENDED

    settings = settings or load_access_review_settings()
    validate_system(system)
    if not note.strip():
        raise AccessReviewError("An access review needs a note (what was checked, ticket id).")
    if not decisions:
        raise AccessReviewError("Name at least one identity to keep or revoke.")
    if not reviewer.startswith("human:"):
        raise AccessReviewError(f"Only a human: actor can attest access (got {reviewer!r}).")
    parsed: dict[str, Decision] = {}
    for actor_id, decision in decisions.items():
        if not actor_id.strip() or actor_id != actor_id.strip():
            raise AccessReviewError("Invalid identity id.")
        try:
            parsed[actor_id] = Decision(decision)
        except ValueError as exc:
            raise AccessReviewError(
                f"Decision for {actor_id} must be keep or revoke (got {decision!r})."
            ) from exc
    if reviewer in parsed:
        raise AccessReviewError(
            f"{reviewer} cannot attest its own access; a different human must review it."
        )

    interval = timedelta(days=settings.access_review_interval_days)
    review_id = str(uuid.uuid4())
    dbmod.migrate_actor_status(cx)
    with dbmod.tx(cx):
        reviewer_record = ActorRepo.get_record(cx, reviewer)
        if reviewer_record is not None and reviewer_record.is_suspended:
            raise AccessReviewError(f"{reviewer} is suspended and cannot attest access.")
        records: dict[str, ActorRecord] = {}
        if system == "closegate":
            for actor_id in parsed:
                record = ActorRepo.get_record(cx, actor_id)
                if record is None:
                    raise AccessReviewError(f"{actor_id} is not a registered identity.")
                records[actor_id] = record
        ActorRepo.upsert(cx, Actor(id=reviewer, kind=_kind_for(reviewer), display_name=reviewer))
        now = gate_now_utc()
        at = now.isoformat()
        audit_ids: list[int] = []
        for actor_id, decision in parsed.items():
            record = records.get(actor_id)
            previous = _latest_reviews(cx, actor_id, system=system).get(actor_id)
            prev_state = None
            if record is not None:
                prev_state, _ = _review_state(
                    record.created_at, previous, now=now, interval=interval
                )
            payload: dict[str, Any] = {
                "review_id": review_id,
                "target_actor": actor_id,
                "system": system,
                "reviewer": reviewer,
                "reviewed_at": at,
                "decision": decision.value,
                "interval_days": settings.access_review_interval_days,
                "next_review_due": (now + interval).isoformat()
                if decision == Decision.KEEP
                else None,
                "previous_review_at": previous.get("reviewed_at") if previous else None,
                "previous_decision": previous.get("decision") if previous else None,
            }
            if record is not None:
                perms, limits = effective_permissions(record)
                payload.update(
                    target_kind=record.kind.value,
                    effective_permissions=perms,
                    limits=limits,
                    status_at_review=record.status.value,
                )
            audit_ids.append(
                AuditRepo.write(
                    cx,
                    AuditEvent(
                        actor_id=reviewer,
                        event_type=EVENT_ATTESTED,
                        before_state=prev_state.value if prev_state else None,
                        after_state=(
                            ReviewState.CURRENT.value
                            if decision == Decision.KEEP
                            else ReviewState.REVOKED.value
                        ),
                        rationale=note,
                        payload_json=payload,
                    ),
                )
            )
            if record is not None and decision == Decision.REVOKE and not record.is_suspended:
                reason = f"Access revoked in review {review_id}: {note}"
                ActorRepo.suspend(cx, actor_id, by=reviewer, at=at, reason=reason)
                AuditRepo.write(
                    cx,
                    AuditEvent(
                        actor_id=reviewer,
                        event_type=EVENT_SUSPENDED,
                        before_state=ActorStatus.ACTIVE.value,
                        after_state=ActorStatus.SUSPENDED.value,
                        rationale=reason,
                        payload_json={
                            "target_actor": actor_id,
                            "suspended_by": reviewer,
                            "suspended_at": at,
                            "newly_registered": False,
                            "access_review_id": review_id,
                        },
                    ),
                )
        return audit_ids


def refuse_if_review_lapsed(
    cx: sqlite3.Connection,
    actor_id: str,
    *,
    action: str,
    session_id: str | None = None,
    settings: AccessReviewSettings | None = None,
) -> AccessReviewLapsed | None:
    """In ``refuse`` mode, refuse a stale or revoked ``actor_id``.

    Call inside an open write transaction, after the suspension check. Writes a
    ``POLICY_VIOLATION`` row with reason ``ACCESS_REVIEW_LAPSED`` and returns
    the error; the caller commits and raises it. Returns ``None`` in ``flag``
    mode, for an unregistered actor, or when the review is current.
    """
    settings = settings or load_access_review_settings()
    if settings.access_review_enforcement != "refuse":
        return None
    state = review_state_of(cx, actor_id, settings=settings)
    if state is None or state == ReviewState.CURRENT:
        return None
    review = _latest_reviews(cx, actor_id).get(actor_id)
    audit_id = AuditRepo.write(
        cx,
        AuditEvent(
            actor_id=actor_id,
            session_id=session_id,
            event_type="POLICY_VIOLATION",
            rationale=f"{action} refused: access review for {actor_id} is {state.value}",
            payload_json={
                **ACCESS_REVIEW_LAPSED_CLAUSE.to_payload(),
                "action": action,
                "role": "actor",
                "review_state": state.value,
                "interval_days": settings.access_review_interval_days,
                "last_review_at": review.get("reviewed_at") if review else None,
                "last_decision": review.get("decision") if review else None,
            },
        ),
    )
    return AccessReviewLapsed(
        ACCESS_REVIEW_LAPSED_CLAUSE.reason.value,
        rule_text=ACCESS_REVIEW_LAPSED_CLAUSE.rule_text,
        rule_source=ACCESS_REVIEW_LAPSED_CLAUSE.rule_source,
        actor_id=actor_id,
        action=action,
        audit_id=audit_id,
        review_state=state.value,
    )


__all__ = [
    "EVENT_ATTESTED",
    "Decision",
    "ExternalAccess",
    "external_inventory",
    "IdentityAccess",
    "ReviewState",
    "attest",
    "effective_permissions",
    "inventory",
    "refuse_if_review_lapsed",
    "review_state_of",
]
