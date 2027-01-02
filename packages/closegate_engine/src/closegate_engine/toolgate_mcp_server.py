import logging
from fnmatch import fnmatchcase
from functools import partial

import anyio
from mcp.server import MethodMiddleware
from mcp.types import CallToolResult, TextContent

from .toolgate import ToolGateClient

logger = logging.getLogger(__name__)


class ClosegateToolGateMiddleware(MethodMiddleware):
    def __init__(
        self,
        gate_url,
        actor_resolver,
        tools=None,
        *,
        auth_token=None,
        timeout=10.0,
    ):
        self.gate_url = gate_url
        self.actor_resolver = actor_resolver
        self.tools = tools
        self.auth_token = auth_token
        self.timeout = timeout

    async def on_call_tool(self, ctx, params, call_next):
        tool_name = params.name
        tool_input = params.arguments or {}

        tool_use_id = str(ctx.request_id) if ctx.request_id is not None else None

        if self.tools is not None:
            if not any(fnmatchcase(tool_name, pattern) for pattern in self.tools):
                return await call_next(ctx, params)

        try:
            actor_id = self.actor_resolver()

            if not isinstance(actor_id, str) or not actor_id.strip():
                raise ValueError("Missing authenticated actor ID")

            client = ToolGateClient(
                self.gate_url,
                actor_id,
                auth_token=self.auth_token,
                timeout=self.timeout,
            )

            decision = await anyio.to_thread.run_sync(
                partial(
                    client.decide,
                    tool_name,
                    tool_input,
                    tool_use_id=tool_use_id,
                    harness="mcp-server",
                )
            )

            if decision.decision not in (
                "allow",
                "deny",
                "requires_human_approval",
            ):
                raise ValueError("Invalid Closegate decision")

            if not all(
                isinstance(value, str)
                for value in (
                    decision.reason,
                    decision.rule_text,
                    decision.rule_source,
                    decision.detail,
                )
            ):
                raise ValueError("Invalid Closegate response")

            if decision.decision == "requires_human_approval":
                if not isinstance(decision.request_id, str) or not decision.request_id.strip():
                    raise ValueError("Missing approval request ID")

        except Exception as exc:
            logger.warning(
                "closegate gate check failed for %s: %s",
                tool_name,
                type(exc).__name__,
            )
            return CallToolResult(
                is_error=True,
                content=[
                    TextContent(
                        type="text",
                        text="Closegate authorization failed. Tool blocked.",
                    )
                ],
            )

        if decision.decision == "allow":
            return await call_next(ctx, params)

        elif decision.decision == "deny":
            return CallToolResult(
                is_error=True,
                content=[
                    TextContent(
                        type="text",
                        text=(f"Tool denied: {decision.reason}. Rule: {decision.rule_text}"),
                    )
                ],
            )

        elif decision.decision == "requires_human_approval":
            return CallToolResult(
                is_error=True,
                content=[
                    TextContent(
                        type="text",
                        text=(
                            "Human approval required.\n"
                            f"Request ID: {decision.request_id}\n"
                            f"Reason: {decision.reason}\n"
                            f"Rule: {decision.rule_text}\n\n"
                            "Ask a human operator to approve this request "
                            "on the Closegate host using:\n"
                            "CLOSEGATE_ACTOR_ID=human:<their-id> "
                            "closegate-engine toolgate approve "
                            f"{decision.request_id} "
                            '--rationale "<why>"\n\n'
                            "Do not approve the request yourself. "
                            "After approval, retry the identical tool call once."
                        ),
                    )
                ],
            )

        return CallToolResult(
            is_error=True,
            content=[
                TextContent(
                    type="text",
                    text="Unknown Closegate decision. Tool blocked.",
                )
            ],
        )
