"""Keyless smoke test for the Google ADK example.

Runs the real ADK agent loop (``InMemoryRunner`` + ``LlmAgent``) with the
example's ``McpToolset`` and ``ClosegateAdkPlugin`` against the real closegate
stdio server and tool-call gate. Only the model is replaced, by a scripted
``BaseLlm`` that emits fixed function calls. Exercises tool listing, a call the
gate allows, the sign-off pause, approval and resume, and the closegate policy
envelope returned as a function response.

Run::

    uv run --project examples/google-adk python examples/google-adk/smoke_test.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from collections.abc import AsyncGenerator
from pathlib import Path

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "_shared"))

import agent  # noqa: E402
from closegate_local import find_forced_human_match, prepare_demo_db  # noqa: E402


class ScriptedLlm(BaseLlm):
    """Stands in for Gemini: returns one pre-written turn per model call."""

    turns: list[types.Content]
    seen_tools: set[str] = set()

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.seen_tools = set(llm_request.tools_dict)
        yield LlmResponse(content=self.turns.pop(0))


def fc(name: str, args: dict) -> types.Content:
    return types.Content(
        role="model", parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))]
    )


def text(t: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=t)])


def responses(events) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in events:
        for r in e.get_function_responses() or []:
            out.setdefault(r.name, []).append(r.response)
    return out


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="closegate-smoke-adk-") as tmp:
        db_path = prepare_demo_db(Path(tmp) / "recon.db")
        forced = find_forced_human_match(db_path)

        toolset = agent.build_toolset(db_path)
        try:
            listed = {t.name for t in await toolset.get_tools()}
            expected = set(agent.TOOLS)
            assert listed == expected, listed ^ expected
            print(f"[ok] McpToolset listed {len(listed)} closegate tools")

            llm = ScriptedLlm(
                model="scripted",
                turns=[
                    fc("generate_close_summary", {}),
                    fc("confirm_match", {"match_id": forced["id"], "rationale": "amounts agree"}),
                    text("closegate refused the confirm; escalating to human:controller."),
                ],
            )
            asked: list[str] = []

            def approve(call: types.FunctionCall) -> bool:
                asked.append(call.args["originalFunctionCall"]["name"])
                agent.approve(db_path, agent.approval_id(call), "Checked in the smoke test")
                return True

            with agent.local_gate(db_path) as gate_url:
                runner = agent.build_runner(toolset, gate_url, model=llm)
                events = await agent.run(runner, agent.TASK, decide=approve)
            assert expected <= llm.seen_tools, expected - llm.seen_tools
            assert asked == ["confirm_match"], asked
            print("[ok] the gate held confirm_match; ADK paused and resumed after sign-off")

            by_tool = responses(events)
            summary = by_tool["generate_close_summary"][0]
            body = summary.get("structuredContent") or summary
            print(f"[ok] generate_close_summary: {body['narrative']}")

            final_confirm = by_tool["confirm_match"][-1]
            envelope = final_confirm.get("structuredContent") or final_confirm
            assert envelope.get("requires_human_approval") is True, final_confirm
            pv = envelope["policy_violation"]
            assert pv["reason"] == "ACCOUNT_FORCED_HUMAN", pv
            print(
                f"[ok] approved call still refused by closegate as {agent.ACTOR_ID}: {pv['reason']}"
            )
            print(f"     rule_text: {pv['rule_text']}")
            print(f"     rule_source: {pv['rule_source']}")
        finally:
            await toolset.close()
    print("PASS google-adk")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
