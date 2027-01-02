"""Optional Google ADK plugin for the Closegate tool-call gate."""

from __future__ import annotations

from functools import partial
from http.client import HTTPException
from typing import Any

from anyio import to_thread

try:
    from google.adk.plugins.base_plugin import BasePlugin
    from google.adk.tools.base_tool import BaseTool
    from google.adk.tools.tool_context import ToolContext
except ImportError as exc:
    raise ImportError(
        "google-adk is required for closegate_engine.toolgate_adk. "
        "Install the optional 'google-adk' extra (e.g. `uv sync --extra google-adk`)."
    ) from exc

from .toolgate import _UNAVAILABLE, ToolGateClient, _format_blocked, _validate_actor_id


class ClosegateAdkPlugin(BasePlugin):
    """Check the Closegate gate before ADK runs any tool.

    A held call becomes an ADK confirmation request whose payload carries the gate's
    request id as ``approval_id``. Confirming it is a request to retry, never permission
    to skip the gate: the identical call is checked again, and runs only once a human has
    approved that id with ``closegate-engine toolgate approve``.
    """

    def __init__(
        self,
        *,
        gate_url: str,
        actor_id: str,
        token: str | None = None,
        timeout: float = 10.0,
        name_prefix: str = "",
        name: str = "closegate",
    ) -> None:
        super().__init__(name=name)
        _validate_actor_id(actor_id)
        self._client = ToolGateClient(gate_url, actor_id, auth_token=token, timeout=timeout)
        self._name_prefix = name_prefix

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        """Return ``None`` to run the tool, or the response ADK uses instead."""
        # Kept in session state, so a resume in another process still finds the id.
        state_key = f"closegate_approval:{tool_context.function_call_id}"
        held_id = tool_context.state.get(state_key)
        confirmation = tool_context.tool_confirmation
        if held_id is not None:
            if confirmation is None:
                return {"error": f"closegate denied: no confirmation for {held_id}"}
            if not confirmation.confirmed:
                return {"error": f"closegate denied: the reviewer rejected {held_id}"}
            payload = confirmation.payload
            if not isinstance(payload, dict) or payload.get("approval_id") != held_id:
                return {"error": f"closegate denied: the confirmation is not for {held_id}"}

        try:
            decision = await to_thread.run_sync(
                partial(
                    self._client.decide,
                    f"{self._name_prefix}{tool.name}",
                    tool_args,
                    session_id=tool_context.session.id,
                    tool_use_id=tool_context.function_call_id,
                    harness="google-adk",
                )
            )
        except (HTTPException, OSError, KeyError, TypeError, ValueError):
            return {"error": _UNAVAILABLE}

        if decision.decision == "allow":
            return None
        if decision.decision == "deny":
            return {"error": f"closegate {_format_blocked(decision)}"}
        if decision.decision != "requires_human_approval" or not decision.request_id:
            return {"error": _UNAVAILABLE}

        approval_id = decision.request_id
        approve_command = decision.to_payload()["approve_command"]
        if confirmation is not None:
            # ADK resumes a call once, so it cannot be paused again here.
            return {
                "error": f"closegate approval still required for {approval_id}. "
                f"Ask a human reviewer to run: {approve_command}"
            }
        tool_context.state[state_key] = approval_id
        tool_context.request_confirmation(
            hint=f"{decision.rule_text} ({decision.rule_source}) "
            f"Before confirming, a human reviewer runs: {approve_command}",
            payload={"approval_id": approval_id},
        )
        # As for ADK's own confirmations: without it the model is called again at once.
        tool_context.actions.skip_summarization = True
        return {"status": "pending approval", "approval_id": approval_id}
