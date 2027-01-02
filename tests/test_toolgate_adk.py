"""Offline tests for the optional Google ADK tool-call gate plugin."""

import subprocess
import sys
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("google.adk")
from closegate_engine.toolgate import _UNAVAILABLE, ToolDecision, ToolGateClient
from closegate_engine.toolgate_adk import ClosegateAdkPlugin
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools.function_tool import FunctionTool
from google.genai import types

URL = "http://127.0.0.1:1"
ACTOR = "llm:adk-agent"
ARGS = {"account": "2010"}
CONFIRMATION = "adk_request_confirmation"


class ScriptedLlm(BaseLlm):
    """Calls post_journal once, then answers with text."""

    calls: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.calls += 1
        part = (
            types.Part(function_call=types.FunctionCall(name="post_journal", args=ARGS))
            if self.calls == 1
            else types.Part(text="Done.")
        )
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


class Harness:
    """One ADK session with a gated ``post_journal`` tool."""

    def __init__(self, **tool_options) -> None:
        self.posted: list[str] = []
        self.llm = ScriptedLlm(model="scripted")
        self.plugin = ClosegateAdkPlugin(
            gate_url=URL, actor_id=ACTOR, token="test-token", timeout=2, name_prefix="ledger__"
        )

        def post_journal(account: str) -> dict:
            """Post a journal entry."""
            self.posted.append(account)
            return {"result": f"posted to {account}"}

        agent = LlmAgent(
            name="agent", model=self.llm, tools=[FunctionTool(post_journal, **tool_options)]
        )
        self.runner = InMemoryRunner(app=App(name="test", root_agent=agent, plugins=[self.plugin]))
        self.session = None

    async def send(self, part: types.Part) -> list:
        if self.session is None:
            self.session = await self.runner.session_service.create_session(
                app_name="test", user_id="user"
            )
        return [
            event
            async for event in self.runner.run_async(
                user_id="user",
                session_id=self.session.id,
                new_message=types.Content(role="user", parts=[part]),
            )
        ]

    async def start(self) -> list:
        return await self.send(types.Part(text="Post to account 2010."))

    async def answer(self, call: types.FunctionCall, **response) -> list:
        return await self.send(
            types.Part(
                function_response=types.FunctionResponse(
                    id=call.id, name=CONFIRMATION, response=response
                )
            )
        )


def tool_response(events: list) -> dict:
    (response,) = [
        r.response for e in events for r in e.get_function_responses() if r.name == "post_journal"
    ]
    return response


def confirmation_call(events: list) -> types.FunctionCall:
    (call,) = [c for e in events for c in e.get_function_calls() if c.name == CONFIRMATION]
    return call


def decision(kind: str, request_id: str | None = "tcr_1") -> ToolDecision:
    return ToolDecision(
        kind, "reason", "Check journal threshold", "policy.yml", audit_id=42, request_id=request_id
    )


PENDING = decision("requires_human_approval")


def gate(*outcomes):
    return patch.object(ToolGateClient, "decide", autospec=True, side_effect=outcomes)


def test_import_without_google_adk() -> None:
    code = (
        "import sys; sys.modules['google.adk'] = None; import closegate_engine\n"
        "try:\n    import closegate_engine.toolgate_adk\n"
        "except ImportError as exc:\n    assert \"'google-adk' extra\" in str(exc)\n"
        "else:\n    raise AssertionError('imported')"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("actor", ["human:alice", "llm:", "llm:   "])
def test_requires_named_llm_actor(actor: str) -> None:
    with pytest.raises(ValueError, match="actor_id must start with llm:"):
        ClosegateAdkPlugin(gate_url=URL, actor_id=actor)


async def test_allow_runs_the_tool() -> None:
    harness = Harness()
    with gate(decision("allow")) as check:
        events = await harness.start()

    assert tool_response(events) == {"result": "posted to 2010"}
    client, name, args = check.call_args.args
    assert (client.base_url, client.actor_id, client.auth_token, client.timeout) == (
        URL,
        ACTOR,
        "test-token",
        2,
    )
    assert (name, args) == ("ledger__post_journal", ARGS)
    assert check.call_args.kwargs["harness"] == "google-adk"
    assert check.call_args.kwargs["session_id"] == harness.session.id
    assert check.call_args.kwargs["tool_use_id"]


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        (
            decision("deny", None),
            "closegate denied: Check journal threshold (policy.yml, audit 42)",
        ),
        (decision("requires_human_approval", None), _UNAVAILABLE),
        (decision("unknown"), _UNAVAILABLE),
        (KeyError("decision"), _UNAVAILABLE),
    ],
)
async def test_blocked_call_never_runs(outcome, error: str) -> None:
    harness = Harness()
    with gate(outcome):
        events = await harness.start()

    assert tool_response(events) == {"error": error}
    assert harness.posted == []
    assert harness.llm.calls == 2  # the model sees the reason


async def test_unreachable_gate() -> None:
    harness = Harness()
    with patch("urllib.request.urlopen", side_effect=TimeoutError):
        events = await harness.start()

    assert tool_response(events) == {"error": _UNAVAILABLE}
    assert harness.posted == []


async def test_sign_off_pauses_then_runs_once_approved() -> None:
    harness = Harness()
    with gate(PENDING, decision("allow")) as check:
        held = await harness.start()
        call = confirmation_call(held)
        assert tool_response(held) == {"status": "pending approval", "approval_id": "tcr_1"}
        assert call.args["toolConfirmation"]["payload"] == {"approval_id": "tcr_1"}
        assert "toolgate approve tcr_1" in call.args["toolConfirmation"]["hint"]
        assert harness.posted == []
        assert harness.llm.calls == 1  # paused, not handed back to the model

        resumed = await harness.answer(call, confirmed=True, payload={"approval_id": "tcr_1"})

    assert tool_response(resumed) == {"result": "posted to 2010"}
    assert harness.posted == ["2010"]
    first, second = check.call_args_list
    assert first == second  # the gate is asked about the identical call


async def test_confirmation_alone_does_not_approve() -> None:
    """Nobody ran ``toolgate approve``, so the gate still holds the call."""
    harness = Harness()
    with gate(PENDING, PENDING):
        call = confirmation_call(await harness.start())
        resumed = await harness.answer(call, confirmed=True, payload={"approval_id": "tcr_1"})

    assert "closegate approval still required for tcr_1" in tool_response(resumed)["error"]
    assert harness.posted == []


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ({"confirmed": False}, "the reviewer rejected tcr_1"),
        ({}, "the reviewer rejected tcr_1"),
        ({"payload": {"approval_id": "tcr_1"}}, "the reviewer rejected tcr_1"),
        ({"confirmed": True}, "the confirmation is not for tcr_1"),
        ({"confirmed": True, "payload": "tcr_1"}, "the confirmation is not for tcr_1"),
        (
            {"confirmed": True, "payload": {"approval_id": "tcr_2"}},
            "the confirmation is not for tcr_1",
        ),
    ],
)
async def test_bad_answer_is_denied_without_using_the_approval(answer: dict, error: str) -> None:
    harness = Harness()
    with gate(PENDING) as check:
        call = confirmation_call(await harness.start())
        resumed = await harness.answer(call, **answer)

    assert tool_response(resumed) == {"error": f"closegate denied: {error}"}
    assert harness.posted == []
    check.assert_called_once()


async def test_held_call_without_a_confirmation_is_denied() -> None:
    """ADK always passes one on resume. If it ever does not, the call stays blocked."""
    context = SimpleNamespace(
        function_call_id="call-1",
        state={"closegate_approval:call-1": "tcr_1"},
        tool_confirmation=None,
    )
    with gate(decision("allow")) as check:
        result = await Harness().plugin.before_tool_callback(
            tool=SimpleNamespace(name="post_journal"), tool_args=ARGS, tool_context=context
        )

    assert result == {"error": "closegate denied: no confirmation for tcr_1"}
    check.assert_not_called()


async def test_gate_lost_before_resume() -> None:
    harness = Harness()
    with gate(PENDING, OSError("offline")):
        call = confirmation_call(await harness.start())
        resumed = await harness.answer(call, confirmed=True, payload={"approval_id": "tcr_1"})

    assert tool_response(resumed) == {"error": _UNAVAILABLE}
    assert harness.posted == []


async def test_tool_with_its_own_confirmation() -> None:
    """ADK's own ``require_confirmation`` carries no approval id and still works."""
    harness = Harness(require_confirmation=True)
    with gate(decision("allow"), decision("allow")) as check:
        call = confirmation_call(await harness.start())
        assert harness.posted == []
        resumed = await harness.answer(call, confirmed=True)

    assert tool_response(resumed) == {"result": "posted to 2010"}
    assert check.call_count == 2
