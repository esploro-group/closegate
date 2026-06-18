"""FastMCP application factory.

Builds and configures the MCP app with all tools and resources, wiring it to a
ReconciliationService that owns recon.db. The factory pattern lets tests
construct an app pointing at a temp DB without spawning a process.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from closegate_engine.config import EngineSettings, MatchingSpec, load_matching_spec, load_settings
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.mcp_server.resources import register_resources
from closegate_engine.mcp_server.tools import register_tools
from closegate_engine.workflows.ap_three_way.mcp_resources import register_ap_resources
from closegate_engine.workflows.ap_three_way.mcp_tools import register_ap_tools


SERVER_NAME = "closegate-engine"
SERVER_INSTRUCTIONS = (
    "closegate reconciliation engine MCP. Use the propose/confirm/reject tools to act on the "
    "reconciliation; use the recon:// resources for read-only context. Every "
    "policy violation response carries the verbatim spec rule_text plus its "
    "rule_source pointer — quote them when refusing."
)


def build_app(
    settings: EngineSettings | None = None,
    spec: MatchingSpec | None = None,
) -> tuple[FastMCP, ReconciliationService]:
    """Construct a configured FastMCP app and the underlying service.

    Returns (app, service) so callers (tests, transports) can introspect or
    call the service directly without going through MCP.
    """
    if settings is None:
        settings = load_settings()
    if spec is None:
        spec = load_matching_spec(settings.matching_spec_path)
    service = ReconciliationService(settings, spec)
    # Explicitly configure transport security. Left to its default, FastMCP
    # auto-enables DNS-rebinding protection allowing only localhost Host
    # headers, which 421s server-to-server callers that reach the engine by
    # service name (agent → http://engine:8001/mcp). The allowed-host list is
    # env-driven (CLOSEGATE_MCP_ALLOWED_HOSTS) and always covers localhost.
    allowed_hosts = settings.mcp_allowed_host_list
    allowed_origins = [f"http://{h}" for h in allowed_hosts] + [
        f"https://{h}" for h in allowed_hosts
    ]
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    app = FastMCP(
        SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        transport_security=transport_security,
    )
    register_tools(app, service)
    register_resources(app, service)
    register_ap_tools(app, settings)
    register_ap_resources(app, settings)
    return app, service
