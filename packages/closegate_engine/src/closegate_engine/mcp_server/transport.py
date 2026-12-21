"""Transport entrypoints for the MCP server.

Two transports are supported:
  stdio              — for Claude Desktop, Claude Code, Cursor, VS Code and the
                       eval harness; actor identity comes from
                       CLOSEGATE_ACTOR_ID in the parent env.
  streamable-http    — for the in-app agent service and remote clients; actor
                       identity comes from the X-Actor-Id header on each HTTP
                       request. Served at /mcp, with a /healthz probe and the
                       tool-call gate for harness hooks at POST /gate/tool-call
                       (closegate_engine.toolgate).

In the HTTP path we mount a Starlette middleware that copies X-Actor-Id into
the auth.actor_id_var ContextVar so tools and resources can resolve identity
without ever accepting it as a payload field.

HTTP authentication: set CLOSEGATE_MCP_AUTH_TOKEN and every request except
/healthz must present ``Authorization: Bearer <token>``. The token
authenticates the *calling service*; that service then asserts the actor via
X-Actor-Id. Without a token the transport trusts its network, so bind it to
loopback or put an authenticating proxy in front (a warning is logged when it
listens on a non-loopback address unauthenticated).

All logging goes to stderr: on stdio, stdout belongs to the JSON-RPC stream.
"""

from __future__ import annotations

import hmac
import logging
import sys

import anyio.to_thread
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from closegate_engine.config import EngineSettings, load_settings
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app, transport_security

log = logging.getLogger(__name__)

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_PUBLIC_PATHS = {"/healthz"}


class ActorIdMiddleware(BaseHTTPMiddleware):
    """Copies the X-Actor-Id header into the auth ContextVar for the request scope.

    The ContextVar isolates concurrent requests; the SDK's handlers (async
    ones, and sync ones on the worker thread mcp>=2 runs them on) inherit the
    contextvars set by the surrounding ASGI scope.
    """

    async def dispatch(self, request: Request, call_next):
        actor_id = request.headers.get("x-actor-id")
        token = auth.set_actor_id(actor_id)
        try:
            return await call_next(request)
        finally:
            auth.actor_id_var.reset(token)


class BearerTokenMiddleware(BaseHTTPMiddleware):
    """Require ``Authorization: Bearer <token>`` on every non-public path."""

    def __init__(self, app, token: str):
        super().__init__(app)
        self._token = token.encode()

    async def dispatch(self, request: Request, call_next):
        if request.url.path in _PUBLIC_PATHS:
            return await call_next(request)
        header = request.headers.get("authorization", "")
        scheme, _, presented = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            presented.strip().encode(), self._token
        ):
            return JSONResponse(
                {"error": "unauthorized", "detail": "missing or invalid bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="closegate-mcp"'},
            )
        return await call_next(request)


async def _healthz(_request: Request) -> JSONResponse:
    """Liveness probe for container orchestration (compose/k8s healthchecks).

    The MCPServer streamable-http app exposes only the /mcp endpoint, so without
    this route the deploy healthcheck (`curl /healthz`) 404s and the engine is
    marked unhealthy, blocking dependent services.
    """
    return JSONResponse({"status": "ok"})


def _tool_gate_route(settings: EngineSettings) -> Route:
    """``POST /gate/tool-call``: the tool-call gate for agent-harness hooks.

    The body is ``{"tool_name", "tool_input", "session_id"?, "tool_use_id"?,
    "harness"?}``. The actor comes from ``X-Actor-Id``, never from the body.
    The answer is ``{"decision": "allow" | "deny" | "requires_human_approval",
    "reason", "rule_text", "rule_source", "detail", "audit_id", "request_id"?}``;
    see :mod:`closegate_engine.toolgate`. Bearer-token auth, when configured,
    applies as for ``/mcp``.
    """
    from closegate_engine.toolgate import ToolCall, ToolGate, ToolGateError

    gate: ToolGate | None = None
    gate_error: str | None = None
    try:
        gate = ToolGate(settings)
    except ToolGateError as exc:
        gate_error = str(exc)
        log.error("tool-call gate disabled: %s", exc)

    async def tool_call(request: Request) -> JSONResponse:
        if gate is None:
            return JSONResponse({"error": "tool_gate_unavailable", "detail": gate_error}, 503)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, 400)
        tool_name = body.get("tool_name") if isinstance(body, dict) else None
        tool_input = body.get("tool_input", {}) if isinstance(body, dict) else None
        if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
            return JSONResponse(
                {"error": "invalid_request", "detail": "tool_name and tool_input are required"},
                400,
            )
        actor_id = request.headers.get("x-actor-id") or ""
        if not actor_id:
            return JSONResponse(
                {"error": "no_actor", "detail": "send the actor in the X-Actor-Id header"}, 400
            )

        def _opt(key: str) -> str | None:
            value = body.get(key)
            return value if isinstance(value, str) else None

        call = ToolCall(
            tool_name=tool_name,
            tool_input=tool_input,
            actor_id=actor_id,
            session_id=_opt("session_id"),
            tool_use_id=_opt("tool_use_id"),
            harness=_opt("harness"),
        )
        decision = await anyio.to_thread.run_sync(gate.decide, call)
        return JSONResponse(decision.to_payload())

    return Route("/gate/tool-call", tool_call, methods=["POST"])


def _configure_logging() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO, stream=sys.stderr, format="closegate-engine: %(message)s"
        )


def ensure_database(settings: EngineSettings) -> bool:
    """Create and seed the database on first start. Returns True if it did.

    Only acts when the database file does not exist yet and
    ``CLOSEGATE_MCP_AUTO_SEED`` is not disabled; an existing book of record
    is never modified. After loading the entries it runs one recon pass as
    ``engine:v1`` (what ``closegate-engine seed && closegate-engine recon``
    does), so a fresh server already has proposed matches for an agent to
    work on. ``run_recon_pass`` only accepts ``engine:`` actors, so an LLM
    client could not do this step itself.
    """
    if settings.db_path.exists() or not settings.mcp_auto_seed:
        return False
    from closegate_engine.config import load_matching_spec
    from closegate_engine.domain.models import Actor, ActorKind
    from closegate_engine.engine.service import ReconciliationService
    from closegate_engine.store import db as dbmod
    from closegate_engine.store.seed import load_entries_into_db

    spec = load_matching_spec(settings.matching_spec_path, settings=settings)
    cx = dbmod.connect(settings.db_path)
    try:
        dbmod.apply_schema(cx)
        counts = load_entries_into_db(cx, settings)
    finally:
        cx.close()
    service = ReconciliationService(settings, spec)
    engine = Actor(id="engine:v1", kind=ActorKind.ENGINE, display_name="Reconciliation Engine v1")
    result = service.run_recon_pass(engine)
    log.info(
        "initialised %s from %s (%d GL + %d SL entries; %d matches proposed, %d need a human)",
        settings.db_path,
        settings.seed_dir,
        counts["gl"],
        counts["sl"],
        len(result.matches_proposed),
        len(result.requires_approval),
    )
    return True


def build_http_app(settings: EngineSettings | None = None) -> Starlette:
    """The ASGI app served by ``mcp serve --transport http``.

    Exposed separately from :func:`run_http` so tests (and adopters embedding
    the engine in their own ASGI server) can mount it without uvicorn.
    """
    settings = settings or load_settings()
    app, _service = build_app(settings=settings)
    asgi = app.streamable_http_app(transport_security=transport_security(settings))
    middleware = [Middleware(ActorIdMiddleware)]
    if settings.mcp_auth_token is not None and settings.mcp_auth_token.get_secret_value():
        # Outermost, so unauthenticated requests never reach the MCP app.
        middleware.insert(
            0, Middleware(BearerTokenMiddleware, token=settings.mcp_auth_token.get_secret_value())
        )
    return Starlette(
        debug=False,
        routes=[Route("/healthz", _healthz), _tool_gate_route(settings), *asgi.routes],
        middleware=middleware,
        lifespan=asgi.router.lifespan_context,
    )


def run_stdio() -> None:
    """Run the server over stdio. CLOSEGATE_ACTOR_ID env var carries identity."""
    _configure_logging()
    settings = load_settings()
    ensure_database(settings)
    try:
        auth.resolve_actor(settings)
    except ValueError as exc:
        # Keep serving (clients can still list tools and prompts), but say why
        # every tool call will fail.
        log.warning("%s", exc)
    app, _service = build_app(settings=settings)
    app.run(transport="stdio")


def run_http(host: str = "127.0.0.1", port: int = 8001) -> None:
    """Run the server over streamable-http with X-Actor-Id middleware."""
    _configure_logging()
    settings = load_settings()
    ensure_database(settings)
    if host not in _LOOPBACK and settings.mcp_auth_token is None:
        log.warning(
            "MCP HTTP is listening on %s without authentication; any client that can "
            "reach it can assert any X-Actor-Id. Set CLOSEGATE_MCP_AUTH_TOKEN or put an "
            "authenticating proxy in front.",
            host,
        )
    asgi = build_http_app(settings)
    import uvicorn

    uvicorn.run(asgi, host=host, port=port, log_level="info")
