"""Domain models. Pure pydantic, no DB coupling.

All monetary fields are `decimal.Decimal` — never float. JSON serialization
defaults to string for Decimals (Pydantic 2 default), preserving precision
on the wire. See packages/closegate_policy/src/closegate_policy/money.py for
the typed Money wrapper used at integration boundaries.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum

from closegate_policy.clock import gate_now_utc
from pydantic import BaseModel, Field, field_validator


def _utcnow() -> datetime:
    """Single source of UTC time. Uses closegate_policy.clock.gate_now_utc()
    so tests can override via fake_now() and production uses one snapshot."""
    return gate_now_utc()


class EntrySide(str, Enum):
    GL = "GL"
    SL = "SL"


class EntryState(str, Enum):
    UNMATCHED = "UNMATCHED"
    PROPOSED_MATCH = "PROPOSED_MATCH"
    CONFIRMED = "CONFIRMED"
    EXCEPTION = "EXCEPTION"


class MatchState(str, Enum):
    PROPOSED_MATCH = "PROPOSED_MATCH"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    EXCEPTION = "EXCEPTION"


class MatchType(str, Enum):
    EXACT = "exact_match"
    FUZZY = "fuzzy_match"
    MULTI_TO_ONE = "multi_to_one"
    # M7 D — intercompany pairs across entities (e.g. JP-parent 1500 ↔
    # IN-sub 2500). Discovered by an IntercompanyMatcher in the recon
    # pipeline's first pass; tier-routed at T2 by default since IC is
    # SOX-significant.
    INTERCOMPANY = "intercompany"


class MatchSource(str, Enum):
    ENGINE = "engine"
    LLM = "llm"
    HUMAN = "human"


class ActorKind(str, Enum):
    HUMAN = "human"
    ENGINE = "engine"
    LLM = "llm"


class Entry(BaseModel):
    entry_id: str
    side: EntrySide
    account_code: str
    account_name: str
    amount: Decimal
    # Currency is any code registered in closegate_policy.currencies (ISO 4217 +
    # crypto + user-registered). Validation defers to that registry — keeps the
    # domain model from re-encoding the currency table.
    currency: str
    counterparty: str | None = None
    reference: str | None = None
    ts: datetime
    state: EntryState = EntryState.UNMATCHED

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, v: str) -> str:
        from closegate_policy.currencies import lookup

        lookup(v)  # raises KeyError if unknown
        return v.upper()


class Actor(BaseModel):
    id: str
    kind: ActorKind
    display_name: str

    @property
    def is_human(self) -> bool:
        return self.kind == ActorKind.HUMAN


class ActorStatus(str, Enum):
    """Operator kill-switch state of an actor (#81)."""

    ACTIVE = "active"
    SUSPENDED = "suspended"


class ActorRecord(BaseModel):
    """An ``actors`` row as stored, including its kill-switch status.

    Read from the database only. Callers never pass one in: the engine reads
    the status inside the write transaction, so a caller cannot claim to be
    active.
    """

    id: str
    kind: ActorKind
    display_name: str
    created_at: str | None = None
    status: ActorStatus = ActorStatus.ACTIVE
    suspended_by: str | None = None
    suspended_at: str | None = None
    suspension_reason: str | None = None

    @property
    def is_suspended(self) -> bool:
        return self.status == ActorStatus.SUSPENDED


class Match(BaseModel):
    id: str
    entity_id: str | None = None
    gl_entry_id: str
    sl_entry_ids: list[str]
    match_type: MatchType
    source: MatchSource
    proposed_by: str
    state: MatchState
    amount_usd: Decimal
    amount_diff: Decimal = Decimal(0)
    confidence: Decimal | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    resolved_at: datetime | None = None
    resolved_by: str | None = None


class AuditEvent(BaseModel):
    id: int | None = None
    ts: datetime = Field(default_factory=_utcnow)
    actor_id: str
    session_id: str | None = None
    event_type: str
    match_id: str | None = None
    entry_id: str | None = None
    before_state: str | None = None
    after_state: str | None = None
    rationale: str | None = None
    payload_json: dict | None = None


class MatchProposal(BaseModel):
    """Pre-persistence candidate emitted by a matcher."""

    gl_entry_id: str
    sl_entry_ids: list[str]
    match_type: MatchType
    amount_usd: Decimal
    amount_diff: Decimal = Decimal(0)
    confidence: Decimal | None = None
