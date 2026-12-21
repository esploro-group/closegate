"""Async MCP client with per-actor connection pooling.

The agent service never imports the engine package directly — everything goes
through MCP. Previously every read/call opened a fresh streamable-http session
(POST init → GET handshake → POST request → DELETE teardown), which made
parallel UI fetches expensive. Now sessions are pooled by (url, actor_id);
the first request creates the session, subsequent ones reuse it.

Concurrency model:
- One pool entry per (url, actor_id) pair.
- Each entry has an asyncio.Lock that serializes requests on its session.
  The MCP `ClientSession` does support concurrent JSON-RPC requests, but
  serializing keeps the implementation predictable and avoids surprises
  with the underlying SSE stream — at the cost of small extra latency
  when the dashboard fires `Promise.all([...])` reads. Net win is still
  large because we skip 4 connection handshakes.
- On any exception during a call, the session is invalidated and the next
  call recreates it. The error bubbles up so the caller can decide how to
  retry.
- The pool is per-process (not per-worker-shared); each uvicorn worker has
  its own pool. That's fine for the demo scale.

Lifecycle:
- Use `init_pool()` (idempotent) on app startup.
- Use `close_pool()` on app shutdown to cleanly DELETE all sessions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack
from typing import Any

import httpx2
from mcp.client.streamable_http import streamable_http_client

from mcp import ClientSession

log = logging.getLogger(__name__)


def engine_headers(actor_id: str) -> dict[str, str]:
    """Headers for every MCP request to the engine.

    ``X-Actor-Id`` binds the identity of the request. When the engine's HTTP
    transport is protected with ``CLOSEGATE_MCP_AUTH_TOKEN``, the same
    variable in the agent's environment adds the bearer token.
    """
    headers = {"X-Actor-Id": actor_id}
    token = os.environ.get("CLOSEGATE_MCP_AUTH_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class _PooledSession:
    """One MCP session for a given (url, actor_id) pair."""

    __slots__ = ("url", "actor_id", "exit_stack", "session", "lock")

    def __init__(self, url: str, actor_id: str):
        self.url = url
        self.actor_id = actor_id
        self.exit_stack: AsyncExitStack | None = None
        self.session: ClientSession | None = None
        self.lock = asyncio.Lock()


_pool: dict[tuple[str, str], _PooledSession] = {}
_pool_create_lock = asyncio.Lock()
_pool_alive = True


async def init_pool() -> None:
    """Idempotent. Currently nothing to do up-front; sessions are lazy."""
    global _pool_alive
    _pool_alive = True


async def close_pool() -> None:
    """Cleanly close every pooled session. Call on app shutdown."""
    global _pool_alive
    _pool_alive = False
    keys = list(_pool.keys())
    for k in keys:
        ps = _pool.pop(k, None)
        if ps and ps.exit_stack is not None:
            try:
                await ps.exit_stack.aclose()
            except Exception as exc:
                log.warning("error closing MCP session %s: %s", k, exc)


async def _get_or_create(url: str, actor_id: str) -> _PooledSession:
    """Return the pooled session for (url, actor_id), creating if missing."""
    key = (url, actor_id)
    ps = _pool.get(key)
    if ps is not None and ps.session is not None:
        return ps
    async with _pool_create_lock:
        ps = _pool.get(key)
        if ps is not None and ps.session is not None:
            return ps
        ps = _PooledSession(url, actor_id)
        stack = AsyncExitStack()
        try:
            # mcp>=2: headers and timeouts live on the httpx2 client (v1's
            # streamablehttp_client defaults: 30 s, 300 s for the SSE read).
            http_client = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers=engine_headers(actor_id), timeout=httpx2.Timeout(30, read=300)
                )
            )
            read, write = await stack.enter_async_context(
                streamable_http_client(url, http_client=http_client)
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            ps.exit_stack = stack
            ps.session = session
            _pool[key] = ps
            log.debug("MCP session opened for actor=%s", actor_id)
            return ps
        except BaseException:
            # If we fail mid-setup, make sure we don't leak the partial stack.
            try:
                await stack.aclose()
            except Exception:
                pass
            raise


async def _invalidate(ps: _PooledSession) -> None:
    """Drop a poisoned session from the pool. Best-effort close."""
    key = (ps.url, ps.actor_id)
    _pool.pop(key, None)
    if ps.exit_stack is not None:
        try:
            await ps.exit_stack.aclose()
        except Exception:
            pass
    ps.exit_stack = None
    ps.session = None


async def _with_session(url: str, actor_id: str, fn):
    """Run `fn(session)` on the pooled session, retrying once if the session
    appears poisoned (engine restart, dropped connection, etc.).
    """
    ps = await _get_or_create(url, actor_id)
    async with ps.lock:
        try:
            return await fn(ps.session)
        except Exception as exc:
            log.warning("MCP call failed on pooled session (%s): %s — reconnecting", actor_id, exc)
            await _invalidate(ps)
    # Retry once with a fresh session.
    ps = await _get_or_create(url, actor_id)
    async with ps.lock:
        return await fn(ps.session)


async def _content_text(contents) -> str:
    if hasattr(contents, "contents"):
        return "\n".join(c.text for c in contents.contents if hasattr(c, "text"))
    if isinstance(contents, list):
        return "\n".join(c.text if hasattr(c, "text") else str(c) for c in contents)
    return str(contents)


# --- Public API ------------------------------------------------------------


async def read_resource(url: str, uri: str, actor_id: str) -> dict | str:
    """Read an MCP resource as the given actor. Parses JSON if possible."""

    async def _do(session: ClientSession):
        return await session.read_resource(uri)

    result = await _with_session(url, actor_id, _do)
    text = await _content_text(result)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text


async def list_tools(url: str, actor_id: str) -> list[dict[str, Any]]:
    async def _do(session: ClientSession):
        return await session.list_tools()

    result = await _with_session(url, actor_id, _do)
    return [
        {
            "name": t.name,
            "description": t.description or "",
            "input_schema": t.input_schema or {},
        }
        for t in result.tools
    ]


async def list_resources(url: str, actor_id: str) -> dict[str, Any]:
    async def _do(session: ClientSession):
        r = await session.list_resources()
        t = await session.list_resource_templates()
        return r, t

    r, t = await _with_session(url, actor_id, _do)
    return {
        "resources": [
            {"uri": str(x.uri), "name": x.name or "", "description": x.description or ""}
            for x in r.resources
        ],
        "templates": [
            {
                "uri_template": x.uri_template,
                "name": x.name or "",
                "description": x.description or "",
            }
            for x in t.resource_templates
        ],
    }


async def call_tool(url: str, tool_name: str, args: dict, actor_id: str) -> dict[str, Any]:
    """Call an MCP tool. Returns the structured result dict."""

    async def _do(session: ClientSession):
        return await session.call_tool(tool_name, args)

    result = await _with_session(url, actor_id, _do)
    sc = getattr(result, "structured_content", None)
    if isinstance(sc, dict):
        return sc
    if result.content:
        first = result.content[0]
        if hasattr(first, "text"):
            try:
                return json.loads(first.text)
            except (json.JSONDecodeError, ValueError):
                return {"text": first.text}
    return {}


# --- Diagnostics -----------------------------------------------------------


def pool_stats() -> dict[str, Any]:
    """Snapshot of the pool — for /healthz and observability."""
    return {
        "alive": _pool_alive,
        "sessions": [
            {"url": k[0], "actor_id": k[1], "open": v.session is not None} for k, v in _pool.items()
        ],
    }
