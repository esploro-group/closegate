"""Strands Agents InterventionHandler backed by closegate's tool-call gate.

Sends every matching Strands tool call to ``POST <gate>/gate/tool-call`` before
execution and maps closegate's decision to Strands' ``Proceed``, ``Deny``, or
``Confirm``:

* ``allow`` -> ``Proceed()``
* ``deny`` -> ``Deny(reason="policy_denied: ...")``
* ``requires_human_approval`` -> ``Deny(...)`` by default, or ``Confirm(...)``
  when ``wait_for_approval=True`` so the run pauses and re-checks the gate on
  resume.
* unreachable gate / HTTP error / unknown decision -> ``Deny(...)`` (fail
  closed, with ``gate_unreachable`` / ``gate_http_error`` distinct from policy
  denials).

``strands-agents`` is imported lazily so this module can be inspected without
having the optional ``strands`` extra installed. Standard library HTTP only.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import Any

try:
    from strands.interventions import InterventionHandler as _InterventionBase
except ImportError:  # pragma: no cover - optional extra
    _InterventionBase = object  # type: ignore[assignment,misc]

DEFAULT_GATE_URL = "http://127.0.0.1:8001"


def _require_strands_actions() -> tuple[Any, Any, Any]:
    try:
        from strands.interventions.actions import Confirm, Deny, Proceed
    except ImportError as exc:  # pragma: no cover - optional extra
        raise ImportError(
            "strands-agents is required to run ClosegateToolGate; "
            "install the optional 'strands' extra (e.g. `uv run --extra strands ...`)"
        ) from exc
    return Proceed, Deny, Confirm


def ask_gate(
    url: str,
    token: str,
    actor_id: str,
    body: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    """POST ``body`` to ``<url>/gate/tool-call`` and parse the JSON response."""
    req = urllib.request.Request(
        url.rstrip("/") + "/gate/tool-call",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "X-Actor-Id": actor_id},
    )
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured URL
        answer = json.loads(resp.read().decode("utf-8"))
    if not isinstance(answer, dict):
        raise ValueError("the gate's answer is not a JSON object")
    return answer


def _cite(answer: dict[str, Any]) -> str:
    out = (
        f'({answer.get("reason")}): "{answer.get("rule_text") or ""}" '
        f"[{answer.get('rule_source') or ''}]"
    )
    if answer.get("detail"):
        out += f" {answer['detail']}"
    return out


class ClosegateToolGate(_InterventionBase):
    """Strands ``InterventionHandler`` that checks ``POST /gate/tool-call``."""

    name = "closegate-tool-gate"
    on_error = "deny"

    def __init__(
        self,
        gate_url: str = DEFAULT_GATE_URL,
        actor_id: str = "llm:strands-agent",
        *,
        token: str | None = None,
        timeout: float = 10.0,
        tools: Iterable[str] | str | re.Pattern[str] | None = None,
        name_prefix: str = "",
        wait_for_approval: bool = False,
        session_id: str | None = None,
    ) -> None:
        if not actor_id.startswith("llm:"):
            raise ValueError(f"actor_id must start with 'llm:', got {actor_id!r}")
        self.gate_url = gate_url
        self.actor_id = actor_id
        self.token = token or ""
        self.timeout = float(timeout)
        self.name_prefix = name_prefix
        self.wait_for_approval = wait_for_approval
        self.session_id = session_id

        if tools is None:
            self._tool_names: set[str] | None = None
            self._tool_pattern: re.Pattern[str] | None = None
        elif isinstance(tools, re.Pattern):
            self._tool_names = None
            self._tool_pattern = tools
        elif isinstance(tools, str):
            self._tool_names = None
            self._tool_pattern = re.compile(tools)
        else:
            self._tool_names = set(tools)
            self._tool_pattern = None

    def _is_gated(self, tool_name: str) -> bool:
        if self._tool_names is not None:
            return tool_name in self._tool_names
        if self._tool_pattern is not None:
            return bool(self._tool_pattern.search(tool_name))
        return True

    def _build_body(self, tool_use: dict[str, Any]) -> dict[str, Any]:
        raw_name = str(tool_use.get("name") or "")
        raw_input = tool_use.get("input")
        return {
            "tool_name": f"{self.name_prefix}{raw_name}",
            "tool_input": raw_input if isinstance(raw_input, dict) else {},
            "session_id": self.session_id,
            "tool_use_id": tool_use.get("toolUseId"),
            "harness": "strands",
        }

    def _query_gate(self, body: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        tool_name = body["tool_name"]
        try:
            answer = ask_gate(self.gate_url, self.token, self.actor_id, body, self.timeout)
            return answer, None
        except urllib.error.HTTPError as exc:
            return None, (
                f"gate_http_error: closegate at {self.gate_url} refused the request "
                f"(HTTP {exc.code}); {tool_name} is blocked (fail closed)."
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on any transport/protocol error
            return None, (
                f"gate_unreachable: closegate at {self.gate_url} is unreachable or timed out "
                f"({exc}); {tool_name} is blocked (fail closed)."
            )

    async def before_tool_call(self, event: Any, **kwargs: Any) -> Any:
        Proceed, Deny, Confirm = _require_strands_actions()
        tool_use = getattr(event, "tool_use", None)
        if not isinstance(tool_use, dict) or not isinstance(tool_use.get("name"), str):
            return Deny(reason="invalid_tool_use: missing tool_use name (fail closed).")

        raw_name = tool_use["name"]
        if not self._is_gated(raw_name):
            return Proceed()

        body = self._build_body(tool_use)
        answer, err = await asyncio.to_thread(self._query_gate, body)
        if err is not None or answer is None:
            return Deny(reason=err or "gate_unreachable: unknown gate error (fail closed).")

        decision = answer.get("decision")
        audit = f"audit row {answer.get('audit_id')}"

        if decision == "allow":
            return Proceed()

        if decision == "deny":
            return Deny(reason=f"policy_denied: {raw_name} {_cite(answer)}, {audit}.")

        if decision == "requires_human_approval":
            rid = answer.get("request_id")
            approve_cmd = answer.get("approve_command") or (
                f"CLOSEGATE_ACTOR_ID=human:<their id> closegate-engine "
                f'toolgate approve {rid} --rationale "<why>"'
            )
            prompt = (
                f"requires_human_approval: {raw_name} {_cite(answer)} "
                f"Request {rid}, {audit}. Approve with: {approve_cmd}"
            )
            if not self.wait_for_approval:
                return Deny(reason=prompt)

            def _evaluate_resume(_response: Any) -> bool:
                resumed_answer, resumed_err = self._query_gate(body)
                if resumed_err is not None or resumed_answer is None:
                    return False
                return resumed_answer.get("decision") == "allow"

            return Confirm(prompt=prompt, evaluate=_evaluate_resume)

        return Deny(
            reason=f"unknown_decision: unexpected gate decision {decision!r} for {raw_name} "
            "(fail closed)."
        )
