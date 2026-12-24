"""Keyless smoke test for the CrewAI example.

Runs the real crew (``Crew.kickoff``) with tools from ``MCPServerAdapter``
connected to the real closegate stdio server, and the example's
``before_tool_call`` hook registered. Only the LLM is replaced, by a
scripted ``BaseLLM`` that writes ReAct-format tool calls.

Script: summary (T0, runs) -> confirm_match (T2, blocked by the hook) ->
confirm_match again (T2, approved by the hook, refused by closegate) ->
final answer.

Then ``ClosegateToolGate`` (``closegate_crewai_gate.py``) gates the crew's own
``@tool`` functions through a real gate on 127.0.0.1 (``closegate-engine mcp
serve --transport http`` with ``examples/harness-hook/tool-gate.yaml``): allow,
human approval, approve and retry once, deny, a tool outside ``tools``, and the
gate stopped.

Run::

    uv run --project examples/crewai python examples/crewai/smoke_test.py
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

from crewai import Agent, Crew, Task  # noqa: E402
from crewai.llms.base_llm import BaseLLM  # noqa: E402
from crewai.tools import tool  # noqa: E402
from crewai_tools import MCPServerAdapter  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "_shared"))

import agent  # noqa: E402
from closegate_crewai_gate import BLOCKED_PREFIX, ClosegateToolGate  # noqa: E402
from closegate_local import REPO_ROOT, find_forced_human_match, prepare_demo_db  # noqa: E402


class ScriptedLLM(BaseLLM):
    """Stands in for the model: one pre-written ReAct step per call."""

    script: list[str]
    prompts: list[Any] = []

    def call(
        self,
        messages,
        tools=None,
        callbacks=None,
        available_functions=None,
        from_task=None,
        from_agent=None,
        response_model=None,
    ):
        self.prompts.append(messages)
        return self.script.pop(0)


def react(tool: str, args: dict) -> str:
    return f"Thought: I should call {tool}.\nAction: {tool}\nAction Input: {json.dumps(args)}"


def mcp_checks() -> None:
    with tempfile.TemporaryDirectory(prefix="closegate-smoke-crewai-") as tmp:
        db_path = prepare_demo_db(Path(tmp) / "recon.db")
        forced = find_forced_human_match(db_path)
        confirm_args = {"match_id": forced["id"], "rationale": "amounts agree"}

        decisions: list[str] = []

        def approver(context) -> bool:
            # Deny the first gated call, approve the second.
            decisions.append(context.tool_name)
            return len(decisions) > 1

        agent.APPROVER = approver

        with MCPServerAdapter(
            agent.server_params(db_path), *agent.EXPOSED_TOOLS, connect_timeout=60
        ) as tools:
            names = {t.name for t in tools}
            assert names == set(agent.EXPOSED_TOOLS), names ^ set(agent.EXPOSED_TOOLS)
            print(f"[ok] MCPServerAdapter loaded {len(names)} filtered closegate tools")

            llm = ScriptedLLM(
                model="scripted",
                script=[
                    react("generate_close_summary", {}),
                    react("confirm_match", confirm_args),
                    react("confirm_match", confirm_args),
                    "Thought: I now know the final answer\n"
                    "Final Answer: closegate refused; escalating to human:controller.",
                ],
            )
            result = agent.build_crew(tools, llm=llm).kickoff()

        assert decisions == ["confirm_match", "confirm_match"], decisions
        print("[ok] before_tool_call hook gated confirm_match (blocked once, approved once)")
        assert "escalating" in result.raw

        # The tool observations are fed back to the model in its next prompt.
        transcript = json.dumps(llm.prompts[-1])
        assert "Close-ready summary" in transcript, "summary observation missing"
        print("[ok] generate_close_summary observation reached the agent")
        assert "ACCOUNT_FORCED_HUMAN" in transcript, "closegate envelope missing"
        assert "always require human review" in transcript
        print(
            f"[ok] approved confirm_match refused by closegate as {agent.ACTOR_ID}: "
            "ACCOUNT_FORCED_HUMAN (verbatim rule_text in observation)"
        )


# -- ClosegateToolGate: the crew's own tools ----------------------------------

GATE_MAP = REPO_ROOT / "examples" / "harness-hook" / "tool-gate.yaml"
SMALL = {
    "lines": [
        {"account": "6100", "debit": 420.0, "credit": 0},
        {"account": "1010", "debit": 0, "credit": 420.0},
    ],
    "memo": "Office supplies, April",
}
LARGE = {
    "lines": [
        {"account": "2010", "debit": 25000.0, "credit": 0},
        {"account": "1010", "debit": 0, "credit": 25000.0},
    ],
    "memo": "Settle Acme Corp invoice INV-7781",
}
RAN: list[str] = []


@tool("post_journal")
def post_journal(lines: list[dict], memo: str) -> str:
    """Post a balanced journal entry to the ledger."""
    RAN.append(memo)
    return f"posted journal: {memo}"


@tool("delete_journal")
def delete_journal(journal_id: str) -> str:
    """Delete a journal entry."""
    RAN.append(f"delete {journal_id}")
    return f"deleted {journal_id}"


@tool("void_journal")
def void_journal(journal_id: str) -> str:
    """Void a journal entry (not routed through the gate in this test)."""
    RAN.append(f"void {journal_id}")
    return f"voided {journal_id}"


def run_one(tool_name: str, args: dict) -> str:
    """One crew run with one tool call; returns the transcript the model saw last."""
    llm = ScriptedLLM(
        model="scripted",
        script=[
            react(tool_name, args),
            "Thought: I now know the final answer\nFinal Answer: done.",
        ],
    )
    bookkeeper = Agent(
        role="Bookkeeper",
        goal="Post the journals you are asked to post.",
        backstory="You keep the ledger and report closegate's answers verbatim.",
        tools=[post_journal, delete_journal, void_journal],
        llm=llm,
        verbose=False,
    )
    task = Task(description="Do the ledger work.", expected_output="done", agent=bookkeeper)
    Crew(agents=[bookkeeper], tasks=[task]).kickoff()
    return json.dumps(llm.prompts[-1])


def engine(*args: str, db_path: Path, actor: str | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "CLOSEGATE_ACTOR_ID")}
    env["CLOSEGATE_DB_PATH"] = str(db_path)
    if actor:
        env["CLOSEGATE_ACTOR_ID"] = actor
    cmd = ["uv", "run", "--quiet", "--directory", str(REPO_ROOT), "closegate-engine", *args]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=True).stdout


def start_gate(db_path: Path, log) -> tuple[subprocess.Popen, str]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "CLOSEGATE_ACTOR_ID")}
    env.update(CLOSEGATE_DB_PATH=str(db_path), CLOSEGATE_TOOL_GATE_MAP=str(GATE_MAP))
    cmd = ["uv", "run", "--quiet", "--directory", str(REPO_ROOT), "closegate-engine"]
    cmd += ["mcp", "serve", "--transport", "http", "--port", str(port)]
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=log, start_new_session=True)
    url = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(url + "/healthz", timeout=1).close()
            return proc, url
        except OSError:
            time.sleep(0.5)
    os.killpg(proc.pid, signal.SIGTERM)
    raise RuntimeError("the gate did not come up")


def tool_call_rows(db_path: Path) -> list[tuple[int, str, str]]:
    cx = sqlite3.connect(db_path)
    try:
        return cx.execute(
            "SELECT id, event_type, json_extract(payload_json, '$.tool_name') FROM audit_events "
            "WHERE event_type LIKE 'TOOL_CALL_%' ORDER BY id"
        ).fetchall()
    finally:
        cx.close()


def gate_checks() -> None:
    with tempfile.TemporaryDirectory(prefix="closegate-smoke-crewai-gate-") as tmp:
        db_path = Path(tmp) / "recon.db"
        with open(Path(tmp) / "gate.log", "wb") as log:
            proc, url = start_gate(db_path, log)
            gate = ClosegateToolGate(
                gate_url=url,
                actor_id="llm:crewai-agent",
                timeout=5,
                tools=["post_journal", "delete_journal"],
                name_prefix="mcp__ledger__",
            )
            gate.register()
            try:
                gate_cases(proc, db_path)
            finally:
                gate.unregister()
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait()


def gate_cases(proc: subprocess.Popen, db_path: Path) -> None:
    # 1. allow
    seen = run_one("post_journal", SMALL)
    assert RAN == [SMALL["memo"]], RAN
    assert "posted journal: Office supplies" in seen
    assert tool_call_rows(db_path)[-1][1:] == ("TOOL_CALL_ALLOWED", "mcp__ledger__post_journal")
    print("[ok] small journal allowed by the gate and run (TOOL_CALL_ALLOWED)")

    # 2. human approval needed
    seen = run_one("post_journal", LARGE)
    assert RAN == [SMALL["memo"]], RAN
    assert BLOCKED_PREFIX not in seen, "CrewAI's fixed blocked text reached the agent"
    rid = re.search(r"Request (tcr_[0-9a-f]+)", seen)
    assert rid, seen[-2000:]
    rid = rid.group(1)
    assert f"toolgate approve {rid}" in seen
    pending = json.loads(engine("toolgate", "pending", "--json", db_path=db_path))
    assert rid in {r["request_id"] for r in pending}, pending
    print(f"[ok] large journal held for a human; observation names {rid}")

    # 3. a human approves; the identical call runs once, then is held again
    engine(
        "toolgate", "approve", rid, "--rationale", "Matches INV-7781",
        db_path=db_path, actor="human:controller",
    )  # fmt: skip
    run_one("post_journal", LARGE)
    assert RAN == [SMALL["memo"], LARGE["memo"]], RAN
    seen = run_one("post_journal", LARGE)
    assert RAN == [SMALL["memo"], LARGE["memo"]], RAN
    assert "requires human approval" in seen
    print("[ok] approved journal ran once; the third identical call was held again")

    # deny
    seen = run_one("delete_journal", {"journal_id": "J-1"})
    assert not any(r.startswith("delete") for r in RAN), RAN
    row = tool_call_rows(db_path)[-1]
    assert row[1:] == ("TOOL_CALL_DENIED", "mcp__ledger__delete_journal"), row
    assert "closegate denied delete_journal" in seen and f"audit row {row[0]}" in seen
    assert BLOCKED_PREFIX not in seen
    print(f"[ok] delete_journal denied; observation cites the rule and audit row {row[0]}")

    # 5. a tool outside `tools` never reaches the gate (the map would deny it)
    before = tool_call_rows(db_path)
    run_one("void_journal", {"journal_id": "J-2"})
    assert RAN[-1] == "void J-2", RAN
    assert tool_call_rows(db_path) == before
    print("[ok] void_journal (outside tools) ran without contacting the gate")

    # 4. gate down: fail closed, with a message distinct from a policy denial
    os.killpg(proc.pid, signal.SIGTERM)
    proc.wait()
    ran_before = list(RAN)
    seen = run_one("post_journal", SMALL)
    assert RAN == ran_before, RAN
    assert "could not be reached" in seen and "not a policy decision" in seen
    assert "closegate denied" not in seen
    print("[ok] gate stopped: post_journal blocked, observation says the gate was unreachable")


def main() -> int:
    mcp_checks()
    gate_checks()
    print("PASS crewai")
    return 0


if __name__ == "__main__":
    sys.exit(main())
