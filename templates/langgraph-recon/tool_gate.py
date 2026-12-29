"""Gate an agent's own LangChain tools through closegate before execution."""

from __future__ import annotations

import asyncio
import json
import math
import re
import warnings
from collections.abc import Collection
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import IPv4Address, IPv6Address, ip_address
from urllib.parse import urlsplit

from langchain.agents.middleware import AgentMiddleware, ToolCallRequest
from langchain_core.messages import ToolMessage


def _is_loopback(host: str) -> bool:
    """Accept localhost and literal loopback addresses without resolving DNS."""
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv4Address):
        return address.is_loopback
    return address == IPv6Address("::1")


class _GateHTTPError(HTTPException):
    """Carry only the status code, never the gate's response body."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class ClosegateToolGateMiddleware(AgentMiddleware):
    """Match original tool names before applying the gate's name prefix.

    Omit tools to gate every call. Supply a collection of exact names or a
    regular expression (string or compiled pattern) to gate selected tools.
    """

    def __init__(
        self,
        *,
        gate_url: str,
        actor_id: str,
        token: str | None = None,
        timeout: float = 10.0,
        tools: Collection[str] | re.Pattern[str] | None = None,
        name_prefix: str = "",
    ) -> None:
        if not actor_id.startswith("llm:") or not actor_id[4:].strip():
            raise ValueError("actor_id must start with llm: and identify the agent")
        if timeout is None or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        url = urlsplit(gate_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
            raise ValueError("gate_url must be an HTTP(S) base URL without credentials")
        if url.query or url.fragment:
            raise ValueError("gate_url must not contain a query or fragment")
        if token and url.scheme == "http" and not _is_loopback(url.hostname):
            raise ValueError("Bearer tokens require HTTPS except on loopback hosts")
        self._url = url
        self._headers = {"Content-Type": "application/json", "X-Actor-Id": actor_id}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        self._timeout = timeout
        self._tools = re.compile(tools) if isinstance(tools, str) else tools
        self._prefix = name_prefix
        if name_prefix and self._tools is not None and not isinstance(self._tools, re.Pattern):
            for name in self._tools:
                if name.startswith(name_prefix):
                    warnings.warn(
                        f"Tool {name!r} already starts with name_prefix {name_prefix!r}. "
                        "List unprefixed tool names in tools.",
                        stacklevel=2,
                    )

    def _matches(self, name: str) -> bool:
        if isinstance(self._tools, re.Pattern):
            return self._tools.search(name) is not None
        return self._tools is None or name in self._tools

    def _ask_gate(self, call: dict) -> dict:
        body = json.dumps(
            {
                "tool_name": self._prefix + call["name"],
                "tool_input": call["args"],
                "tool_use_id": call["id"],
                "harness": "langchain",
            },
            allow_nan=False,
        ).encode("utf-8")
        url = self._url
        connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
        # Use a direct connection. Never forward credentials or tool data to a redirect.
        with closing(connection(url.hostname, url.port, timeout=self._timeout)) as client:
            client.request("POST", url.path.rstrip("/") + "/gate/tool-call", body, self._headers)
            response = client.getresponse()
            if response.status != 200:
                raise _GateHTTPError(response.status)
            answer = json.loads(response.read())
        if not isinstance(answer, dict):
            raise ValueError("Invalid gate response")
        return answer

    def _check(self, request: ToolCallRequest) -> ToolMessage | None:
        call = request.tool_call
        name = call["name"]
        if not self._matches(name):
            return None

        # Only an explicit allow can release a matched call.
        message = f"Closegate could not be reached or returned an invalid response. {name} blocked."
        try:
            answer = self._ask_gate(call)
        except _GateHTTPError as exc:
            message = f"Closegate returned HTTP {exc.status}. {name} blocked."
            answer = {}
        except (OSError, HTTPException, ValueError, TypeError, OverflowError, RecursionError):
            # Keep arguments, credentials and server error bodies out of model messages.
            answer = {}

        decision = answer.get("decision")
        if decision == "allow":
            return None
        if decision == "deny":
            message = (
                f"Closegate denied {name}: {answer.get('rule_text')} "
                f"[{answer.get('rule_source')}] (audit row {answer.get('audit_id')}). "
                "Tell the user which rule blocked it. Do not retry under a different framing."
            )
        if decision == "requires_human_approval":
            rid = answer.get("request_id")
            command = answer.get("approve_command")
            if rid and command:
                message = (
                    f"Closegate: {name} is waiting for approval. Request {rid}, "
                    f"audit row {answer.get('audit_id')}. Stop and tell the user. "
                    f"A human other than you approves it on the gate host with: {command}. "
                    "After approval, retry the identical call once. Do not run the approval "
                    "yourself or change the arguments to get under a rule."
                )

        return ToolMessage(content=message, tool_call_id=call["id"], name=name, status="error")

    def wrap_tool_call(self, request, handler):
        blocked = self._check(request)
        if blocked is not None:
            return blocked
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        blocked = await asyncio.to_thread(self._check, request)
        if blocked is not None:
            return blocked
        return await handler(request)
