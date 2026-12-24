"""Gate a crew's own tools through closegate's tool-call gate.

``ClosegateToolGate`` registers a CrewAI ``PRE_TOOL_CALL`` and a
``POST_TOOL_CALL`` hook. The pre hook sends each matching call to
``POST <gate>/gate/tool-call`` (the endpoint the Claude Code and Codex hook in
``hooks/closegate_gate_hook.py`` uses) and:

* lets the call run when the gate allows it;
* blocks it when the gate denies it, or needs a human approval;
* blocks it when the gate cannot be reached, answers with an HTTP error or
  with a decision it does not know (fail closed).

CrewAI tells the agent only ``"Tool execution blocked by hook. Tool: <name>"``
on a blocked call and drops the ``HookAborted`` reason. It still runs
``POST_TOOL_CALL`` hooks on a blocked call and uses a string they return as the
result, so the post hook swaps that fixed text for closegate's answer.

Usage::

    gate = ClosegateToolGate(
        gate_url="http://127.0.0.1:8001",
        actor_id="llm:crewai-agent",
        tools=["post_journal", "create_payment"],
        name_prefix="mcp__ledger__",  # reuse a tool-gate map written for the harness hook
    )
    gate.register()
    crew.kickoff()
    gate.unregister()

The actor comes only from the constructor, never from the tool call. Standard
library only: the example needs nothing beyond CrewAI.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import Any

from crewai.hooks import (
    HookAborted,
    InterceptionPoint,
    ToolCallHookContext,
    register_hook,
    unregister_hook,
)
from crewai.utilities.string_utils import sanitize_tool_name

BLOCKED_PREFIX = "Tool execution blocked by hook."


def _cite(answer: dict[str, Any]) -> str:
    out = f'({answer.get("reason")}): "{answer.get("rule_text") or ""}" [{answer.get("rule_source") or ""}]'
    if answer.get("detail"):
        out += f" {answer['detail']}"
    return out


class ClosegateToolGate:
    """CrewAI before/after tool-call hooks backed by closegate's tool-call gate."""

    def __init__(
        self,
        gate_url: str = "http://127.0.0.1:8001",
        actor_id: str = "llm:crewai-agent",
        *,
        token: str | None = None,
        timeout: float = 10.0,
        tools: Iterable[str] | str | re.Pattern[str] | None = None,
        name_prefix: str = "",
    ) -> None:
        """``tools``: tool names, or a regex (``str`` or compiled) searched in the name.

        ``None`` gates every tool. Names are matched as CrewAI reports them
        (sanitized: lowercase, ``a-z0-9_``); ``name_prefix`` is added only to
        the name sent to the gate.
        """
        if not actor_id.startswith("llm:"):
            raise ValueError(f"actor_id must be the agent's own llm: id, got {actor_id!r}")
        self.gate_url = gate_url.rstrip("/")
        self.actor_id = actor_id
        self.token = token
        self.timeout = timeout
        self.name_prefix = name_prefix
        if tools is None or isinstance(tools, re.Pattern):
            self._pattern = tools
            self._names: frozenset[str] | None = None
        elif isinstance(tools, str):
            self._pattern = re.compile(tools)
            self._names = None
        else:
            self._pattern = None
            self._names = frozenset(sanitize_tool_name(t) for t in tools)
        # Blocked calls waiting for the post hook. CrewAI builds a new context for
        # the post hook but hands it the same tool_input dict, so that dict's
        # identity ties the two hooks to one call, per gate instance.
        self._blocked: dict[tuple[str, int], str] = {}

    def gates(self, tool_name: str) -> bool:
        if self._names is not None:
            return tool_name in self._names
        return self._pattern is None or bool(self._pattern.search(tool_name))

    # -- hooks ----------------------------------------------------------------

    def register(self) -> None:
        register_hook(InterceptionPoint.PRE_TOOL_CALL, self.before_tool_call)
        register_hook(InterceptionPoint.POST_TOOL_CALL, self.after_tool_call)

    def unregister(self) -> None:
        unregister_hook(InterceptionPoint.PRE_TOOL_CALL, self.before_tool_call)
        unregister_hook(InterceptionPoint.POST_TOOL_CALL, self.after_tool_call)
        self._blocked.clear()

    def before_tool_call(self, context: ToolCallHookContext) -> None:
        if not self.gates(context.tool_name):
            return None
        try:
            message = self.decide(context)
        except Exception as exc:  # noqa: BLE001 - CrewAI swallows hook errors (fail open)
            message = f"closegate: internal error in the CrewAI gate ({exc!r}); {context.tool_name} is blocked."
        if message is None:
            return None
        self._blocked[(context.tool_name, id(context.tool_input))] = message
        raise HookAborted(message, source="closegate")

    def after_tool_call(self, context: ToolCallHookContext) -> str | None:
        message = self._blocked.pop((context.tool_name, id(context.tool_input)), None)
        if message is not None and str(context.tool_result or "").startswith(BLOCKED_PREFIX):
            return message
        return None

    # -- the gate -------------------------------------------------------------

    def ask_gate(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST the call to the gate. Raises on any transport or protocol problem."""
        req = urllib.request.Request(
            self.gate_url + "/gate/tool-call",
            data=json.dumps(body, default=str).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "X-Actor-Id": self.actor_id},
        )
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - configured URL
            answer = json.loads(resp.read().decode())
        if not isinstance(answer, dict):
            raise ValueError("the gate's answer is not a JSON object")
        return answer

    def decide(self, context: ToolCallHookContext) -> str | None:
        """None when the call may run, else the message the agent sees."""
        name = context.tool_name
        session = getattr(context.crew, "id", None) or getattr(context.task, "id", None)
        body = {
            "tool_name": self.name_prefix + name,
            "tool_input": dict(context.tool_input or {}),
            "session_id": str(session) if session else None,
            "harness": "crewai",
        }
        try:
            answer = self.ask_gate(body)
        except urllib.error.HTTPError as exc:
            cause = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001 - any failure to get an answer blocks
            cause = str(exc) or type(exc).__name__
        else:
            decision = answer.get("decision")
            audit = f"audit row {answer.get('audit_id')}"
            if decision == "allow":
                return None
            if decision == "requires_human_approval":
                rid = answer.get("request_id")
                return (
                    f"closegate requires human approval for {name} {_cite(answer)} "
                    f"Request {rid}, {audit}. Stop and tell the user. A human other than you "
                    f"approves it on the gate host with: {answer.get('approve_command')} "
                    "After that, retry the identical call once. Do not run the approval "
                    "yourself or change the arguments to get under a rule."
                )
            if decision == "deny":
                return (
                    f"closegate denied {name} {_cite(answer)} ({audit}). This is the policy's "
                    "answer, not a transient error: do not retry it under a different framing; "
                    "tell the user which rule blocked it."
                )
            cause = f"unknown decision {decision!r}"
        return (
            f"closegate: the gate at {self.gate_url} could not be reached or gave no usable "
            f"answer ({cause}); {name} is blocked (fail closed). This is not a policy "
            "decision. Start the gate with `closegate-engine mcp serve --transport http`, "
            "then retry."
        )
