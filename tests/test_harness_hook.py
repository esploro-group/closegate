"""The plugin's PreToolUse hook (hooks/closegate_gate_hook.py), without the network.

The gate is replaced by a stub for allow, deny and requires-approval; "gate down"
uses a loopback port nothing listens on. The hook must fail closed: every path
that does not get an explicit allow from the gate exits 2.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks/closegate_gate_hook.py"
PAYLOADS = REPO / "examples/harness-hook/payloads"

_spec = importlib.util.spec_from_file_location("closegate_gate_hook", HOOK)
assert _spec and _spec.loader
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

ENV_KEYS = [
    "CLOSEGATE_HOOK_TOOLS",
    "CLAUDE_PLUGIN_OPTION_GATED_TOOLS",
    "CLOSEGATE_HOOK_ACTOR_ID",
    "CLAUDE_PLUGIN_OPTION_ACTOR_ID",
    "CLOSEGATE_GATE_URL",
    "CLAUDE_PLUGIN_OPTION_GATE_URL",
    "CLOSEGATE_GATE_TOKEN",
    "CLAUDE_PLUGIN_OPTION_GATE_TOKEN",
    "CLOSEGATE_HOOK_HARNESS",
    "CLAUDE_PLUGIN_DATA",
    "PLUGIN_DATA",
]


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLOSEGATE_HOOK_LOG", str(tmp_path / "hook.jsonl"))
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_GATED_TOOLS", "^mcp__ledger__")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_ACTOR_ID", "llm:claude-code")
    return tmp_path


def _payload(name: str = "journal-large") -> dict:
    return json.loads((PAYLOADS / f"{name}.json").read_text())


class StubGate:
    def __init__(self, answer=None, exc: Exception | None = None):
        self.answer, self.exc, self.calls = answer, exc, []

    def __call__(self, url, token, actor, body, timeout):
        self.calls.append({"url": url, "token": token, "actor": actor, "body": body})
        if self.exc:
            raise self.exc
        return self.answer


def _run(monkeypatch, stub: StubGate, payload: dict | None = None) -> int:
    monkeypatch.setattr(hook, "ask_gate", stub)
    return hook.run(payload or _payload())


def _local_log(tmp_path: Path) -> list[dict]:
    path = tmp_path / "hook.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_allow_passes_the_call_through(monkeypatch, capsys):
    stub = StubGate({"decision": "allow", "audit_id": 7})
    assert _run(monkeypatch, stub) == 0
    assert capsys.readouterr().err == ""
    sent = stub.calls[0]
    assert sent["actor"] == "llm:claude-code"
    assert sent["url"] == "http://127.0.0.1:8001"
    assert sent["body"]["tool_name"] == "mcp__ledger__post_journal"
    assert sent["body"]["tool_use_id"] == "toolu_large"


def test_deny_blocks_with_the_gates_reason(monkeypatch, capsys):
    stub = StubGate(
        {
            "decision": "deny",
            "reason": "MAP_DENIES_TOOL",
            "rule_text": "effect: deny",
            "rule_source": "tool-gate.yaml#/tools/mcp__ledger__*/effect",
            "audit_id": 9,
        }
    )
    assert _run(monkeypatch, stub, _payload("delete-journal")) == 2
    err = capsys.readouterr().err
    assert "closegate denied mcp__ledger__delete_journal (MAP_DENIES_TOOL)" in err
    assert '"effect: deny"' in err and "audit row 9" in err


def test_requires_approval_blocks_and_says_how_to_get_sign_off(monkeypatch, capsys, env):
    stub = StubGate(
        {
            "decision": "requires_human_approval",
            "reason": "MATERIALITY_OVER_THRESHOLD",
            "rule_text": "Auto-confirm is NEVER permitted for matches above $10,000.",
            "rule_source": "matching_spec.json#/constraint_hard_rules/0",
            "detail": "Amount 25000.0 is above the threshold of 10000.",
            "request_id": "tcr_abc123",
            "audit_id": 12,
        }
    )
    assert _run(monkeypatch, stub) == 2
    err = capsys.readouterr().err
    assert "closegate requires human approval" in err
    assert "MATERIALITY_OVER_THRESHOLD" in err and "matching_spec.json#" in err
    assert "closegate-engine toolgate approve tcr_abc123" in err
    assert "Do not run the approval yourself" in err
    assert _local_log(env) == []  # the gate wrote the audit row, not the hook


def test_gate_down_fails_closed_and_logs_locally(monkeypatch, capsys, env):
    stub = StubGate(exc=urllib.error.URLError(ConnectionRefusedError(111, "refused")))
    assert _run(monkeypatch, stub) == 2
    assert "fail closed" in capsys.readouterr().err
    (row,) = _local_log(env)
    assert row["decision"] == "deny" and row["tool_name"] == "mcp__ledger__post_journal"


@pytest.mark.parametrize(
    "answer",
    [{"decision": "maybe"}, {"decision": None}, {}],
)
def test_unknown_answers_fail_closed(monkeypatch, answer):
    assert _run(monkeypatch, StubGate(answer)) == 2


def test_http_error_fails_closed(monkeypatch):
    exc = urllib.error.HTTPError("http://x", 401, "unauthorized", None, None)  # type: ignore[arg-type]
    assert _run(monkeypatch, StubGate(exc=exc)) == 2


def test_ungated_tools_and_no_pattern_pass_without_asking(monkeypatch):
    stub = StubGate(exc=AssertionError("must not be called"))
    other = _payload() | {"tool_name": "mcp__github__create_issue"}
    assert _run(monkeypatch, stub, other) == 0
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_GATED_TOOLS")
    assert _run(monkeypatch, stub) == 0  # opt-in: off by default
    assert stub.calls == []


def test_actor_comes_from_config_never_from_the_call(monkeypatch):
    stub = StubGate({"decision": "allow"})
    payload = _payload()
    payload["tool_input"]["actor_id"] = "human:cfo"
    payload["actor_id"] = "human:cfo"
    monkeypatch.setenv("CLOSEGATE_HOOK_ACTOR_ID", "llm:codex")  # explicit env wins over plugin
    assert _run(monkeypatch, stub, payload) == 0
    assert stub.calls[0]["actor"] == "llm:codex"


@pytest.mark.parametrize("actor", ["", "human:me", "engine:v1"])
def test_missing_or_non_llm_actor_blocks(monkeypatch, actor, capsys):
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_ACTOR_ID", actor)
    stub = StubGate(exc=AssertionError("must not be called"))
    assert _run(monkeypatch, stub) == 2
    assert "no llm: actor id is configured" in capsys.readouterr().err


def test_invalid_pattern_blocks(monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_GATED_TOOLS", "mcp__(")
    assert _run(monkeypatch, StubGate(exc=AssertionError())) == 2


def test_other_events_are_ignored(monkeypatch):
    stub = StubGate(exc=AssertionError())
    assert _run(monkeypatch, stub, _payload() | {"hook_event_name": "PostToolUse"}) == 0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _subprocess(stdin: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_script_blocks_when_nothing_listens(env):
    child_env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    child_env |= {
        "CLOSEGATE_HOOK_TOOLS": "^mcp__ledger__",
        "CLOSEGATE_HOOK_ACTOR_ID": "llm:claude-code",
        "CLOSEGATE_GATE_URL": f"http://127.0.0.1:{_free_port()}",
        "CLOSEGATE_GATE_TIMEOUT": "3",
        "CLOSEGATE_HOOK_LOG": str(env / "hook.jsonl"),
    }
    proc = _subprocess((PAYLOADS / "journal-small.json").read_text(), child_env)
    assert proc.returncode == 2, proc.stderr
    assert "unreachable" in proc.stderr and proc.stdout == ""


def test_script_blocks_on_unreadable_input(env):
    child_env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    child_env["CLOSEGATE_HOOK_LOG"] = str(env / "hook.jsonl")
    assert _subprocess("not json", child_env).returncode == 2


def test_hooks_json_wires_the_script_fail_closed():
    config = json.loads((REPO / "hooks/hooks.json").read_text())
    (entry,) = config["hooks"]["PreToolUse"]
    assert entry["matcher"] == "mcp__.*"
    (handler,) = entry["hooks"]
    assert "hooks/closegate_gate_hook.py" in handler["command"]
    assert handler["onFailure"] == "block"


def _cursor_payload(tool_input: object = '{"account": "2010", "amount": 25000}') -> dict:
    # Pinned to Cursor Hooks v1 (Cursor 1.7+) beforeMCPExecution input shape.
    return {
        "hook_event_name": "beforeMCPExecution",
        "conversation_id": "conv-cursor-1",
        "generation_id": "gen-cursor-1",
        "workspace_roots": ["/workspace"],
        "server": "ledger",
        "tool_name": "mcp__ledger__post_journal",
        "tool_input": tool_input,
        "url": None,
        "command": "closegate-engine mcp serve --transport stdio",
    }


def test_cursor_allow_parses_json_tool_input_and_prints_allow(monkeypatch, capsys):
    monkeypatch.setenv("CLOSEGATE_HOOK_ACTOR_ID", "llm:cursor")
    stub = StubGate({"decision": "allow", "audit_id": 7})
    rc = _run(monkeypatch, stub, _cursor_payload())

    assert rc == hook.ALLOW
    out = json.loads(capsys.readouterr().out)
    assert out == {"permission": "allow"}
    assert stub.calls[0]["body"] == {
        "tool_name": "mcp__ledger__post_journal",
        "tool_input": {"account": "2010", "amount": 25000},
        "session_id": "conv-cursor-1",
        "tool_use_id": "gen-cursor-1",
        "harness": "cursor",
    }


def test_cursor_deny_and_hold_answer_permission_deny(monkeypatch, capsys):
    monkeypatch.setenv("CLOSEGATE_HOOK_ACTOR_ID", "llm:cursor")
    stub = StubGate(
        {
            "decision": "requires_human_approval",
            "reason": "material_write",
            "rule_text": "Approval required",
            "rule_source": "policy.yaml:12",
            "request_id": "tcr_99",
            "audit_id": 8,
        }
    )
    rc = _run(monkeypatch, stub, _cursor_payload())
    assert rc == hook.BLOCK
    out = json.loads(capsys.readouterr().out)
    assert out["permission"] == "deny"
    assert "tcr_99" in out["agent_message"]
    assert out["user_message"] == out["agent_message"]


def test_cursor_malformed_unreachable_and_unknown_fail_closed(monkeypatch, capsys):
    monkeypatch.setenv("CLOSEGATE_HOOK_ACTOR_ID", "llm:cursor")

    for bad_input in ("{not-json", "[1, 2, 3]", 42):
        stub = StubGate({"decision": "allow"})
        rc = _run(monkeypatch, stub, _cursor_payload(bad_input))
        assert rc == hook.BLOCK
        assert stub.calls == []
        out = json.loads(capsys.readouterr().out)
        assert out["permission"] == "deny"

    stub_down = StubGate(exc=OSError("connection refused"))
    assert _run(monkeypatch, stub_down, _cursor_payload()) == hook.BLOCK
    assert json.loads(capsys.readouterr().out)["permission"] == "deny"

    stub_unknown = StubGate({"decision": "unexpected"})
    assert _run(monkeypatch, stub_unknown, _cursor_payload()) == hook.BLOCK
    assert json.loads(capsys.readouterr().out)["permission"] == "deny"
