"""MCP server application factory (``MCPServer``, mcp>=2).

Builds and configures the MCP app with all tools and resources, wiring it to a
ReconciliationService that owns recon.db. The factory pattern lets tests
construct an app pointing at a temp DB without spawning a process.
"""

from __future__ import annotations

import inspect
from typing import Any

from closegate_policy.locks import LockHeld
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ToolError,
    UnexpectedResourceError,
    UnexpectedToolError,
)
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon

from closegate_engine import __version__
from closegate_engine.config import EngineSettings, MatchingSpec, load_matching_spec, load_settings
from closegate_engine.domain.errors import ReconError
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.mcp_server.prompts import register_prompts
from closegate_engine.mcp_server.resources import register_resources
from closegate_engine.mcp_server.tools import register_tools
from closegate_engine.workflows.ap_three_way.mcp_resources import register_ap_resources
from closegate_engine.workflows.ap_three_way.mcp_tools import register_ap_tools

SERVER_NAME = "closegate-engine"
SERVER_WEBSITE = "https://github.com/esploro-group/closegate"
SERVER_ICON = (
    "https://raw.githubusercontent.com/esploro-group/closegate/main/"
    "documentation/assets/logo-mark.svg"
)
SERVER_INSTRUCTIONS = """\
closegate is the policy gate in front of a finance book of record \
(reconciliation and AP three-way match). Every write you request passes \
through a server-side gate that enforces segregation of duties (SoD), \
materiality thresholds, sensitive-account routing and human-in-the-loop \
(HITL) approval, and records an append-only audit event.

How to work with it:
- Your identity is bound to the connection (X-Actor-Id header over HTTP, \
CLOSEGATE_ACTOR_ID over stdio). Tools never take an actor id; do not try \
to act as anyone else.
- Each tool carries a tier in _meta["group.esploro.closegate/tier"]: T0 \
read/propose, T1 reversible, T2 needs a human approver, T3 needs two \
distinct humans.
- A result with `requires_human_approval: true` or a `policy_violation` is \
the gate's answer, not a transient failure. Stop, quote `rule_text` \
verbatim with its `rule_source`, and hand the decision to a human. Never \
retry it under a different framing.
- A result with isError=true carries `error` and `error_code` \
(not_found, invalid_argument, invalid_state, sod_violation); fix the call.
- Read context from resources before acting: recon://status, \
recon://policy, recon://exceptions, recon://matches/{state}, recon://audit, \
ap://summary. Prompts close_reconciliation, investigate_entry, \
review_escalations and ap_invoice_review package the common workflows."""


#: Exceptions the engine raises on purpose, with a message written for the
#: caller: no actor identity (ValueError), a missing FX rate (FxRateError, a
#: LookupError), a refused transition, a gate refusal or a held lock.
_EXPLAINED_ERRORS: tuple[type[BaseException], ...] = (ValueError, LookupError, ReconError, LockHeld)


class ClosegateServer(MCPServer):
    """``MCPServer`` that keeps the engine's own error messages visible.

    mcp>=2 replaces the message of any exception a tool or resource raises,
    other than ``ToolError`` / ``ResourceError``, with ``Error executing tool
    <name>`` / ``Error reading resource <uri>``. mcp 1.x appended the
    original message, and closegate relies on it: an agent without an actor
    identity, or a resource that needs an FX rate nobody configured, must be
    told why. For the exceptions in ``_EXPLAINED_ERRORS`` this restores the
    1.x message; anything else (a genuine crash) keeps the SDK's masked text.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, _EXPLAINED_ERRORS):
                raise ToolError(f"{exc}: {cause}") from cause
            raise

    async def read_resource(self, uri: Any, context: Any = None) -> Any:
        try:
            return await super().read_resource(uri, context)
        except UnexpectedResourceError as exc:
            cause = exc.__cause__
            if isinstance(cause, _EXPLAINED_ERRORS):
                raise ResourceError(f"{exc}: {cause}") from cause
            raise


def build_app(
    settings: EngineSettings | None = None,
    spec: MatchingSpec | None = None,
) -> tuple[MCPServer, ReconciliationService]:
    """Construct a configured MCPServer app and the underlying service.

    Returns (app, service) so callers (tests, transports) can introspect or
    call the service directly without going through MCP.
    """
    if settings is None:
        settings = load_settings()
    if spec is None:
        spec = load_matching_spec(settings.matching_spec_path, settings=settings)
    service = ReconciliationService(settings, spec)
    app = ClosegateServer(
        SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        website_url=SERVER_WEBSITE,
        icons=[Icon(src=SERVER_ICON, mime_type="image/svg+xml", sizes=["any"])],
        # closegate's own version in serverInfo (not the mcp SDK's).
        version=__version__,
    )
    register_tools(app, service)
    register_resources(app, service)
    register_ap_tools(app, settings)
    register_ap_resources(app, settings)
    register_prompts(app)
    _dedent_resource_descriptions(app)
    return app, service


def transport_security(settings: EngineSettings) -> TransportSecuritySettings:
    """DNS-rebinding protection for the streamable-http app.

    Configured explicitly: left to its default, the SDK auto-enables
    DNS-rebinding protection allowing only localhost Host headers, which 421s
    server-to-server callers that reach the engine by service name
    (agent -> http://engine:8001/mcp). The allowed-host list is env-driven
    (CLOSEGATE_MCP_ALLOWED_HOSTS) and always covers localhost. In mcp>=2 this
    is passed to ``streamable_http_app()``, not the server constructor.
    """
    allowed_hosts = settings.mcp_allowed_host_list
    allowed_origins = [f"http://{h}" for h in allowed_hosts] + [
        f"https://{h}" for h in allowed_hosts
    ]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def _dedent_resource_descriptions(app: MCPServer) -> None:
    """Resource descriptions come from indented docstrings; clean them up."""
    manager = app._resource_manager
    for item in [*manager.list_resources(), *manager.list_templates()]:
        if item.description:
            item.description = inspect.cleandoc(item.description)
