"""Scripted Pydantic AI calls. Only the last test starts a loopback gate."""

import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
pytest.importorskip("pydantic_ai")
from closegate_engine.toolgate import ToolDecision, ToolGateClient, ToolGateError
from closegate_engine.toolgate_pydantic_ai import ClosegateToolGateToolset
from pydantic import BaseModel
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, FunctionToolset
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

URL = "http://127.0.0.1:1"
ACTOR = "llm:script"
PREFIX = "mcp__ledger__"
ARGS = {
    "lines": [
        {"account": "2010", "debit": 25000, "credit": 0},
        {"account": "1010", "debit": 0, "credit": 25000},
    ]
}


def scripted(runs, url=URL, name="post_journal", tools=None):
    def post_journal(lines: list[dict]) -> str:
        runs.append(lines)
        return "posted"

    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    def respond(messages, info):
        for part in messages[-1].parts:
            if isinstance(part, ToolReturnPart):
                return ModelResponse(parts=[TextPart(part.content)])
        args = ARGS if name == "post_journal" else {"amount": 10}
        return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id="call_1")])

    wrapped = ClosegateToolGateToolset(
        FunctionToolset([post_journal, create_payment]),
        gate_url=url,
        actor_id=ACTOR,
        name_prefix=PREFIX,
        tools=tools,
    )
    return Agent(
        FunctionModel(respond), toolsets=[wrapped], output_type=[str, DeferredToolRequests]
    )


def decision(kind):
    return ToolDecision(
        kind, "reason", "check amount", "policy.yml", audit_id=42, request_id="req1"
    )


def resume(agent, first):
    return agent.run_sync(
        message_history=first.all_messages(),
        deferred_tool_results=DeferredToolResults(approvals={"call_1": True}),
    )


def test_allow():
    runs = []
    caller = threading.get_ident()

    def allow(client, name, args, **kwargs):
        assert threading.get_ident() != caller
        assert client.actor_id == ACTOR
        assert name == PREFIX + "post_journal"
        assert args == ARGS
        assert kwargs["tool_use_id"] == "call_1"
        assert kwargs["harness"] == "pydantic-ai"
        assert kwargs["session_id"]
        return decision("allow")

    with patch.object(ToolGateClient, "decide", allow):
        assert scripted(runs, tools=re.compile("^post_")).run_sync("test").output == "posted"
    assert runs == [ARGS["lines"]]


def test_typed_arguments():
    class Entry(BaseModel):
        amount: int

    args = {"day": "2026-12-28", "entry": {"amount": 10}}
    runs = []

    def record(day: date, entry: Entry) -> str:
        runs.append((day, entry))
        return "recorded"

    def respond(messages, info):
        if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart("record", args)])

    wrapped = ClosegateToolGateToolset(FunctionToolset([record]), gate_url=URL, actor_id=ACTOR)
    with patch.object(ToolGateClient, "decide", return_value=decision("allow")) as check:
        Agent(FunctionModel(respond), toolsets=[wrapped]).run_sync("test")
    assert check.call_args.args[1] == args
    assert runs == [(date(2026, 12, 28), Entry(amount=10))]


def test_deny():
    runs = []
    with patch.object(ToolGateClient, "decide", return_value=decision("deny")):
        out = scripted(runs, name="create_payment").run_sync("test").output
    assert all(x in out for x in ["check amount", "policy.yml", "42"])
    assert not runs


def test_defer_and_recheck():
    runs = []
    agent = scripted(runs)
    pending = decision("requires_human_approval")
    with patch.object(
        ToolGateClient, "decide", side_effect=[pending, pending, decision("allow")]
    ) as gate:
        first = agent.run_sync("test")
        assert isinstance(first.output, DeferredToolRequests)
        assert [a.tool_call_id for a in first.output.approvals] == ["call_1"]
        meta = first.output.metadata["call_1"]
        assert meta["request_id"] == "req1"
        assert "toolgate approve req1" in meta["approve_command"]
        assert meta["audit_id"] == 42
        assert not runs
        assert meta["approve_command"] in resume(agent, first).output
        assert not runs
        assert resume(agent, first).output == "posted"
        assert gate.call_count == 3
    assert runs == [ARGS["lines"]]


@pytest.mark.parametrize(
    "outcome",
    [ToolGateError("offline"), TimeoutError(), IncompleteRead(b"short"), decision("unexpected")],
)
def test_unreachable(outcome):
    runs = []
    with patch.object(ToolGateClient, "decide", side_effect=[outcome]):
        out = scripted(runs).run_sync("test").output
    assert "could not be reached" in out and "denied" not in out.lower()
    assert not runs


def test_unselected():
    runs = []
    with patch.object(ToolGateClient, "decide") as gate:
        assert (
            scripted(runs, name="create_payment", tools={"post_journal"}).run_sync("test").output
            == "created"
        )
        gate.assert_not_called()
    assert runs == [10]


@pytest.mark.parametrize("actor", ["llm:", "human:controller", "script"])
def test_actor(actor):
    with pytest.raises(ValueError, match="llm:"):
        ClosegateToolGateToolset(FunctionToolset(), gate_url=URL, actor_id=actor)


@pytest.fixture
def local_gate(tmp_path):
    db = tmp_path / "gate.db"
    rules = Path(__file__).resolve().parents[1] / "examples/harness-hook/tool-gate.yaml"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOSEGATE_")}
    env.update(CLOSEGATE_DB_PATH=str(db), CLOSEGATE_TOOL_GATE_MAP=str(rules))
    cli = [sys.executable, "-c", "from closegate_engine.cli import app; app()"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [*cli, "mcp", "serve", "--transport", "http", "--port", str(port)], env=env
    )
    try:
        for _ in range(100):
            assert proc.poll() is None
            try:
                with urllib.request.urlopen(url + "/healthz", timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("Loopback gate did not start")
        yield url, db, cli, env
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def test_one_use_approval(local_gate):
    url, db, cli, env = local_gate
    runs = []
    agent = scripted(runs, url)
    first = agent.run_sync("test")
    request = first.output.metadata["call_1"]["request_id"]
    assert not runs
    subprocess.run(
        [*cli, "toolgate", "approve", request, "--rationale", "Checked synthetic journal"],
        env={**env, "CLOSEGATE_ACTOR_ID": "human:controller"},
        check=True,
        timeout=30,
    )
    assert resume(agent, first).output == "posted"
    replay = agent.run_sync("test")
    assert isinstance(replay.output, DeferredToolRequests)
    assert replay.output.metadata["call_1"]["request_id"] != request
    assert runs == [ARGS["lines"]]
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='TOOL_CALL_ALLOWED' AND actor_id=?",
            (ACTOR,),
        ).fetchone() == (1,)
