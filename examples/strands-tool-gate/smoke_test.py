"""Offline smoke test for the Strands Agents tool-call gate example.

Starts the real closegate HTTP server on 127.0.0.1 against a temporary SQLite
database and ``examples/strands-tool-gate/tool-gate.yaml``, then drives a real
``strands.Agent`` with a scripted ``strands.models.Model`` (no LLM API key, no
AWS credentials, no external network traffic).

Covers all scenarios from #106:
1. Allowed call runs and records TOOL_CALL_ALLOWED in audit_events.
2. Material call is blocked with DENIED: and a request_id.
3. Out-of-band human approval lets the identical call run once, then blocks a
   third identical call.
4. wait_for_approval=True pauses (stop_reason == "interrupt"), resumes after
   out-of-band approval, and runs the tool.
3b. Approving create_payment(amount=100) does not authorize amount=10000.
3c. Two identical paused calls resumed concurrently after one approval: exactly
    one runs.
5. Stopped gate fails closed with a distinct gate_unreachable reason.
6. Unlisted tool (health_check) runs even when the gate is stopped.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Any

from strands import Agent, tool
from strands.models import Model

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))

from closegate_strands import ClosegateToolGate  # noqa: E402


class ScriptedModel(Model):
    """Deterministic Strands Model yielding scripted tool calls then a final answer."""

    def __init__(self, turns: list[list[tuple[str, dict[str, Any]]]]) -> None:
        self._turns = list(turns)
        self._config: dict[str, Any] = {"model_id": "scripted-offline"}
        self.tool_results: list[str] = []

    def update_config(self, **model_config: Any) -> None:
        self._config.update(model_config)

    def get_config(self) -> dict[str, Any]:
        return dict(self._config)

    def structured_output(
        self, output_model: Any, prompt: Any, system_prompt: str | None = None, **kwargs: Any
    ):  # type: ignore[override]
        raise NotImplementedError("structured_output is not used in smoke_test")

    async def stream(
        self,
        messages: Any,
        tool_specs: Any = None,
        system_prompt: Any = None,
        **kwargs: Any,
    ) -> AsyncIterable[dict[str, Any]]:
        for msg in reversed(messages):
            if msg.get("role") == "user":
                for block in msg.get("content", []):
                    if isinstance(block, dict) and "toolResult" in block:
                        for item in block["toolResult"].get("content", []):
                            if isinstance(item, dict) and "text" in item:
                                self.tool_results.append(item["text"])
                break

        yield {"messageStart": {"role": "assistant"}}
        if self._turns:
            calls = self._turns.pop(0)
            for idx, (name, args) in enumerate(calls):
                yield {
                    "contentBlockStart": {
                        "start": {"toolUse": {"toolUseId": f"tu-{idx}-{name}", "name": name}}
                    }
                }
                yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}}
                yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": "done"}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
        yield {
            "metadata": {
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }
        }


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/healthz", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"closegate HTTP server at {url} did not become ready in {timeout}s")


def _extract_request_id(text: str) -> str:
    match = re.search(r"Request\s+([0-9a-zA-Z_-]+)", text)
    if not match:
        raise AssertionError(f"Expected Request <id> in {text!r}")
    return match.group(1)


def _approve(uv_bin: str, env: dict[str, str], request_id: str) -> None:
    approve_env = {**env, "CLOSEGATE_ACTOR_ID": "human:controller"}
    subprocess.run(
        [
            uv_bin,
            "run",
            "--project",
            str(REPO_ROOT),
            "--frozen",
            "closegate-engine",
            "toolgate",
            "approve",
            request_id,
            "--rationale",
            "controller approved in smoke test",
        ],
        env=approve_env,
        check=True,
        capture_output=True,
        text=True,
    )


def main() -> None:
    uv_bin = os.environ.get("UV_BIN", "uv")
    executed: list[tuple[str, dict[str, Any]]] = []

    @tool
    def post_journal(account: str, amount: float, memo: str = "") -> str:
        """Post a journal entry."""
        executed.append(("post_journal", {"account": account, "amount": amount, "memo": memo}))
        return f"posted {amount} to {account}"

    @tool
    def create_payment(account: str, amount: float, payee: str = "") -> str:
        """Create a payment."""
        executed.append(("create_payment", {"account": account, "amount": amount, "payee": payee}))
        return f"paid {amount} from {account}"

    @tool
    def health_check() -> str:
        """Unlisted read-only health check."""
        executed.append(("health_check", {}))
        return "healthy"

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "gate.db"
        port = _free_port()
        gate_url = f"http://127.0.0.1:{port}"
        env = {
            **os.environ,
            "CLOSEGATE_DB_PATH": str(db_path),
            "CLOSEGATE_SEED_DIR": str(REPO_ROOT / "seed"),
            "CLOSEGATE_TOOL_GATE_MAP": str(HERE / "tool-gate.yaml"),
        }

        proc = subprocess.Popen(
            [
                uv_bin,
                "run",
                "--project",
                str(REPO_ROOT),
                "--frozen",
                "closegate-engine",
                "mcp",
                "serve",
                "--transport",
                "http",
                "--port",
                str(port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            _wait_ready(gate_url)
            gate = ClosegateToolGate(
                gate_url=gate_url,
                actor_id="llm:strands-agent",
                tools=["post_journal", "create_payment"],
                name_prefix="mcp__ledger__",
            )

            # 1. Small journal allowed
            m1 = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 100, "memo": "ok"})]]
            )
            Agent(model=m1, tools=[post_journal], interventions=[gate])("run 1")
            assert executed[-1] == (
                "post_journal",
                {"account": "5000", "amount": 100, "memo": "ok"},
            )

            with sqlite3.connect(db_path) as conn:
                rows = conn.execute(
                    "SELECT event_type FROM audit_events WHERE event_type = 'TOOL_CALL_ALLOWED'"
                ).fetchall()
            assert rows, "expected TOOL_CALL_ALLOWED audit row"

            # 2. Large journal denied with request_id
            executed.clear()
            m2 = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 2_000_000, "memo": "big"})]]
            )
            Agent(model=m2, tools=[post_journal], interventions=[gate])("run 2")
            assert not executed, "large journal must not run before approval"
            assert m2.tool_results[0].startswith("DENIED:")
            req_id = _extract_request_id(m2.tool_results[0])

            # 3. Approve -> identical call runs once -> third identical call blocked again
            _approve(uv_bin, env, req_id)
            m3a = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 2_000_000, "memo": "big"})]]
            )
            Agent(model=m3a, tools=[post_journal], interventions=[gate])("run 3a")
            assert len(executed) == 1

            m3b = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 2_000_000, "memo": "big"})]]
            )
            Agent(model=m3b, tools=[post_journal], interventions=[gate])("run 3b")
            assert len(executed) == 1, "approval must be consumed after one run"
            assert m3b.tool_results[0].startswith("DENIED:")

            # 3b (binding): approve create_payment(100), then send amount=10000
            executed.clear()
            m_pay_100 = ScriptedModel(
                [[("create_payment", {"account": "5000", "amount": 100, "payee": "acme"})]]
            )
            Agent(model=m_pay_100, tools=[create_payment], interventions=[gate])("pay 100")
            pay_req_id = _extract_request_id(m_pay_100.tool_results[0])
            _approve(uv_bin, env, pay_req_id)

            m_pay_10k = ScriptedModel(
                [[("create_payment", {"account": "5000", "amount": 10_000, "payee": "acme"})]]
            )
            Agent(model=m_pay_10k, tools=[create_payment], interventions=[gate])("pay 10k")
            assert not executed, "10000 must not reuse 100 approval"
            assert m_pay_10k.tool_results[0].startswith("DENIED:")
            assert _extract_request_id(m_pay_10k.tool_results[0]) != pay_req_id

            # 4. wait_for_approval=True -> interrupt -> approve -> resume -> runs
            executed.clear()
            wait_gate = ClosegateToolGate(
                gate_url=gate_url,
                actor_id="llm:strands-agent",
                tools=["post_journal", "create_payment"],
                name_prefix="mcp__ledger__",
                wait_for_approval=True,
            )
            m4 = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 2_000_000, "memo": "pause"})]]
            )
            a4 = Agent(model=m4, tools=[post_journal], interventions=[wait_gate])
            r4 = a4("run 4")
            assert r4.stop_reason == "interrupt"
            assert not executed
            pause_req_id = _extract_request_id(r4.interrupts[0].reason)
            _approve(uv_bin, env, pause_req_id)
            r4_resumed = a4(
                [
                    {
                        "interruptResponse": {
                            "interruptId": r4.interrupts[0].id,
                            "response": "approved",
                        }
                    }
                ]
            )
            assert r4_resumed.stop_reason != "interrupt"
            assert len(executed) == 1

            # 3c. Two identical calls paused concurrently -> one approval -> exactly one runs
            executed.clear()
            m_c1 = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 2_000_000, "memo": "race"})]]
            )
            m_c2 = ScriptedModel(
                [[("post_journal", {"account": "5000", "amount": 2_000_000, "memo": "race"})]]
            )
            a_c1 = Agent(model=m_c1, tools=[post_journal], interventions=[wait_gate])
            a_c2 = Agent(model=m_c2, tools=[post_journal], interventions=[wait_gate])
            r_c1 = a_c1("race 1")
            r_c2 = a_c2("race 2")
            assert r_c1.stop_reason == "interrupt" and r_c2.stop_reason == "interrupt"
            _approve(uv_bin, env, _extract_request_id(r_c1.interrupts[0].reason))

            async def _resume_both() -> None:
                await asyncio.gather(
                    a_c1.invoke_async(
                        [
                            {
                                "interruptResponse": {
                                    "interruptId": r_c1.interrupts[0].id,
                                    "response": "ok",
                                }
                            }
                        ]
                    ),
                    a_c2.invoke_async(
                        [
                            {
                                "interruptResponse": {
                                    "interruptId": r_c2.interrupts[0].id,
                                    "response": "ok",
                                }
                            }
                        ]
                    ),
                )

            asyncio.run(_resume_both())
            assert len(executed) == 1, f"expected exactly 1 execution, got {len(executed)}"
        finally:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                )
            else:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

        # 5. Gate stopped -> fail closed with gate_unreachable
        executed.clear()
        m5 = ScriptedModel([[("post_journal", {"account": "5000", "amount": 100, "memo": "down"})]])
        Agent(model=m5, tools=[post_journal], interventions=[gate])("gate down")
        assert not executed
        assert m5.tool_results[0].startswith("DENIED:")
        assert "gate_unreachable" in m5.tool_results[0]

        # 6. Tool outside `tools` runs without contacting the gate
        m6 = ScriptedModel([[("health_check", {})]])
        Agent(model=m6, tools=[post_journal, health_check], interventions=[gate])("health")
        assert executed == [("health_check", {})]

    print("strands-tool-gate smoke_test: all 8 checks passed")


if __name__ == "__main__":
    main()
