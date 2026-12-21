"""Single source of truth for MCP tool presentation metadata.

Every tool the engine exposes over MCP has one entry here carrying:

* a human-readable ``title`` (shown by clients such as Claude Desktop, Cursor
  and VS Code in place of the snake_case name),
* its automation ``tier`` (T0 read/propose, T1 reversible, T2 HITL,
  T3 dual-HITL; see ``closegate_policy.tiers``),
* MCP ``ToolAnnotations`` hints.

How the annotations are derived (documented so reviewers can check them):

``readOnlyHint``
    True only when the tool performs no writes at all. Several T0 tools
    (``run_recon_pass``, ``propose_match``, ``ap_match_three_way``) *persist*
    proposals, so they are not read-only even though they are tier T0.
``destructiveHint``
    True for T2 and T3 tools: the state changes a human approver is
    accountable for (confirming matches, approving invoices and payment
    runs, submitting payments). Lower-tier writes are additive or
    reversible and are marked False.
``idempotentHint``
    True when repeating the same call has no additional effect.
``openWorldHint``
    True only for ``ap_submit_payment_run``, whose contract is hand-off to a
    bank / ACH rail. Every other tool works on the local book of record.

Annotations are *hints* for clients (for example, to decide when to ask the
user for confirmation). They are never the enforcement mechanism: the policy
gate enforces SoD, materiality and HITL server-side regardless of what a
client does with the hints.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from mcp.types import ToolAnnotations

F = TypeVar("F", bound=Callable[..., Any])

#: Namespaced ``_meta`` key carrying the automation tier on every tool.
TIER_META_KEY = "group.esploro.closegate/tier"


@dataclass(frozen=True)
class ToolSpec:
    title: str
    tier: str
    read_only: bool
    idempotent: bool = False
    open_world: bool = False

    @property
    def destructive(self) -> bool:
        return self.tier in ("T2", "T3")

    def annotations(self) -> ToolAnnotations:
        return ToolAnnotations(
            title=self.title,
            read_only_hint=self.read_only,
            destructive_hint=False if self.read_only else self.destructive,
            idempotent_hint=True if self.read_only else self.idempotent,
            open_world_hint=self.open_world,
        )


TOOLS: dict[str, ToolSpec] = {
    # --- Reconciliation -----------------------------------------------------
    "run_recon_pass": ToolSpec("Run reconciliation pass", "T0", read_only=False),
    "propose_match": ToolSpec("Propose a GL/SL match", "T0", read_only=False),
    "confirm_match": ToolSpec("Confirm a proposed match", "T2", read_only=False),
    "reject_match": ToolSpec("Reject a proposed match", "T1", read_only=False),
    "flag_exception": ToolSpec("Flag an entry as an exception", "T1", read_only=False),
    "investigate_exception": ToolSpec("Investigate an entry", "T0", read_only=True),
    "generate_close_summary": ToolSpec("Generate close summary", "T0", read_only=True),
    "query_audit": ToolSpec("Query the audit log", "T0", read_only=True),
    # --- Escalation ---------------------------------------------------------
    "escalate_match": ToolSpec("Escalate a match to a manager", "T1", read_only=False),
    "list_pending_escalations": ToolSpec("List pending escalations", "T0", read_only=True),
    "resolve_escalation": ToolSpec("Resolve an escalation", "T1", read_only=False),
    # --- AP three-way match -------------------------------------------------
    "ap_ingest_invoice": ToolSpec(
        "Ingest a vendor invoice", "T0", read_only=False, idempotent=True
    ),
    "ap_propose_invoice_coding": ToolSpec("Propose invoice GL coding", "T0", read_only=True),
    "ap_match_three_way": ToolSpec("Run AP three-way match", "T0", read_only=False),
    "ap_confirm_invoice_coding": ToolSpec(
        "Confirm invoice GL coding", "T1", read_only=False, idempotent=True
    ),
    "ap_approve_invoice_for_payment": ToolSpec(
        "Approve an invoice for payment", "T2", read_only=False
    ),
    "ap_propose_payment_run": ToolSpec("Propose a payment run", "T2", read_only=False),
    "ap_approve_payment_run": ToolSpec("Approve a payment run", "T2", read_only=False),
    "ap_submit_payment_run": ToolSpec(
        "Submit a payment run (irreversible)", "T3", read_only=False, open_world=True
    ),
}


def tool_options(name: str) -> dict[str, Any]:
    """Keyword arguments for ``MCPServer.tool()`` for the named tool.

    Raises ``KeyError`` for a tool missing from the catalog, so a new tool
    cannot ship without a title, tier and annotations.
    """
    spec = TOOLS[name]
    return {
        "name": name,
        "title": spec.title,
        "annotations": spec.annotations(),
        "meta": {TIER_META_KEY: spec.tier},
    }


def catalog_tool(app: Any, name: str) -> Callable[[F], F]:
    """Register ``fn`` on ``app`` as the catalogued tool ``name``.

    Applies the catalog's title, annotations and tier ``_meta``, and uses the
    function's docstring, dedented, as the tool description.
    """

    def decorate(fn: F) -> F:
        description = inspect.cleandoc(fn.__doc__) if fn.__doc__ else None
        app.tool(description=description, **tool_options(name))(fn)
        return fn

    return decorate
