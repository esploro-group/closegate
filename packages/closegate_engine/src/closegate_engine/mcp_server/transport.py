"""Transport entrypoints for the MCP server.

Two transports are supported:
  stdio              — for Claude Desktop and the eval harness; actor identity
                       comes from CLOSEGATE_ACTOR_ID in the parent env.
  streamable-http    — for the in-app agent service; actor identity comes from
                       the X-Actor-Id header on each HTTP request.

In the HTTP path we mount a Starlette middleware that copies X-Actor-Id into
the auth.actor_id_var ContextVar so tools and resources can resolve identity
without ever accepting it as a payload field.
"""

from __future__ import annotations

import logging

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.server import build_app

log = logging.getLogger(__name__)


class ActorIdMiddleware(BaseHTTPMiddleware):
    """Copies the X-Actor-Id header into the auth ContextVar for the request scope.

    The ContextVar isolates concurrent requests; FastMCP's async handlers
    inherit the contextvars set by the surrounding ASGI scope.
    """

    async def dispatch(self, request: Request, call_next):
        actor_id = request.headers.get("x-actor-id")
        token = auth.set_actor_id(actor_id)
        try:
            return await call_next(request)
        finally:
            auth.actor_id_var.reset(token)


async def _healthz(_request: Request) -> JSONResponse:
    """Liveness probe for container orchestration (compose/k8s healthchecks).

    The FastMCP streamable-http app exposes only the /mcp endpoint, so without
    this route the deploy healthcheck (`curl /healthz`) 404s and the engine is
    marked unhealthy, blocking dependent services.
    """
    return JSONResponse({"status": "ok"})


def run_stdio() -> None:
    """Run the server over stdio. CLOSEGATE_ACTOR_ID env var carries identity."""
    app, _service = build_app()
    app.run(transport="stdio")


def run_http(host: str = "127.0.0.1", port: int = 8001) -> None:
    """Run the server over streamable-http with X-Actor-Id middleware."""
    app, _service = build_app()
    # Configure the underlying server bind address before retrieving the ASGI app.
    app.settings.host = host
    app.settings.port = port
    asgi = app.streamable_http_app()
    # Wrap the FastMCP-built Starlette app with our middleware. We construct a
    # fresh Starlette wrapper that delegates to the inner app.
    wrapped = Starlette(
        debug=False,
        routes=[Route("/healthz", _healthz), *asgi.routes],
        middleware=[Middleware(ActorIdMiddleware)],
        lifespan=asgi.router.lifespan_context,
    )
    import uvicorn
    uvicorn.run(wrapped, host=host, port=port, log_level="info")
