"""Offline tests for the optional Haystack tool-call gate adapter."""

import asyncio
import subprocess
import sys
from unittest.mock import patch

import pytest
from closegate_engine.toolgate import _UNAVAILABLE, ToolDecision, ToolGateClient
from closegate_engine.toolgate_haystack import ClosegateConfirmationStrategy

URL = "http://127.0.0.1:1"
ACTOR = "llm:haystack-agent"
TOOL_CALL = {
    "tool_name": "post_journal",
    "tool_description": "Post a journal entry.",
    "tool_params": {"account": "2010"},
    "tool_call_id": "call-1",
}


def test_import_without_haystack() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['haystack'] = None; import closegate_engine",
        ],
        check=True,
    )


def test_missing_optional_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "haystack.hooks.human_in_the_loop", None)
    with pytest.raises(ImportError, match="optional 'haystack' extra"):
        ClosegateConfirmationStrategy(gate_url=URL, actor_id=ACTOR)


@pytest.mark.parametrize("actor", ["human:alice", "llm:", "llm:   "])
def test_requires_named_llm_actor(actor: str) -> None:
    with pytest.raises(ValueError, match="actor_id must start with llm:"):
        ClosegateConfirmationStrategy(gate_url=URL, actor_id=actor)


@pytest.fixture
def strategy():
    pytest.importorskip("haystack")
    return ClosegateConfirmationStrategy(
        gate_url=URL, actor_id=ACTOR, token="test-token", timeout=2, name_prefix="ledger__"
    )


def _decision(kind: str, request_id: str | None = "req_1") -> ToolDecision:
    return ToolDecision(
        kind,
        "policy_reason",
        "Check journal threshold",
        "policy.yml",
        audit_id=42,
        request_id=request_id,
    )


@pytest.mark.parametrize("async_run", [False, True])
def test_allow_preserves_tool_call(strategy, async_run: bool) -> None:
    with patch.object(
        ToolGateClient, "decide", autospec=True, return_value=_decision("allow")
    ) as gate:
        result = (
            asyncio.run(strategy.run_async(**TOOL_CALL)) if async_run else strategy.run(**TOOL_CALL)
        )

    client = gate.call_args.args[0]
    assert (client.base_url, client.actor_id, client.auth_token, client.timeout) == (
        URL,
        ACTOR,
        "test-token",
        2,
    )
    gate.assert_called_once_with(
        client,
        "ledger__post_journal",
        {"account": "2010"},
        tool_use_id="call-1",
        harness="haystack",
    )
    assert result.execute is True
    assert result.tool_name == "post_journal"
    assert result.tool_call_id == "call-1"
    assert result.final_tool_params == {"account": "2010"}
    assert result.feedback is None


@pytest.mark.parametrize(
    ("decision", "feedback"),
    [
        (_decision("requires_human_approval"), "held for approval: req_1"),
        (_decision("deny"), "denied: Check journal threshold (policy.yml, audit 42)"),
        (_decision("requires_human_approval", request_id=None), _UNAVAILABLE),
        (_decision("unknown"), _UNAVAILABLE),
    ],
)
def test_blocks_non_allow_decisions(strategy, decision: ToolDecision, feedback: str) -> None:
    with patch.object(ToolGateClient, "decide", return_value=decision):
        result = strategy.run(**TOOL_CALL)

    assert result.execute is False
    assert result.tool_call_id == "call-1"
    assert result.feedback == feedback
    assert result.final_tool_params is None


def test_unreachable_gate(strategy) -> None:
    with patch("urllib.request.urlopen", side_effect=TimeoutError):
        result = asyncio.run(strategy.run_async(**TOOL_CALL))

    assert result.execute is False
    assert result.feedback == _UNAVAILABLE


def test_malformed_gate_response(strategy) -> None:
    with patch("urllib.request.urlopen") as open_gate:
        open_gate.return_value.__enter__.return_value.read.return_value = b'{"decision":"allow"}'
        result = strategy.run(**TOOL_CALL)

    assert result.execute is False
    assert result.feedback == _UNAVAILABLE


@pytest.mark.parametrize(
    ("kind", "expected_feedback"),
    [
        ("allow", "posted to 2010"),
        ("requires_human_approval", "held for approval: req_1"),
        ("deny", "denied: Check journal threshold (policy.yml, audit 42)"),
    ],
)
def test_agent_tool_execution(strategy, kind: str, expected_feedback: str) -> None:
    from haystack import component
    from haystack.components.agents import Agent
    from haystack.dataclasses import ChatMessage, ToolCall
    from haystack.hooks.human_in_the_loop import ConfirmationHook
    from haystack.tools import tool

    calls = []

    @tool
    def post_journal(account: str) -> str:
        """Post a journal entry."""
        calls.append(account)
        return f"posted to {account}"

    @component
    class ScriptedChatGenerator:
        @component.output_types(replies=list[ChatMessage])
        def run(self, messages: list[ChatMessage], tools=None):
            if messages[-1].is_from("user"):
                call = ToolCall(
                    tool_name="post_journal", arguments={"account": "2010"}, id="call-1"
                )
                return {"replies": [ChatMessage.from_assistant(tool_calls=[call])]}
            return {"replies": [ChatMessage.from_assistant("Done.")]}

    agent = Agent(
        chat_generator=ScriptedChatGenerator(),
        tools=[post_journal],
        hooks={"before_tool": [ConfirmationHook(confirmation_strategies={"*": strategy})]},
    )
    with patch.object(ToolGateClient, "decide", return_value=_decision(kind)) as gate:
        result = agent.run(messages=[ChatMessage.from_user("Post to account 2010.")])

    gate.assert_called_once()
    assert calls == (["2010"] if kind == "allow" else [])
    assert expected_feedback in [
        message.tool_call_result.result
        for message in result["messages"]
        if message.tool_call_result
    ]
