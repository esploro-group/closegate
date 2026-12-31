"""Optional DSPy adapter for the Closegate tool-call gate."""

from __future__ import annotations

import inspect
from collections.abc import Collection, Iterable
from functools import partial
from http.client import HTTPException
from re import Pattern
from typing import TYPE_CHECKING, Any

from anyio import to_thread

from .toolgate import ToolDecision, ToolGateClient, ToolGateError

if TYPE_CHECKING:
    import dspy

_UNAVAILABLE = "Closegate could not be reached or returned an invalid response. Tool not run."


def _require_dspy() -> Any:
    try:
        import dspy as _dspy
    except ImportError as exc:  # pragma: no cover - optional extra
        raise ImportError(
            "dspy is required for closegate_engine.toolgate_dspy; "
            "install the optional 'dspy' extra (e.g. `uv sync --extra dspy`)."
        ) from exc
    return _dspy


def _validate_actor_id(actor_id: str) -> None:
    if not actor_id.startswith("llm:") or not actor_id[4:].strip():
        raise ValueError("actor_id must start with llm: and include a name")


def _format_blocked(decision: ToolDecision) -> str:
    if decision.decision == "deny":
        return f"denied: {decision.rule_text} ({decision.rule_source}, audit {decision.audit_id})"
    if decision.decision == "requires_human_approval" and decision.request_id:
        return f"held for approval: {decision.request_id}"
    return _UNAVAILABLE


def _decide(
    gate_url: str,
    actor_id: str,
    token: str | None,
    timeout: float,
    tool_name: str,
    kwargs: dict[str, Any],
) -> ToolDecision:
    client = ToolGateClient(gate_url, actor_id, auth_token=token, timeout=timeout)
    return client.decide(tool_name, kwargs, harness="dspy")


def gate_tool(
    tool: dspy.Tool | Any,
    *,
    gate_url: str,
    actor_id: str,
    token: str | None = None,
    timeout: float = 10.0,
    name_prefix: str = "",
) -> dspy.Tool:
    """Wrap a ``dspy.Tool`` so every sync or async call checks Closegate first."""
    _validate_actor_id(actor_id)
    dspy_mod = _require_dspy()
    target = tool if isinstance(tool, dspy_mod.Tool) else dspy_mod.Tool(tool)
    original_func = target.func
    gate_name = f"{name_prefix}{target.name}"

    if inspect.iscoroutinefunction(original_func):

        async def _gated_async(**kwargs: Any) -> Any:
            try:
                decision = await to_thread.run_sync(
                    partial(_decide, gate_url, actor_id, token, timeout, gate_name, kwargs)
                )
            except (ToolGateError, HTTPException, OSError, KeyError, TypeError, ValueError):
                return _UNAVAILABLE
            if decision.decision == "allow":
                return await original_func(**kwargs)
            return _format_blocked(decision)

        wrapped_func: Any = _gated_async
    else:

        def _gated_sync(**kwargs: Any) -> Any:
            try:
                decision = _decide(gate_url, actor_id, token, timeout, gate_name, kwargs)
            except (ToolGateError, HTTPException, OSError, KeyError, TypeError, ValueError):
                return _UNAVAILABLE
            if decision.decision == "allow":
                return original_func(**kwargs)
            return _format_blocked(decision)

        wrapped_func = _gated_sync

    return dspy_mod.Tool(
        wrapped_func,
        name=target.name,
        desc=target.desc,
        args=dict(target.args) if target.args is not None else None,
        arg_types=dict(target.arg_types) if target.arg_types is not None else None,
        arg_desc=dict(target.arg_desc) if target.arg_desc is not None else None,
    )


def gate_tools(
    tools: Iterable[dspy.Tool | Any],
    *,
    gate_url: str,
    actor_id: str,
    token: str | None = None,
    timeout: float = 10.0,
    tools_filter: Collection[str] | Pattern[str] | None = None,
    name_prefix: str = "",
) -> list[dspy.Tool]:
    """Wrap matching ``dspy.Tool`` objects with :func:`gate_tool`."""
    _validate_actor_id(actor_id)
    dspy_mod = _require_dspy()
    if isinstance(tools_filter, str):
        tools_filter = (tools_filter,)

    wrapped: list[dspy.Tool] = []
    for item in tools:
        target = item if isinstance(item, dspy_mod.Tool) else dspy_mod.Tool(item)
        if tools_filter is not None:
            matches = (
                bool(tools_filter.search(target.name))
                if isinstance(tools_filter, Pattern)
                else target.name in tools_filter
            )
            if not matches:
                wrapped.append(target)
                continue
        wrapped.append(
            gate_tool(
                target,
                gate_url=gate_url,
                actor_id=actor_id,
                token=token,
                timeout=timeout,
                name_prefix=name_prefix,
            )
        )
    return wrapped
