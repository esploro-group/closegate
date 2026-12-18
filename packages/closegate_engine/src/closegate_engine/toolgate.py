"""The tool-call gate: closegate's policy applied to an agent harness's own tool calls.

closegate gates the tools it implements itself (reconciliation and AP). This
module is the narrow piece that lets a coding-agent harness (Claude Code, Codex)
ask the same gate about a call to a tool closegate does *not* implement, such as
an ERP server's ``post_journal``, *before* the harness runs it. The harness
side is a PreToolUse hook (``hooks/closegate_gate_hook.py`` in the plugin); it
sends the proposed call to ``POST /gate/tool-call`` on the engine's HTTP
transport, which calls :func:`decide` here.

What it does, and what it does not:

* A YAML map (``CLOSEGATE_TOOL_GATE_MAP``) names the harness tool names the
  gate knows, as ``fnmatch`` globs, each with an ``effect``: ``read`` (allow),
  ``write`` (apply the rules below) or ``deny``. A call to a tool the map does
  not name is denied: unmapped tools are blocked by default.
* For a ``write`` the gate applies the policy's own materiality threshold and
  always-human accounts, quoting the verbatim clauses from ``policy.yaml`` (or
  ``matching_spec.json``), plus an optional per-tool ``require_approval``.
  The amount is read from the tool input at the path the map gives and is
  compared in the policy's reporting currency; no FX conversion is applied.
* A call that needs a human gets a request id. A distinct ``human:`` actor
  approves it out of band (``closegate-engine toolgate approve``). The approval
  binds the exact tool name, arguments and requesting actor, is single use and
  expires after :data:`APPROVAL_TTL`; the agent then retries the identical call.
* Every decision is an ``audit_events`` row (append-only). Approval state is
  derived from those rows, so this module adds no table.

It is not the policy proxy of issue #37: nothing here forwards calls to an
upstream server, and the harness hook is a guardrail on the harness, not a
sandbox around the agent. Actor identity is whatever the caller asserts in
``X-Actor-Id`` (see #54 and #55); this endpoint only accepts ``llm:`` actors.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import yaml
from closegate_policy.clauses import ACTOR_SUSPENDED_CLAUSE, PolicyClause, PolicyReason
from closegate_policy.clock import gate_now_utc

from closegate_engine.config import EngineSettings, load_matching_spec
from closegate_engine.domain.models import Actor, AuditEvent
from closegate_engine.engine.actor_control import actor_tx
from closegate_engine.engine.policy import Policy
from closegate_engine.mcp_server.auth import derive_actor_kind
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo, AuditRepo

EVENT_ALLOWED = "TOOL_CALL_ALLOWED"
EVENT_DENIED = "TOOL_CALL_DENIED"
EVENT_APPROVAL_REQUIRED = "TOOL_CALL_APPROVAL_REQUIRED"
EVENT_APPROVED = "TOOL_CALL_APPROVED"
EVENT_TYPES = (EVENT_ALLOWED, EVENT_DENIED, EVENT_APPROVAL_REQUIRED, EVENT_APPROVED)

#: How long a human approval stays usable.
APPROVAL_TTL = timedelta(hours=24)

Effect = Literal["read", "write", "deny"]
DecisionKind = Literal["allow", "deny", "requires_human_approval"]

#: Reason codes for decisions that do not come from a policy clause.
UNMAPPED_TOOL = "UNMAPPED_TOOL"
MAP_DENIES_TOOL = "MAP_DENIES_TOOL"
MAP_REQUIRES_APPROVAL = "MAP_REQUIRES_APPROVAL"
AMOUNT_UNREADABLE = "AMOUNT_UNREADABLE"
NO_TOOL_GATE_MAP = "NO_TOOL_GATE_MAP"
ACTOR_NOT_ALLOWED = "ACTOR_NOT_ALLOWED"
APPROVED_BY_HUMAN = "APPROVED_BY_HUMAN"
READ_ONLY_TOOL = "READ_ONLY_TOOL"
WITHIN_POLICY = "WITHIN_POLICY"


class ToolGateError(ValueError):
    """The tool-gate map or a CLI request is invalid."""


# ---------------------------------------------------------------------------
# The map
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolRule:
    pattern: str
    effect: Effect
    amount: str | None = None
    accounts: tuple[str, ...] = ()
    require_approval: bool = False


@dataclass(frozen=True)
class ToolGateMap:
    path: Path
    rules: tuple[ToolRule, ...] = field(default_factory=tuple)

    def rule_for(self, tool_name: str) -> ToolRule | None:
        """First rule whose glob matches the tool name, in file order."""
        for rule in self.rules:
            if fnmatch.fnmatchcase(tool_name, rule.pattern):
                return rule
        return None

    def source(self, rule: ToolRule, key: str | None = None) -> str:
        pointer = f"{self.path}#/tools/{rule.pattern}"
        return f"{pointer}/{key}" if key else pointer


def load_map(path: Path) -> ToolGateMap:
    """Parse and validate a tool-gate map. Raises :class:`ToolGateError`."""
    try:
        raw = yaml.safe_load(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ToolGateError(f"cannot read tool-gate map {path}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("tools"), dict):
        raise ToolGateError(f"{path}: expected a mapping with a `tools:` mapping")
    rules: list[ToolRule] = []
    for pattern, spec in raw["tools"].items():
        if not isinstance(spec, dict):
            raise ToolGateError(f"{path}: tools.{pattern} must be a mapping")
        unknown = set(spec) - {"effect", "amount", "accounts", "require_approval"}
        if unknown:
            raise ToolGateError(f"{path}: tools.{pattern} has unknown keys {sorted(unknown)}")
        effect = spec.get("effect")
        if effect not in ("read", "write", "deny"):
            raise ToolGateError(f"{path}: tools.{pattern}.effect must be read, write or deny")
        accounts = spec.get("accounts") or []
        if isinstance(accounts, str):
            accounts = [accounts]
        amount = spec.get("amount")
        if amount is not None and not isinstance(amount, str):
            raise ToolGateError(f"{path}: tools.{pattern}.amount must be a field path")
        rules.append(
            ToolRule(
                pattern=str(pattern),
                effect=effect,
                amount=amount,
                accounts=tuple(str(a) for a in accounts),
                require_approval=bool(spec.get("require_approval", False)),
            )
        )
    return ToolGateMap(path=path, rules=tuple(rules))


def extract(value: Any, path: str) -> list[Any]:
    """Values at a dotted field path; ``name[]`` iterates a list.

    ``extract({"lines": [{"account": "1030"}]}, "lines[].account") == ["1030"]``.
    Missing fields yield nothing.
    """
    current: list[Any] = [value]
    for part in path.split("."):
        is_list = part.endswith("[]")
        key = part[:-2] if is_list else part
        nxt: list[Any] = []
        for item in current:
            if key:
                if not isinstance(item, dict) or key not in item:
                    continue
                item = item[key]
            if is_list:
                if isinstance(item, list):
                    nxt.extend(item)
            else:
                nxt.append(item)
        current = nxt
    return current


def _to_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        # str() first: a JSON float becomes its shortest repr, never a binary float.
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    tool_name: str
    tool_input: dict[str, Any]
    actor_id: str
    session_id: str | None = None
    tool_use_id: str | None = None
    harness: str | None = None

    @property
    def fingerprint(self) -> str:
        """sha256 over the actor, tool name and canonical arguments."""
        canonical = json.dumps(
            {"actor": self.actor_id, "tool": self.tool_name, "input": self.tool_input},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class ToolDecision:
    decision: DecisionKind
    reason: str
    rule_text: str
    rule_source: str
    detail: str = ""
    audit_id: int | None = None
    request_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision": self.decision,
            "reason": self.reason,
            "rule_text": self.rule_text,
            "rule_source": self.rule_source,
            "detail": self.detail,
            "audit_id": self.audit_id,
        }
        if self.request_id:
            out["request_id"] = self.request_id
            out["approve_command"] = (
                f"CLOSEGATE_ACTOR_ID=human:<approver> closegate-engine toolgate approve "
                f'{self.request_id} --rationale "<why>"'
            )
        return out


def _clause(clause: PolicyClause) -> tuple[str, str, str]:
    return clause.reason.value, clause.rule_text, clause.rule_source


def _evaluate(
    call: ToolCall, gate_map: ToolGateMap | None, policy: Policy
) -> tuple[DecisionKind, str, str, str, str]:
    """Pure part of the decision: (decision, reason, rule_text, rule_source, detail)."""
    if gate_map is None:
        return (
            "deny",
            NO_TOOL_GATE_MAP,
            "Tool calls are denied until a tool-gate map is configured.",
            "system",
            "Set CLOSEGATE_TOOL_GATE_MAP on the gate to a tool-gate map file.",
        )
    rule = gate_map.rule_for(call.tool_name)
    if rule is None:
        return (
            "deny",
            UNMAPPED_TOOL,
            "A tool call that the tool-gate map does not name is denied.",
            str(gate_map.path),
            f"{call.tool_name} matches no entry under tools:.",
        )
    if rule.effect == "read":
        return ("allow", READ_ONLY_TOOL, "effect: read", gate_map.source(rule, "effect"), "")
    if rule.effect == "deny":
        return ("deny", MAP_DENIES_TOOL, "effect: deny", gate_map.source(rule, "effect"), "")

    accounts = {str(a) for path in rule.accounts for a in extract(call.tool_input, path)}
    forced = sorted(accounts & set(policy.always_human_accounts))
    if forced:
        reason, text, source = _clause(policy.clauses[PolicyReason.ACCOUNT_FORCED_HUMAN])
        detail = f"The call touches account {', '.join(forced)}."
        return ("requires_human_approval", reason, text, source, detail)

    if rule.amount is not None:
        values = extract(call.tool_input, rule.amount)
        amounts = [_to_decimal(v) for v in values]
        if not amounts or any(a is None for a in amounts):
            return (
                "deny",
                AMOUNT_UNREADABLE,
                "A write the map gives an amount for is denied when the amount cannot be read.",
                gate_map.source(rule, "amount"),
                f"No number at `{rule.amount}` in the tool input.",
            )
        total = sum((a for a in amounts if a is not None), Decimal(0))
        if abs(total) > policy.cap:
            reason, text, source = _clause(policy.clauses[PolicyReason.MATERIALITY_OVER_THRESHOLD])
            detail = f"Amount {total} at `{rule.amount}` is above the threshold of {policy.cap}."
            return ("requires_human_approval", reason, text, source, detail)

    if rule.require_approval:
        return (
            "requires_human_approval",
            MAP_REQUIRES_APPROVAL,
            "require_approval: true",
            gate_map.source(rule, "require_approval"),
            "",
        )
    return ("allow", WITHIN_POLICY, "No rule requires a human for this call.", "system", "")


# ---------------------------------------------------------------------------
# Audit-backed approvals
# ---------------------------------------------------------------------------


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"]) if row["payload_json"] else {}


def _rows(cx: sqlite3.Connection, event_type: str) -> list[sqlite3.Row]:
    return cx.execute(
        "SELECT * FROM audit_events WHERE event_type=? ORDER BY id", (event_type,)
    ).fetchall()


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _usable_approval(cx: sqlite3.Connection, fingerprint: str, now: datetime) -> str | None:
    """Request id of an approved, unused, unexpired request for this fingerprint."""
    used = {
        _payload(r).get("approval_request_id")
        for r in _rows(cx, EVENT_ALLOWED)
        if _payload(r).get("approval_request_id")
    }
    for row in reversed(_rows(cx, EVENT_APPROVED)):
        p = _payload(row)
        if p.get("fingerprint") != fingerprint or p.get("request_id") in used:
            continue
        if now <= _parse_ts(p["expires_at"]):
            return str(p["request_id"])
    return None


def _open_request(cx: sqlite3.Connection, fingerprint: str) -> str | None:
    """The latest request id for this fingerprint that no human has approved yet."""
    approved = {_payload(r).get("request_id") for r in _rows(cx, EVENT_APPROVED)}
    for row in reversed(_rows(cx, EVENT_APPROVAL_REQUIRED)):
        p = _payload(row)
        if p.get("fingerprint") == fingerprint and p.get("request_id") not in approved:
            return str(p["request_id"])
    return None


def _ensure_actor(cx: sqlite3.Connection, actor_id: str) -> None:
    if ActorRepo.get(cx, actor_id) is None:
        ActorRepo.upsert(
            cx, Actor(id=actor_id, kind=derive_actor_kind(actor_id), display_name=actor_id)
        )


class ToolGate:
    """Decides tool calls and writes one audit row per decision."""

    def __init__(self, settings: EngineSettings, gate_map: ToolGateMap | None = None):
        self.settings = settings
        spec = load_matching_spec(settings.matching_spec_path, settings=settings)
        self.policy = Policy(spec)
        self.gate_map = gate_map
        if gate_map is None and settings.tool_gate_map is not None:
            self.gate_map = load_map(settings.tool_gate_map)

    def _connect(self) -> sqlite3.Connection:
        cx = dbmod.connect(self.settings.db_path)
        dbmod.apply_schema(cx)
        return cx

    def decide(self, call: ToolCall) -> ToolDecision:
        if not call.actor_id.startswith("llm:"):
            decision: DecisionKind = "deny"
            reason, text, source = (
                ACTOR_NOT_ALLOWED,
                "The tool-call gate only accepts llm: actors.",
                "system",
            )
            detail = (
                f"Actor {call.actor_id!r} is not an llm: actor. Configure the hook with the "
                "agent's own llm: id; humans approve through `closegate-engine toolgate approve`."
            )
        else:
            decision, reason, text, source, detail = _evaluate(call, self.gate_map, self.policy)

        now = gate_now_utc()
        payload: dict[str, Any] = {
            "tool_name": call.tool_name,
            "tool_input": call.tool_input,
            "fingerprint": call.fingerprint,
            "tool_use_id": call.tool_use_id,
            "harness": call.harness,
            "decision": decision,
            "reason": reason,
            "rule_text": text,
            "rule_source": source,
            "detail": detail,
        }
        with closing(self._connect()) as cx, dbmod.tx(cx):
            actor_id = call.actor_id
            try:
                derive_actor_kind(actor_id)
            except ValueError:
                actor_id = "engine:v1"  # unknown prefix: attribute the denial to the gate
                payload["asserted_actor"] = call.actor_id
            _ensure_actor(cx, actor_id)
            # Operator kill switch (#81), read in this transaction: a suspended
            # actor is denied whatever the map says, and cannot use an approval.
            record = ActorRepo.get_record(cx, actor_id)
            if record is not None and record.is_suspended:
                clause = ACTOR_SUSPENDED_CLAUSE
                decision, reason = "deny", clause.reason.value
                text, source = clause.rule_text, clause.rule_source
                detail = (
                    f"{actor_id} was suspended by {record.suspended_by} at "
                    f"{record.suspended_at}: {record.suspension_reason}"
                )
                payload.update(
                    gate_decision=payload["decision"],
                    gate_reason=payload["reason"],
                    decision=decision,
                    reason=reason,
                    rule_text=text,
                    rule_source=source,
                    detail=detail,
                    suspended_actor=actor_id,
                )
            request_id: str | None = None
            if decision == "requires_human_approval":
                approved = _usable_approval(cx, call.fingerprint, now)
                if approved is not None:
                    decision, reason = "allow", APPROVED_BY_HUMAN
                    detail = f"A human approved request {approved}; this use consumes it."
                    payload.update(
                        decision=decision,
                        reason=reason,
                        detail=detail,
                        approval_request_id=approved,
                        gate_reason=payload["reason"],
                    )
                else:
                    request_id = _open_request(cx, call.fingerprint) or (
                        "tcr_" + secrets.token_hex(6)
                    )
                    payload["request_id"] = request_id
            event_type = {
                "allow": EVENT_ALLOWED,
                "deny": EVENT_DENIED,
                "requires_human_approval": EVENT_APPROVAL_REQUIRED,
            }[decision]
            audit_id = AuditRepo.write(
                cx,
                AuditEvent(
                    actor_id=actor_id,
                    session_id=call.session_id,
                    event_type=event_type,
                    rationale=detail or None,
                    payload_json=payload,
                ),
            )
        return ToolDecision(
            decision=decision,
            reason=reason,
            rule_text=text,
            rule_source=source,
            detail=detail,
            audit_id=audit_id,
            request_id=request_id,
        )

    # -- approvals ----------------------------------------------------------

    def pending(self) -> list[dict[str, Any]]:
        """Requests waiting for a human, oldest first."""
        with closing(self._connect()) as cx:
            approved = {_payload(r).get("request_id") for r in _rows(cx, EVENT_APPROVED)}
            seen: dict[str, dict[str, Any]] = {}
            for row in _rows(cx, EVENT_APPROVAL_REQUIRED):
                p = _payload(row)
                rid = p.get("request_id")
                if rid and rid not in approved and rid not in seen:
                    seen[rid] = {
                        "request_id": rid,
                        "audit_id": row["id"],
                        "ts": row["ts"],
                        "actor_id": row["actor_id"],
                        "tool_name": p.get("tool_name"),
                        "tool_input": p.get("tool_input"),
                        "reason": p.get("reason"),
                        "detail": p.get("detail"),
                    }
            return list(seen.values())

    def approve(self, request_id: str, approver_id: str, rationale: str) -> int:
        """Record a human approval for ``request_id``. Returns the audit row id."""
        if not approver_id.startswith("human:"):
            raise ToolGateError("Only a human: actor can approve a tool call.")
        if not rationale.strip():
            raise ToolGateError("An approval needs a rationale.")
        with closing(self._connect()) as cx, actor_tx(cx, approver_id, action="toolgate_approve"):
            requests = [
                (row, _payload(row))
                for row in _rows(cx, EVENT_APPROVAL_REQUIRED)
                if _payload(row).get("request_id") == request_id
            ]
            if not requests:
                raise ToolGateError(f"No tool-call request {request_id!r}.")
            if any(_payload(r).get("request_id") == request_id for r in _rows(cx, EVENT_APPROVED)):
                raise ToolGateError(f"Request {request_id!r} is already approved.")
            row, p = requests[-1]
            if row["actor_id"] == approver_id:
                raise ToolGateError("The actor that requested a call cannot approve it.")
            _ensure_actor(cx, approver_id)
            expires = gate_now_utc() + APPROVAL_TTL
            audit_id = AuditRepo.write(
                cx,
                AuditEvent(
                    actor_id=approver_id,
                    event_type=EVENT_APPROVED,
                    rationale=rationale,
                    payload_json={
                        "request_id": request_id,
                        "fingerprint": p["fingerprint"],
                        "tool_name": p["tool_name"],
                        "requested_by": row["actor_id"],
                        "request_audit_id": row["id"],
                        "expires_at": expires.isoformat(),
                    },
                ),
            )
            return audit_id


__all__ = [
    "APPROVAL_TTL",
    "EVENT_TYPES",
    "ToolCall",
    "ToolDecision",
    "ToolGate",
    "ToolGateError",
    "ToolGateMap",
    "ToolRule",
    "extract",
    "load_map",
]
