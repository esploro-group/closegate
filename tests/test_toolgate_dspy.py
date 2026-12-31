"""Offline tests for the optional DSPy tool-call gate adapter."""

from __future__ import annotations

import asyncio
import importlib
import re
import sys
from unittest.mock import patch

import pytest
from closegate_engine.toolgate import ToolDecision, ToolGateClient, ToolGateError
from closegate_engine.toolgate_dspy import _UNAVAILABLE, gate_tool, gate_tools

URL = "http://127.0.0.1:1"
ACTOR = "llm:dspy-agent"


def _decision(kind: str, *, request_id: str | None = "req_1") -> ToolDecision:
    return ToolDecision(
        kind,
        "policy_reason",
        "Check journal threshold",
        "policy.yml",
        audit_id=42,
        request_id=request_id,
    )


def test_lazy_import_without_dspy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "dspy", None)
    sys.modules.pop("closegate_engine.toolgate_dspy", None)
    mod = importlib.import_module("closegate_engine.toolgate_dspy")

    with pytest.raises(ImportError, match="optional 'dspy' extra"):
        mod.gate_tool(lambda x: x, gate_url=URL, actor_id="llm:test")


@pytest.fixture(scope="module")
def dspy_mod():
    return pytest.importorskip("dspy")


def test_actor_id_validation(dspy_mod) -> None:
    tool = dspy_mod.Tool(lambda x: x, name="echo", desc="Echo")
    for bad in ("human:alice", "llm:", "llm:   "):
        with pytest.raises(ValueError, match="actor_id must start with llm:"):
            gate_tool(tool, gate_url=URL, actor_id=bad)
        with pytest.raises(ValueError, match="actor_id must start with llm:"):
            gate_tools([tool], gate_url=URL, actor_id=bad)


def test_wrapped_tool_preserves_metadata(dspy_mod) -> None:
    def post_journal(account: str, amount: float) -> str:
        """Post a journal line."""
        return f"{account}:{amount}"

    original = dspy_mod.Tool(post_journal)
    wrapped = gate_tool(original, gate_url=URL, actor_id=ACTOR, name_prefix="mcp__ledger__")

    assert isinstance(wrapped, dspy_mod.Tool)
    assert wrapped.name == original.name
    assert wrapped.desc == original.desc
    assert wrapped.args == original.args
    assert wrapped.arg_types == original.arg_types


def test_sync_allow_hold_deny_and_unreachable(dspy_mod) -> None:
    calls: list[tuple[str, float]] = []

    def post_journal(account: str, amount: float) -> str:
        """Post a journal line."""
        calls.append((account, amount))
        return f"posted {amount} to {account}"

    wrapped = gate_tool(
        dspy_mod.Tool(post_journal),
        gate_url=URL,
        actor_id=ACTOR,
        token="tok-1",
        name_prefix="mcp__ledger__",
    )

    def allow(client: ToolGateClient, name: str, args: dict, **kwargs: object) -> ToolDecision:
        assert client.actor_id == ACTOR
        assert client.auth_token == "tok-1"
        assert name == "mcp__ledger__post_journal"
        assert args == {"account": "2010", "amount": 50.0}
        assert kwargs["harness"] == "dspy"
        return _decision("allow")

    with patch.object(ToolGateClient, "decide", allow):
        assert wrapped(account="2010", amount=50.0) == "posted 50.0 to 2010"
    assert calls == [("2010", 50.0)]

    with patch.object(ToolGateClient, "decide", return_value=_decision("requires_human_approval")):
        res_hold = wrapped(account="2010", amount=25000.0)
    assert res_hold == "held for approval: req_1"
    assert len(calls) == 1

    with patch.object(ToolGateClient, "decide", return_value=_decision("deny")):
        res_deny = wrapped(account="9999", amount=10.0)
    assert res_deny.startswith("denied: Check journal threshold")
    assert len(calls) == 1

    with patch.object(ToolGateClient, "decide", side_effect=ToolGateError("connection refused")):
        res_down = wrapped(account="2010", amount=10.0)
    assert res_down == _UNAVAILABLE
    assert len(calls) == 1

    with patch.object(ToolGateClient, "decide", return_value=_decision("unknown")):
        res_bad = wrapped(account="2010", amount=10.0)
    assert res_bad == _UNAVAILABLE
    assert len(calls) == 1


def test_async_acall_path(dspy_mod) -> None:
    calls: list[int] = []

    async def create_payment(amount: int) -> str:
        """Create a payment."""
        calls.append(amount)
        return f"paid {amount}"

    wrapped = gate_tool(dspy_mod.Tool(create_payment), gate_url=URL, actor_id=ACTOR)

    with patch.object(ToolGateClient, "decide", return_value=_decision("allow")):
        assert asyncio.run(wrapped.acall(amount=100)) == "paid 100"
    assert calls == [100]

    with patch.object(ToolGateClient, "decide", return_value=_decision("requires_human_approval")):
        assert asyncio.run(wrapped.acall(amount=5000)) == "held for approval: req_1"
    assert calls == [100]

    with patch.object(ToolGateClient, "decide", side_effect=OSError("down")):
        assert asyncio.run(wrapped.acall(amount=5000)) == _UNAVAILABLE
    assert calls == [100]


def test_gate_tools_filter(dspy_mod) -> None:
    calls: list[str] = []

    def post_journal(memo: str) -> str:
        calls.append(f"post:{memo}")
        return "posted"

    def health_check() -> str:
        calls.append("health")
        return "ok"

    gated = gate_tools(
        [dspy_mod.Tool(post_journal), dspy_mod.Tool(health_check)],
        gate_url=URL,
        actor_id=ACTOR,
        tools_filter=re.compile(r"^post_"),
    )

    with patch.object(ToolGateClient, "decide", return_value=_decision("deny")):
        assert gated[0](memo="x").startswith("denied:")
        assert gated[1]() == "ok"
    assert calls == ["health"]


def test_dspy_react_with_dummy_lm_blocks_held_call(dspy_mod) -> None:
    calls: list[dict] = []

    def post_journal(account: str, amount: float) -> str:
        """Post a journal entry."""
        calls.append({"account": account, "amount": amount})
        return f"posted {amount} to {account}"

    gated = gate_tools([dspy_mod.Tool(post_journal)], gate_url=URL, actor_id=ACTOR)

    lm = dspy_mod.utils.DummyLM(
        [
            {
                "next_thought": "I will post the journal entry.",
                "tool_calls": {
                    "tool_calls": [
                        {
                            "name": "post_journal",
                            "args": {"account": "2010", "amount": 25000.0},
                        }
                    ]
                },
            },
            {
                "next_thought": "The tool was held for approval, so I will submit the result.",
                "tool_calls": {
                    "tool_calls": [
                        {
                            "name": "submit",
                            "args": {"answer": "held for approval: req_1"},
                        }
                    ]
                },
            },
        ]
    )

    react = dspy_mod.ReAct("question -> answer", tools=gated, max_iters=3)
    with dspy_mod.context(lm=lm):
        with patch.object(
            ToolGateClient, "decide", return_value=_decision("requires_human_approval")
        ):
            result = react(question="Post $25,000 to account 2010")

    assert calls == []
    assert "req_1" in result.answer
