"""The engine against MCP Python SDK 2.x clients (#5).

A 2.x ``Client`` opens with a ``server/discover`` probe (``mode="auto"``) and
only falls back to ``initialize`` for an older server. Against the 1.x server
that probe was answered with dozens of lines of pydantic validation errors on
stderr. These tests connect real 2.x clients over stdio and streamable HTTP
and check the session is clean and the surface (titles, annotations, the tier
``_meta`` key, actor binding and the gate's answers) is unchanged.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

import httpx2
import pytest
from closegate_engine import __version__
from closegate_engine.config import EngineSettings
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.catalog import TIER_META_KEY, TOOLS
from closegate_engine.mcp_server.transport import build_http_app
from mcp.client import Client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from mcp import StdioServerParameters

_PROPOSE = {
    "gl_entry_id": "GL-2025-04-0001",
    "sl_entry_ids": ["SL-2025-04-0001"],
    "match_type": "exact_match",
    "rationale": "same ref and amount",
}


@pytest.fixture(autouse=True)
def _reset_actor():
    auth.set_actor_id(None)
    yield
    auth.set_actor_id(None)


async def _check_surface(client: Client) -> None:
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == set(TOOLS)
    for name, spec in TOOLS.items():
        tool = tools[name]
        assert tool.title == spec.title
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is spec.read_only
        assert tool.meta == {TIER_META_KEY: spec.tier}
    prompts = await client.list_prompts()
    assert len(prompts.prompts) == 4


async def test_sdk2_client_over_stdio_is_clean(tmp_path: Path):
    """``Client`` in its default auto mode, over stdio, with stderr captured."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOSEGATE_")} | {
        "CLOSEGATE_ACTOR_ID": "llm:stdio-sdk2",
        "CLOSEGATE_DB_PATH": str(tmp_path / "recon.db"),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            "from closegate_engine.cli import app; app()",
            "mcp",
            "serve",
            "--transport",
            "stdio",
        ],
        env=env,
        cwd=str(tmp_path),
    )
    stderr_path = tmp_path / "stderr.log"
    with stderr_path.open("w") as errlog:
        async with Client(stdio_client(params, errlog=errlog)) as client:
            assert client.server_info is not None
            assert client.server_info.name == "closegate-engine"
            assert client.server_info.version == __version__
            assert "requires_human_approval" in (client.instructions or "")
            await _check_surface(client)
            refusal = await client.call_tool("propose_match", _PROPOSE)
            # The gate's answer is a normal result, not an error.
            assert refusal.is_error is False
            assert refusal.structured_content["requires_human_approval"] is True
            missing = await client.call_tool("investigate_exception", {"entry_id": "nope"})
            assert missing.is_error is True
            assert missing.structured_content["error_code"] == "not_found"
    stderr = stderr_path.read_text()
    assert "server/discover" not in stderr, stderr
    assert "validation error" not in stderr.lower(), stderr
    assert "Traceback" not in stderr, stderr


@contextlib.asynccontextmanager
async def _http_client(settings: EngineSettings, headers: dict[str, str]):
    asgi = build_http_app(settings)
    async with asgi.router.lifespan_context(asgi):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=asgi),
            base_url="http://127.0.0.1:8001",
            headers=headers,
        ) as http:
            transport = streamable_http_client("http://127.0.0.1:8001/mcp", http_client=http)
            async with Client(transport) as client:
                yield client


async def test_sdk2_client_over_http_binds_the_actor_from_the_header(seeded_db, monkeypatch):
    monkeypatch.delenv("CLOSEGATE_ACTOR_ID", raising=False)
    async with _http_client(seeded_db, {"X-Actor-Id": "llm:http-sdk2"}) as client:
        await _check_surface(client)
        refusal = await client.call_tool("propose_match", _PROPOSE)
        assert refusal.is_error is False
        assert refusal.structured_content["requires_human_approval"] is True
        status = await client.read_resource("recon://status")
        assert "entries_by_state" in status.contents[0].text


async def test_sdk2_client_without_actor_is_told_why(seeded_db, monkeypatch):
    """mcp 2.x masks unexpected tool exceptions; the missing-actor reason must still reach the client."""
    monkeypatch.delenv("CLOSEGATE_ACTOR_ID", raising=False)
    async with _http_client(seeded_db, {}) as client:
        result = await client.call_tool("run_recon_pass", {})
        assert result.is_error is True
        assert "No actor identity" in result.content[0].text
