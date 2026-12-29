"""Keyless smoke test for the LangGraph template.

Runs the template's real graph (``create_agent`` + ``HumanInTheLoopMiddleware``
+ ``InMemorySaver``) against the real closegate stdio server loaded through
``langchain-mcp-adapters``. Only the chat model is replaced, by a scripted
fake that emits fixed tool calls, so no API key is needed.

Also gate two agent-owned tools against a local HTTP server and a fresh database.

Run::

    uv run --project templates/langgraph-recon python templates/langgraph-recon/smoke_test.py
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from unittest.mock import patch

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import main  # noqa: E402
from closegate_local import (  # noqa: E402
    CORE_TOOLS,
    REPO_ROOT,
    find_forced_human_match,
    prepare_demo_db,
    server_env,
)
from tool_gate import ClosegateToolGateMiddleware  # noqa: E402


class ScriptedChatModel(GenericFakeChatModel):
    """GenericFakeChatModel that accepts bind_tools (the tools are ignored)."""

    def bind_tools(self, tools, **kwargs):
        return self


def tool_json(msg: ToolMessage) -> dict:
    content = msg.content
    if isinstance(content, list):  # list of content blocks
        content = "".join(b["text"] for b in content if b.get("type") == "text")
    return json.loads(content)


GATE_EXAMPLE = REPO_ROOT / "examples" / "harness-hook"
ENGINE = ["uv", "run", "--frozen", "--directory", str(REPO_ROOT), "closegate-engine"]


@contextmanager
def running_gate(env: dict[str, str]):
    """Run the real HTTP gate on loopback, including its uv launcher in cleanup."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cmd = [
        *ENGINE,
        "mcp",
        "serve",
        "--transport",
        "http",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    proc = subprocess.Popen(cmd, env=env, start_new_session=os.name != "nt")
    try:
        for _ in range(60):
            if proc.poll() is not None:
                raise RuntimeError(f"Gate exited during startup ({proc.returncode})")
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as client:
                    client.request("GET", "/healthz")
                    if client.getresponse().status == 200:
                        break
            except (OSError, HTTPException):
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("Timed out waiting for the local gate")
        yield f"http://127.0.0.1:{port}"
    finally:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], check=True)
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)


def check_gate_configuration() -> None:
    """Check configuration at construction time without connecting to any host."""
    actor = "llm:langgraph-demo"
    url = "http://localhost:8001"
    for timeout in (None, 0, -1):
        try:
            ClosegateToolGateMiddleware(gate_url=url, actor_id=actor, timeout=timeout)
        except ValueError as exc:
            assert "timeout" in str(exc), exc
        else:
            raise AssertionError(f"Accepted invalid timeout {timeout!r}")

    for host in ("localhost", "127.0.0.1", "127.42.0.7", "[::1]"):
        ClosegateToolGateMiddleware(gate_url=f"http://{host}:8001", actor_id=actor, token="demo")
    ClosegateToolGateMiddleware(gate_url="https://gate.example", actor_id=actor, token="demo")
    ClosegateToolGateMiddleware(gate_url="http://gate.example", actor_id=actor)
    for host in ("gate.example", "127.0.0.1.example", "192.0.2.1", "[::2]"):
        try:
            ClosegateToolGateMiddleware(gate_url=f"http://{host}", actor_id=actor, token="demo")
        except ValueError as exc:
            assert "HTTPS" in str(exc) and "loopback" in str(exc), exc
        else:
            raise AssertionError(f"Accepted a token over plain HTTP to {host}")

    prefix = "mcp__ledger__"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for tools in (["post_journal"], "^post_.*", None):
            ClosegateToolGateMiddleware(
                gate_url=url, actor_id=actor, tools=tools, name_prefix=prefix
            )
        assert not caught, caught
        ClosegateToolGateMiddleware(
            gate_url=url, actor_id=actor, tools=["mcp__ledger__post_journal"], name_prefix=prefix
        )
        (warning,) = caught
        assert "name_prefix" in str(warning.message), warning.message
    print("[ok] Timeout, loopback token rules and tool prefix warnings")


async def check_tool_gate(db: Path) -> None:
    """Run two agent-owned tools with the same gate map as the harness hook."""
    executed = []

    @tool
    def post_journal(lines: list[dict], memo: str) -> str:
        """Record a journal in the fake ledger."""
        executed.append({"lines": lines, "memo": memo})
        return "Journal posted"

    @tool
    def local_status() -> str:
        """Check the local demo without accessing the ledger."""
        return "Ready"

    def journal(size: str) -> dict:
        path = GATE_EXAMPLE / "payloads" / f"journal-{size}.json"
        return json.loads(path.read_text(encoding="utf-8"))["tool_input"]

    async def invoke(
        name: str, args: dict, *, sync: bool = False, expected_status: str = "success"
    ) -> str:
        call = {"id": "call-1", "name": name, "args": args}
        model = ScriptedChatModel(
            messages=iter([AIMessage("", tool_calls=[call]), AIMessage("Done")])
        )
        agent = create_agent(model, tools=[post_journal, local_status], middleware=[gate])
        inputs = {"messages": [("user", "Run the demo tool")]}
        if sync:
            result = await asyncio.to_thread(agent.invoke, inputs)
        else:
            result = await agent.ainvoke(inputs)
        (reply,) = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert reply.tool_call_id == call["id"]
        assert reply.status == expected_status, reply
        return str(reply.content)

    small, large = journal("small"), journal("large")
    actor = "llm:langgraph-demo"
    env = server_env(actor, db)
    env["CLOSEGATE_TOOL_GATE_MAP"] = str(GATE_EXAMPLE / "tool-gate.yaml")
    env["CLOSEGATE_MCP_AUTH_TOKEN"] = secrets.token_hex(16)

    def pending_id() -> str:
        (pending,) = json.loads(
            subprocess.check_output([*ENGINE, "toolgate", "pending", "--json"], env=env)
        )
        return pending["request_id"]

    def middleware(url: str, token: str) -> ClosegateToolGateMiddleware:
        return ClosegateToolGateMiddleware(
            gate_url=url,
            actor_id=actor,
            token=token,
            tools=["post_journal"],
            name_prefix="mcp__ledger__",
        )

    with running_gate(env) as url:
        # Observe the real response without replacing the gate's authentication check.
        statuses = []

        class RecordingConnection(HTTPConnection):
            def getresponse(self):
                response = super().getresponse()
                statuses.append(response.status)
                return response

        gate = middleware(url, "wrong-token")
        with patch("tool_gate.HTTPConnection", RecordingConnection):
            rejected = await invoke("post_journal", small, expected_status="error")
        assert statuses == [401], statuses
        assert "HTTP 401" in rejected, rejected
        assert "unauthorized" not in rejected and "missing or invalid bearer token" not in rejected
        assert "wrong-token" not in rejected
        assert not executed, executed
        print("[ok] Wrong token returned HTTP 401 and blocked the journal")

        # The example map denies ledger tools other than those it explicitly allows.
        gate = ClosegateToolGateMiddleware(
            gate_url=url,
            actor_id=actor,
            token=env["CLOSEGATE_MCP_AUTH_TOKEN"],
            name_prefix="mcp__ledger__",
        )
        denied = await invoke("local_status", {}, expected_status="error")
        assert "effect: deny" in denied and "audit row" in denied, denied
        print("[ok] Policy denial returned an error with the rule and audit row")

        gate = middleware(url, env["CLOSEGATE_MCP_AUTH_TOKEN"])
        assert await invoke("post_journal", small) == "Journal posted"
        assert executed == [small]
        with closing(sqlite3.connect(db)) as cx:
            kind, payload = cx.execute(
                "SELECT event_type, payload_json FROM audit_events WHERE actor_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (actor,),
            ).fetchone()
        assert kind == "TOOL_CALL_ALLOWED", kind
        audit = json.loads(payload)
        assert audit["tool_name"] == "mcp__ledger__post_journal", audit
        assert audit["harness"] == "langchain", audit
        print("[ok] Small journal ran and was audited as TOOL_CALL_ALLOWED")

        held = await invoke("post_journal", large, expected_status="error")
        assert executed == [small]
        assert "waiting for approval" in held, held
        rid = pending_id()
        assert f"closegate-engine toolgate approve {rid}" in held, held
        print(f"[ok] Large journal held for approval ({rid})")

        # Only the test harness acts as the human, outside the agent.
        subprocess.run(
            [*ENGINE, "toolgate", "approve", rid, "--rationale", "Checked demo invoice INV-7781"],
            env={**env, "CLOSEGATE_ACTOR_ID": "human:controller"},
            check=True,
        )
        # Change only the memo while the original approval is still unused.
        changed = await invoke(
            "post_journal", {**large, "memo": "Different invoice"}, expected_status="error"
        )
        assert "waiting for approval" in changed, changed
        changed_id = pending_id()
        assert changed_id != rid
        assert f"closegate-engine toolgate approve {changed_id}" in changed, changed
        assert executed == [small]
        print("[ok] Changed arguments required a new approval and preserved the original")

        assert await invoke("post_journal", large) == "Journal posted"
        assert executed == [small, large]
        # Exercise wrap_tool_call through the synchronous agent API.
        again = await invoke("post_journal", large, sync=True, expected_status="error")
        assert "waiting for approval" in again and rid not in again, again
        assert executed == [small, large]
        print("[ok] Human approval released one call and the sync retry was held again")

    blocked = await invoke("post_journal", small, expected_status="error")
    assert "could not be reached" in blocked, blocked
    assert executed == [small, large]
    print("[ok] Protected tool blocked when gate is unavailable")

    with patch.object(gate, "_ask_gate") as ask:
        assert await invoke("local_status", {}) == "Ready"
        ask.assert_not_called()
    print("[ok] Unmatched tool ran without contacting the gate")


async def main_async() -> int:
    check_gate_configuration()
    with tempfile.TemporaryDirectory(prefix="closegate-smoke-langgraph-") as tmp:
        await check_tool_gate(Path(tmp) / "gate.db")

        db_path = prepare_demo_db(Path(tmp) / "recon.db")
        forced = find_forced_human_match(db_path)

        tools = await main.mcp_client(db_path).get_tools()
        names = {t.name for t in tools}
        assert CORE_TOOLS <= names, CORE_TOOLS - names
        print(f"[ok] langchain-mcp-adapters loaded {len(tools)} closegate tools")

        model = ScriptedChatModel(
            messages=iter(
                [
                    AIMessage(
                        "", tool_calls=[{"id": "c1", "name": "generate_close_summary", "args": {}}]
                    ),
                    AIMessage(
                        "",
                        tool_calls=[
                            {
                                "id": "c2",
                                "name": "confirm_match",
                                "args": {"match_id": forced["id"], "rationale": "amounts agree"},
                            }
                        ],
                    ),
                    AIMessage("closegate refused the confirm; escalating to human:controller."),
                ]
            )
        )
        agent = main.build_agent(model, tools)

        reviewed: list[str] = []

        def approve(request: dict) -> dict:
            # The human approves client-side; closegate's gate still decides.
            reviewed.append(request["name"])
            return {"type": "approve"}

        result = await main.run(agent, main.TASK, decide=approve)
        assert reviewed == ["confirm_match"], reviewed
        print("[ok] HumanInTheLoopMiddleware paused before confirm_match (T2) only")

        outputs = {
            m.tool_call_id: tool_json(m) for m in result["messages"] if isinstance(m, ToolMessage)
        }
        print(f"[ok] generate_close_summary: {outputs['c1']['narrative']}")

        envelope = outputs["c2"]
        assert envelope.get("requires_human_approval") is True, envelope
        pv = envelope["policy_violation"]
        assert pv["reason"] == "ACCOUNT_FORCED_HUMAN", pv
        print(f"[ok] approved call still refused by closegate as {main.ACTOR_ID}: {pv['reason']}")
        print(f"     rule_text: {pv['rule_text']}")
        print(f"     rule_source: {pv['rule_source']}")
    print("PASS langgraph-recon")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async()))
