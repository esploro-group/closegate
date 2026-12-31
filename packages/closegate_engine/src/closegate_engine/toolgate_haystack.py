"""Optional Haystack confirmation strategy for the Closegate tool-call gate."""

from __future__ import annotations

from functools import partial
from http.client import HTTPException
from typing import TYPE_CHECKING, Any

from anyio import to_thread

from .toolgate import _UNAVAILABLE, ToolGateClient, _format_blocked, _validate_actor_id

if TYPE_CHECKING:
    from haystack.hooks.human_in_the_loop import ToolExecutionDecision


class ClosegateConfirmationStrategy:
    """Check the Closegate gate before Haystack runs a tool call."""

    def __init__(
        self,
        *,
        gate_url: str,
        actor_id: str,
        token: str | None = None,
        timeout: float = 10.0,
        name_prefix: str = "",
    ) -> None:
        _validate_actor_id(actor_id)
        try:
            from haystack.hooks.human_in_the_loop import ToolExecutionDecision
        except ImportError as exc:
            raise ImportError(
                "haystack-ai is required for closegate_engine.toolgate_haystack. "
                "Install the optional 'haystack' extra (e.g. `uv sync --extra haystack`)."
            ) from exc

        self._decision_type = ToolExecutionDecision
        self._client = ToolGateClient(gate_url, actor_id, auth_token=token, timeout=timeout)
        self._name_prefix = name_prefix

    def run(
        self,
        *,
        tool_name: str,
        tool_description: str,
        tool_params: dict[str, Any],
        tool_call_id: str | None = None,
        confirmation_strategy_context: dict[str, Any] | None = None,
    ) -> ToolExecutionDecision:
        """Return a decision for the original tool name, call ID and arguments."""
        execute = False
        try:
            decision = self._client.decide(
                f"{self._name_prefix}{tool_name}",
                tool_params,
                tool_use_id=tool_call_id,
                harness="haystack",
            )
        except (HTTPException, OSError, KeyError, TypeError, ValueError):
            feedback = _UNAVAILABLE
        else:
            execute = decision.decision == "allow"
            feedback = None if execute else _format_blocked(decision)

        return self._decision_type(
            tool_name=tool_name,
            execute=execute,
            tool_call_id=tool_call_id,
            feedback=feedback,
            final_tool_params=tool_params if execute else None,
        )

    async def run_async(
        self,
        *,
        tool_name: str,
        tool_description: str,
        tool_params: dict[str, Any],
        tool_call_id: str | None = None,
        confirmation_strategy_context: dict[str, Any] | None = None,
    ) -> ToolExecutionDecision:
        """Check the gate off Haystack's event loop."""
        return await to_thread.run_sync(
            partial(
                self.run,
                tool_name=tool_name,
                tool_description=tool_description,
                tool_params=tool_params,
                tool_call_id=tool_call_id,
                confirmation_strategy_context=confirmation_strategy_context,
            )
        )
