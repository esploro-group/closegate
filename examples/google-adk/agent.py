"""Google ADK + closegate through McpToolset, gated by ``ClosegateAdkPlugin``.

One ``McpToolset`` points at the closegate server. The plugin sees every tool
call by name and arguments and asks closegate's tool-call gate
(``POST /gate/tool-call``) about it, using the map in ``tool-gate.yaml``:

* T0 tools (summary, investigation, audit query) are ``effect: read`` and run;
* T1/T2 tools (confirm/reject/flag/escalate/resolve) need sign-off, so ADK
  pauses with an ``adk_request_confirmation`` event that carries the gate's
  request id as ``approval_id``.

A human approves that id with ``closegate-engine toolgate approve``; the
confirmation then resumes the call, and the gate checks it again before it
runs. closegate's own policy still applies inside the tool under the agent's
identity (``llm:adk-agent``) and answers refusals with a ``policy_violation``
envelope carrying verbatim ``rule_text``.

Run (needs GOOGLE_API_KEY, or Vertex AI credentials)::

    uv run --project examples/google-adk python examples/google-adk/agent.py

Set ``CLOSEGATE_AUTO_DENY=1`` to reject every held call without prompting.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from closegate_engine.toolgate_adk import ClosegateAdkPlugin
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.runners import InMemoryRunner
from google.adk.tools.mcp_tool import McpToolset, StdioConnectionParams
from google.genai import types

from mcp import StdioServerParameters

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_shared"))
from closegate_local import (  # noqa: E402
    TOOL_TIERS,
    prepare_demo_db,
    server_command,
    server_env,
)

ACTOR_ID = os.environ.get("CLOSEGATE_ACTOR_ID", "llm:adk-agent")
MODEL = os.environ.get("ADK_MODEL", "gemini-2.5-flash")
CONFIRMATION_CALL = "adk_request_confirmation"
GATE_MAP = Path(__file__).resolve().parent / "tool-gate.yaml"
TOOL_PREFIX = "mcp__closegate__"

TOOLS = sorted(set(TOOL_TIERS) - {"run_recon_pass"})  # the recon pass is engine-only

INSTRUCTION = """\
You are a finance operations agent working through the closegate tools.
closegate enforces policy server-side. When a tool returns policy_violation or
requires_human_approval, quote rule_text and rule_source verbatim, do not
retry, and escalate the match to human:controller with escalate_match.
"""

TASK = """\
1. Call generate_close_summary and report the counts by state.
2. Call query_audit with event_type="APPROVAL_REQUIRED" and limit=3, pick one
   match id from the results and call confirm_match with a one-line rationale.
3. Summarise what closegate allowed and refused in two sentences.
"""


def _connection(db_path: Path, actor_id: str) -> StdioConnectionParams:
    command, args = server_command()
    return StdioConnectionParams(
        server_params=StdioServerParameters(
            command=command, args=args, env=server_env(actor_id, db_path)
        ),
        timeout=60,  # `uv run` may sync the repo env on first launch
    )


def build_toolset(db_path: Path, *, actor_id: str = ACTOR_ID) -> McpToolset:
    return McpToolset(connection_params=_connection(db_path, actor_id), tool_filter=TOOLS)


def build_runner(toolset: McpToolset, gate_url: str, model=MODEL) -> InMemoryRunner:
    agent = LlmAgent(name="closegate_recon", model=model, instruction=INSTRUCTION, tools=[toolset])
    plugin = ClosegateAdkPlugin(gate_url=gate_url, actor_id=ACTOR_ID, name_prefix=TOOL_PREFIX)
    return InMemoryRunner(app=App(name="closegate_recon", root_agent=agent, plugins=[plugin]))


@contextmanager
def local_gate(db_path: Path) -> Iterator[str]:
    """Serve the tool-call gate on a free loopback port and yield its URL."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    command, args = server_command()
    proc = subprocess.Popen(
        [command, *args[:-1], "http", "--port", str(port)],  # args end with "--transport stdio"
        env={**server_env(ACTOR_ID, db_path), "CLOSEGATE_TOOL_GATE_MAP": str(GATE_MAP)},
    )
    try:
        for _ in range(120):
            if proc.poll() is not None:
                raise RuntimeError(f"The gate exited with code {proc.returncode}")
            try:
                with urllib.request.urlopen(f"{url}/healthz", timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("The gate did not start")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def approve(db_path: Path, approval_id: str, rationale: str) -> None:
    """Record a human's sign-off. A real reviewer runs this on the gate host as themselves."""
    command, args = server_command()
    engine = args[: args.index("closegate-engine") + 1]
    subprocess.run(
        [command, *engine, "toolgate", "approve", approval_id, "--rationale", rationale],
        env=server_env("human:controller", db_path),
        check=True,
        capture_output=True,
    )


def confirmation_requests(events) -> list[types.FunctionCall]:
    """The adk_request_confirmation calls ADK emitted in a batch of events."""
    return [
        fc for e in events for fc in (e.get_function_calls() or []) if fc.name == CONFIRMATION_CALL
    ]


def approval_id(call: types.FunctionCall) -> str:
    return call.args["toolConfirmation"]["payload"]["approval_id"]


def confirmation_reply(call: types.FunctionCall, confirmed: bool) -> types.Content:
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=call.id,
                    name=CONFIRMATION_CALL,
                    response={
                        "confirmed": confirmed,
                        "payload": {"approval_id": approval_id(call)},
                    },
                )
            )
        ],
    )


def ask_human(call: types.FunctionCall, db_path: Path) -> bool:
    """Ask at the terminal. Here the person typing is the reviewer, so a yes signs off."""
    original = call.args["originalFunctionCall"]
    if os.environ.get("CLOSEGATE_AUTO_DENY") == "1" or not sys.stdin.isatty():
        return False
    print(f"\n[approval] {original.get('name')} {original.get('args')}")
    print(f"[approval] {call.args['toolConfirmation']['hint']}")
    if input("[approval] approve? [y/N] ").strip().lower() not in {"y", "yes"}:
        return False
    approve(db_path, approval_id(call), "Approved at the terminal")
    return True


async def run(runner: InMemoryRunner, task: str, decide) -> list:
    """Run the task, answering confirmation requests until the agent finishes."""
    session = await runner.session_service.create_session(
        app_name=runner.app_name, user_id="operator"
    )
    message = types.Content(role="user", parts=[types.Part(text=task)])
    events: list = []
    while message is not None:
        batch = [
            e
            async for e in runner.run_async(
                user_id="operator", session_id=session.id, new_message=message
            )
        ]
        events.extend(batch)
        pending = confirmation_requests(batch)
        message = None
        if pending:
            # One reply per pause; ADK resumes the paused call on receipt.
            message = confirmation_reply(pending[0], decide(pending[0]))
    return events


async def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="closegate-adk-"))
    db_path = prepare_demo_db(workdir / "recon.db")
    print(f"[setup] db={db_path} actor={ACTOR_ID} model={MODEL}")

    toolset = build_toolset(db_path)
    with local_gate(db_path) as gate_url:
        try:
            events = await run(
                build_runner(toolset, gate_url), TASK, decide=lambda call: ask_human(call, db_path)
            )
            for event in events:
                if event.is_final_response() and event.content and event.content.parts:
                    print("".join(p.text or "" for p in event.content.parts))
        finally:
            await toolset.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
