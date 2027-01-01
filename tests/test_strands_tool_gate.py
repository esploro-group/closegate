"""Offline unit tests for examples/strands-tool-gate/closegate_strands.py."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "examples" / "strands-tool-gate" / "closegate_strands.py"
)


@pytest.fixture(autouse=True)
def _bypass_proxy_for_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)


def _load_module():
    spec = importlib.util.spec_from_file_location("closegate_strands", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass
class _StubProceed:
    pass


@dataclass
class _StubDeny:
    reason: str = ""


@dataclass
class _StubConfirm:
    prompt: str = ""
    evaluate: Any = None


def _install_stub_strands(monkeypatch: pytest.MonkeyPatch) -> None:
    strands_mod = ModuleType("strands")
    interventions_mod = ModuleType("strands.interventions")
    actions_mod = ModuleType("strands.interventions.actions")

    class _StubInterventionHandler:
        pass

    interventions_mod.InterventionHandler = _StubInterventionHandler  # type: ignore[attr-defined]
    actions_mod.Proceed = _StubProceed  # type: ignore[attr-defined]
    actions_mod.Deny = _StubDeny  # type: ignore[attr-defined]
    actions_mod.Confirm = _StubConfirm  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "strands", strands_mod)
    monkeypatch.setitem(sys.modules, "strands.interventions", interventions_mod)
    monkeypatch.setitem(sys.modules, "strands.interventions.actions", actions_mod)


class _StubGate:
    def __init__(self) -> None:
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.status: int = 200
        self.response_fn: Any = lambda _body: {
            "decision": "allow",
            "reason": "ok",
            "rule_text": "allowed",
            "rule_source": "stub.yaml",
            "audit_id": "aud_1",
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/gate/tool-call":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw)
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append((headers, body))

                if outer.status != 200:
                    self.send_response(outer.status)
                    self.end_headers()
                    return

                payload = json.dumps(outer.response_fn(body)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_import_and_init_without_strands_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "strands", raising=False)
    monkeypatch.delitem(sys.modules, "strands.interventions", raising=False)
    monkeypatch.delitem(sys.modules, "strands.interventions.actions", raising=False)

    mod = _load_module()
    gate = mod.ClosegateToolGate(gate_url="http://127.0.0.1:9999", actor_id="llm:test-agent")
    assert gate.name == "closegate-tool-gate"
    assert gate.on_error == "deny"

    with pytest.raises(ValueError, match="actor_id must start with 'llm:'"):
        mod.ClosegateToolGate(actor_id="human:alice")


def test_allow_deny_and_payload_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_stub_strands(monkeypatch)
    mod = _load_module()
    stub = _StubGate()
    try:
        gate = mod.ClosegateToolGate(
            gate_url=stub.url,
            actor_id="llm:strands-test",
            token="secret-tok",
            name_prefix="mcp__ledger__",
            session_id="sess-42",
        )
        event = SimpleNamespace(
            tool_use={
                "name": "post_journal",
                "input": {"amount": 500},
                "toolUseId": "tu-1",
            }
        )

        res = asyncio.run(gate.before_tool_call(event))
        assert isinstance(res, _StubProceed)
        assert len(stub.requests) == 1
        hdrs, body = stub.requests[0]
        assert hdrs["x-actor-id"] == "llm:strands-test"
        assert hdrs["authorization"] == "Bearer secret-tok"
        assert body == {
            "tool_name": "mcp__ledger__post_journal",
            "tool_input": {"amount": 500},
            "session_id": "sess-42",
            "tool_use_id": "tu-1",
            "harness": "strands",
        }

        stub.response_fn = lambda _b: {
            "decision": "deny",
            "reason": "over_limit",
            "rule_text": "No postings above limit",
            "rule_source": "tool-gate.yaml:5",
            "audit_id": "aud_2",
        }
        denied = asyncio.run(gate.before_tool_call(event))
        assert isinstance(denied, _StubDeny)
        assert denied.reason.startswith("policy_denied: post_journal (over_limit)")
        assert "audit row aud_2" in denied.reason
    finally:
        stub.close()


def test_requires_human_approval_default_and_wait_for_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_strands(monkeypatch)
    mod = _load_module()
    stub = _StubGate()
    try:
        stub.response_fn = lambda _b: {
            "decision": "requires_human_approval",
            "reason": "material_write",
            "rule_text": "Approval required",
            "rule_source": "tool-gate.yaml:9",
            "request_id": "req_77",
            "audit_id": "aud_3",
        }
        event = SimpleNamespace(tool_use={"name": "create_payment", "input": {"usd": 5000}})

        gate_default = mod.ClosegateToolGate(gate_url=stub.url, wait_for_approval=False)
        res_default = asyncio.run(gate_default.before_tool_call(event))
        assert isinstance(res_default, _StubDeny)
        assert res_default.reason.startswith("requires_human_approval: create_payment")
        assert "Request req_77" in res_default.reason

        gate_wait = mod.ClosegateToolGate(gate_url=stub.url, wait_for_approval=True)
        res_wait = asyncio.run(gate_wait.before_tool_call(event))
        assert isinstance(res_wait, _StubConfirm)
        assert "Request req_77" in res_wait.prompt

        # Still pending -> evaluate returns False
        assert res_wait.evaluate("approved") is False

        # Stub now allows -> evaluate returns True
        stub.response_fn = lambda _b: {"decision": "allow", "audit_id": "aud_4"}
        assert res_wait.evaluate("approved") is True
    finally:
        stub.close()


def test_fail_closed_on_unreachable_http_error_and_unknown_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stub_strands(monkeypatch)
    mod = _load_module()
    stub = _StubGate()
    event = SimpleNamespace(tool_use={"name": "post_journal", "input": {}})

    try:
        gate = mod.ClosegateToolGate(gate_url=stub.url, timeout=1.0)

        stub.status = 500
        res_http = asyncio.run(gate.before_tool_call(event))
        assert isinstance(res_http, _StubDeny)
        assert res_http.reason.startswith("gate_http_error:")

        stub.status = 200
        stub.response_fn = lambda _b: {"decision": "maybe"}
        res_unknown = asyncio.run(gate.before_tool_call(event))
        assert isinstance(res_unknown, _StubDeny)
        assert res_unknown.reason.startswith("unknown_decision:")
    finally:
        stub.close()

    # Server is now closed -> gate_unreachable
    res_down = asyncio.run(gate.before_tool_call(event))
    assert isinstance(res_down, _StubDeny)
    assert res_down.reason.startswith("gate_unreachable:")


def test_tools_filter_skips_unlisted_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_stub_strands(monkeypatch)
    mod = _load_module()
    stub = _StubGate()
    try:
        gate = mod.ClosegateToolGate(gate_url=stub.url, tools=["post_journal"])
        unlisted = SimpleNamespace(tool_use={"name": "health_check", "input": {}})
        res = asyncio.run(gate.before_tool_call(unlisted))
        assert isinstance(res, _StubProceed)
        assert stub.requests == []
    finally:
        stub.close()
