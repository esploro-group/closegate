"""Optional Pydantic AI adapter for the Closegate tool-call gate."""

from collections.abc import Collection
from dataclasses import dataclass, field
from functools import partial
from http.client import HTTPException
from re import Pattern
from typing import Any

from anyio import to_thread
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ApprovalRequired
from pydantic_ai.toolsets import WrapperToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import to_jsonable_python

from .toolgate import ToolGateClient, ToolGateError

_UNAVAILABLE = "Closegate could not be reached or returned an invalid response. Tool not run."


@dataclass(kw_only=True)
class ClosegateToolGateToolset(WrapperToolset):
    """Check matching names before execution, including after framework approval."""

    gate_url: str
    actor_id: str
    token: str | None = field(default=None, repr=False)
    timeout: float = 10.0
    tools: Collection[str] | Pattern[str] | None = None
    name_prefix: str = ""

    def __post_init__(self) -> None:
        if not self.actor_id.startswith("llm:") or not self.actor_id[4:].strip():
            raise ValueError("actor_id must start with llm: and include a name")
        if isinstance(self.tools, str):
            self.tools = (self.tools,)

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext, tool: ToolsetTool
    ) -> Any:
        if self.tools is not None:
            matches = (
                self.tools.search(name) if isinstance(self.tools, Pattern) else name in self.tools
            )
            if not matches:
                return await super().call_tool(name, tool_args, ctx, tool)

        try:
            client = ToolGateClient(
                self.gate_url, self.actor_id, auth_token=self.token, timeout=self.timeout
            )
            decision = await to_thread.run_sync(
                partial(
                    client.decide,
                    self.name_prefix + name,
                    to_jsonable_python(tool_args),
                    session_id=ctx.run_id,
                    tool_use_id=ctx.tool_call_id,
                    harness="pydantic-ai",
                )
            )
        except (ToolGateError, HTTPException, OSError, KeyError, TypeError, ValueError):
            return _UNAVAILABLE

        if decision.decision == "allow":
            return await super().call_tool(name, tool_args, ctx, tool)
        if decision.decision == "deny":
            return f"Denied by Closegate: {decision.rule_text} ({decision.rule_source}, audit {decision.audit_id})"
        if decision.decision != "requires_human_approval" or not decision.request_id:
            return _UNAVAILABLE

        # A framework approval is a request to retry, never permission to skip the gate.
        payload = decision.to_payload()
        if ctx.tool_call_approved:
            return (
                f"Closegate approval still required for {decision.request_id}. "
                f"Ask a human reviewer to run: {payload['approve_command']}"
            )
        keys = ("request_id", "approve_command", "rule_text", "rule_source", "audit_id")
        raise ApprovalRequired(metadata={key: payload[key] for key in keys})
