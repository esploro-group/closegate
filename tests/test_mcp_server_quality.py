"""MCP server quality bar: metadata, schemas, prompts, errors, transports.

These tests pin the parts of the MCP surface that clients and models rely on
beyond "the tool exists": human titles, tool annotations that agree with the
tier, self-describing input schemas, isError results, prompts, JSON
resources, HTTP bearer auth, first-run bootstrap and a real stdio launch.
"""

from __future__ import annotations

import filecmp
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from closegate_engine import __version__
from closegate_engine.config import DEMO_SEED_DIR, EngineSettings, MatchingSpec
from closegate_engine.mcp_server import auth
from closegate_engine.mcp_server.catalog import TIER_META_KEY, TOOLS
from closegate_engine.mcp_server.server import build_app
from closegate_engine.mcp_server.transport import build_http_app, ensure_database
from closegate_policy.tiers import get_tool_info
from mcp.types import CallToolResult
from pydantic import SecretStr

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((REPO_ROOT / "mcp" / "server.json").read_text())
MANIFEST_TOOLS = {
    t["name"]: t["tier"]
    for t in MANIFEST["_meta"]["io.modelcontextprotocol.registry/publisher-provided"]["tools"]
}


@pytest.fixture
def mcp_app(seeded_db: EngineSettings, spec: MatchingSpec):
    app, _service = build_app(settings=seeded_db, spec=spec)
    return app


@pytest.fixture(autouse=True)
def _reset_actor():
    auth.set_actor_id(None)
    yield
    auth.set_actor_id(None)


# --- Tool metadata -----------------------------------------------------------


async def test_catalog_covers_exactly_the_runtime_tools(mcp_app):
    names = {t.name for t in await mcp_app.list_tools()}
    assert names == set(TOOLS)


async def test_every_tool_has_title_annotations_and_tier(mcp_app):
    for tool in await mcp_app.list_tools():
        assert tool.title, tool.name
        assert tool.annotations is not None, tool.name
        assert tool.annotations.title == tool.title
        assert tool.meta and tool.meta[TIER_META_KEY] in {"T0", "T1", "T2", "T3"}
        assert tool.description and not tool.description.startswith(" ")
        assert "\n        " not in tool.description, f"{tool.name}: description not dedented"


async def test_tiers_agree_with_manifest_and_policy_registry(mcp_app):
    for tool in await mcp_app.list_tools():
        tier = tool.meta[TIER_META_KEY]
        assert MANIFEST_TOOLS[tool.name] == tier, tool.name
        if tool.name.startswith("ap_"):
            try:
                registered = get_tool_info(tool.name.removeprefix("ap_"))
            except KeyError:
                continue
            assert registered.tier.value == tier, tool.name


async def test_annotations_follow_documented_rules(mcp_app):
    for tool in await mcp_app.list_tools():
        ann = tool.annotations
        tier = tool.meta[TIER_META_KEY]
        if tier in ("T2", "T3"):
            assert ann.destructive_hint is True and ann.read_only_hint is False, tool.name
        if ann.read_only_hint:
            assert tier == "T0", tool.name
            assert ann.destructive_hint is False
        assert ann.open_world_hint is (tool.name == "ap_submit_payment_run"), tool.name


async def test_read_only_tools_do_not_write_audit_events(mcp_app, seeded_db):
    auth.set_actor_id("human:auditor")
    read_only = [t.name for t in await mcp_app.list_tools() if t.annotations.read_only_hint]
    args = {
        "investigate_exception": {"entry_id": "GL-2025-04-0001"},
        "ap_propose_invoice_coding": {"invoice_id": "INV-NOPE"},
    }

    def audit_count() -> int:
        cx = sqlite3.connect(seeded_db.db_path)
        try:
            return cx.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        finally:
            cx.close()

    before = audit_count()
    for name in read_only:
        await mcp_app.call_tool(name, args.get(name, {}))
    assert audit_count() == before


async def test_every_input_property_is_described(mcp_app):
    for tool in await mcp_app.list_tools():
        for prop, schema in tool.input_schema.get("properties", {}).items():
            assert schema.get("description"), f"{tool.name}.{prop} has no description"


async def test_enumerated_parameters_advertise_their_values(mcp_app):
    tools = {t.name: t for t in await mcp_app.list_tools()}
    mt = tools["propose_match"].input_schema["properties"]["match_type"]
    assert mt["enum"] == ["exact_match", "fuzzy_match", "multi_to_one"]
    res = tools["resolve_escalation"].input_schema["properties"]["resolution"]
    assert set(res["enum"]) == {"RESOLVED_CONFIRM", "RESOLVED_REJECT", "WITHDRAWN"}


async def test_no_tool_accepts_an_actor_identity(mcp_app):
    for tool in await mcp_app.list_tools():
        assert "actor_id" not in tool.input_schema.get("properties", {}), tool.name


# --- Errors --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("investigate_exception", {"entry_id": "GL-NOPE"}, "not_found"),
        (
            "propose_match",
            {
                "gl_entry_id": "GL-2025-04-0001",
                "sl_entry_ids": ["SL-2025-04-0001"],
                "match_type": "telepathy",
            },
            "invalid_argument",
        ),
        ("resolve_escalation", {"escalation_id": "x", "resolution": "MAYBE"}, "invalid_argument"),
        ("ap_submit_payment_run", {"payment_run_id": "nope", "rationale": "r"}, "not_found"),
    ],
)
async def test_tool_errors_are_is_error_results(mcp_app, tool, args, code):
    auth.set_actor_id("human:alice")
    result = await mcp_app.call_tool(tool, args)
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    assert result.structured_content["error_code"] == code
    assert result.structured_content["error"]
    # Text content mirrors the structured payload for clients without structured output.
    assert json.loads(result.content[0].text) == result.structured_content


async def test_policy_refusal_is_a_normal_result_not_an_error(mcp_app):
    """The gate's answer is the designed outcome; it must not be flagged isError."""
    auth.set_actor_id("llm:sess-1")
    out = await mcp_app.call_tool(
        "propose_match",
        {
            "gl_entry_id": "GL-2025-04-0001",
            "sl_entry_ids": ["SL-2025-04-0001"],
            "match_type": "exact_match",
            "rationale": "same ref and amount",
        },
    )
    assert isinstance(out, CallToolResult)
    assert not out.is_error
    structured = out.structured_content
    assert structured["requires_human_approval"] is True


# --- Server, prompts, resources ------------------------------------------------


async def test_server_reports_its_own_version_and_instructions(mcp_app):
    assert mcp_app.version == __version__
    assert "requires_human_approval" in mcp_app.instructions
    assert TIER_META_KEY in mcp_app.instructions


async def test_prompts_are_listed_and_render(mcp_app):
    prompts = {p.name: p for p in await mcp_app.list_prompts()}
    assert set(prompts) == {
        "close_reconciliation",
        "investigate_entry",
        "review_escalations",
        "ap_invoice_review",
    }
    for p in prompts.values():
        assert p.title and p.description
    rendered = await mcp_app.get_prompt("investigate_entry", {"entry_id": "GL-2025-04-0007"})
    text = rendered.messages[0].content.text
    assert "GL-2025-04-0007" in text and "rule_text" in text
    tool_names = set(TOOLS)
    for name in prompts:
        args = {"entry_id": "E", "invoice_id": "I"}
        needed = {a.name for a in (prompts[name].arguments or []) if a.required}
        body = (await mcp_app.get_prompt(name, {k: args[k] for k in needed})).messages[0]
        mentioned = {t for t in tool_names if t in body.content.text}
        assert mentioned, f"prompt {name} references no tools"


async def test_static_resources_are_json(mcp_app):
    auth.set_actor_id("human:auditor")
    for res in await mcp_app.list_resources():
        assert res.mime_type == "application/json", res.uri
        contents = list(await mcp_app.read_resource(str(res.uri)))
        json.loads(contents[0].content)
    for tmpl in await mcp_app.list_resource_templates():
        assert tmpl.mime_type == "application/json", tmpl.uri_template
    for item in [*await mcp_app.list_resources(), *await mcp_app.list_resource_templates()]:
        assert item.description and "\n        " not in item.description


async def test_match_lists_are_pageable(mcp_app, service):
    """next_offset must be followable (found by running Claude Code against the server)."""
    from closegate_engine.domain.models import Actor, ActorKind

    service.run_recon_pass(Actor(id="engine:test", kind=ActorKind.ENGINE, display_name="e"))
    first = json.loads(
        list(await mcp_app.read_resource("recon://matches/PROPOSED_MATCH"))[0].content
    )
    assert first["total"] > first["limit"], "seed should produce more than one page"
    seen = {m["id"] for m in first["items"]}
    offset = first["next_offset"]
    while offset is not None:
        page = json.loads(
            list(await mcp_app.read_resource(f"recon://matches/PROPOSED_MATCH/{offset}"))[0].content
        )
        assert page["offset"] == offset
        seen |= {m["id"] for m in page["items"]}
        offset = page["next_offset"]
    assert len(seen) == first["total"]


# --- Bootstrap -----------------------------------------------------------------


def test_packaged_demo_seed_matches_repo_seed():
    repo_seed = REPO_ROOT / "seed"
    names = sorted(p.name for p in repo_seed.glob("*.json"))
    assert names == sorted(p.name for p in DEMO_SEED_DIR.glob("*.json"))
    match, mismatch, errors = filecmp.cmpfiles(repo_seed, DEMO_SEED_DIR, names, shallow=False)
    assert not mismatch and not errors, "run: cp seed/*.json " + str(DEMO_SEED_DIR)


def test_settings_fall_back_to_packaged_seed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLOSEGATE_SEED_DIR", raising=False)
    assert EngineSettings().seed_dir == DEMO_SEED_DIR
    # An explicit seed dir always wins, even if it is missing.
    assert EngineSettings(seed_dir=tmp_path / "mine").seed_dir == tmp_path / "mine"


def test_ensure_database_seeds_once_and_never_touches_existing(tmp_path):
    settings = EngineSettings(db_path=tmp_path / "recon.db", seed_dir=DEMO_SEED_DIR)
    assert ensure_database(settings) is True
    cx = sqlite3.connect(settings.db_path)
    n = cx.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    proposed = cx.execute("SELECT COUNT(*) FROM matches WHERE state = 'PROPOSED_MATCH'").fetchone()[
        0
    ]
    cx.close()
    assert n > 0
    # The first recon pass ran, so an LLM client has proposals to work on.
    assert proposed > 0
    assert ensure_database(settings) is False
    off = EngineSettings(db_path=tmp_path / "other.db", mcp_auto_seed=False)
    assert ensure_database(off) is False and not off.db_path.exists()


# --- HTTP transport auth ----------------------------------------------------------

_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "X-Actor-Id": "human:alice",
}


def _http_client(settings: EngineSettings):
    from starlette.testclient import TestClient

    return TestClient(build_http_app(settings), base_url="http://127.0.0.1:8001")


def test_http_bearer_token_required_when_configured(seeded_db):
    settings = seeded_db.model_copy(update={"mcp_auth_token": SecretStr("s3cret")})
    with _http_client(settings) as client:
        assert client.get("/healthz").status_code == 200
        denied = client.post("/mcp", json=_INIT, headers=_HEADERS)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"].startswith("Bearer")
        wrong = client.post("/mcp", json=_INIT, headers={**_HEADERS, "Authorization": "Bearer x"})
        assert wrong.status_code == 401
        ok = client.post("/mcp", json=_INIT, headers={**_HEADERS, "Authorization": "Bearer s3cret"})
        assert ok.status_code == 200
        assert "closegate-engine" in ok.text


def test_http_without_token_keeps_historical_behaviour(seeded_db):
    with _http_client(seeded_db) as client:
        assert client.post("/mcp", json=_INIT, headers=_HEADERS).status_code == 200


# --- Real stdio launch -----------------------------------------------------------


async def test_stdio_server_launches_from_an_empty_directory(tmp_path):
    """What `claude mcp add` / Claude Desktop do: spawn the CLI over stdio.

    Runs from an empty working directory with no ./seed, so it also proves the
    packaged demo seed and first-run database bootstrap work, and that nothing
    but JSON-RPC is written to stdout.
    """
    from mcp.client.stdio import stdio_client

    from mcp import ClientSession, StdioServerParameters

    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOSEGATE_")} | {
        "CLOSEGATE_ACTOR_ID": "llm:stdio-test",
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
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.server_info.name == "closegate-engine"
        assert init.server_info.version == __version__
        tools = await session.list_tools()
        assert len(tools.tools) == len(TOOLS)
        prompts = await session.list_prompts()
        assert len(prompts.prompts) == 4
        summary = await session.call_tool("generate_close_summary", {})
        assert summary.is_error is False
        assert "Close-ready summary" in summary.structured_content["narrative"]
        missing = await session.call_tool("investigate_exception", {"entry_id": "nope"})
        assert missing.is_error is True
        assert missing.structured_content["error_code"] == "not_found"
