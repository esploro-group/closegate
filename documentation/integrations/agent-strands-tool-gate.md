---
title: Gate Strands Agents tools with closegate
description: Add ClosegateToolGate (a Strands InterventionHandler) to check POST /gate/tool-call before any tool runs, with fail-closed behavior and optional Confirm/resume support.
---

# Strands Agents tool-call gate

`ClosegateToolGate` is a Strands `InterventionHandler` (`examples/strands-tool-gate/closegate_strands.py`)
that checks `POST /gate/tool-call` before a Strands `Agent` runs a tool.

* `allow` -> `Proceed()`
* `deny` -> `Deny(reason="policy_denied: ...")`
* `requires_human_approval` -> `Deny(...)` by default, or `Confirm(prompt=..., evaluate=...)` when
  `wait_for_approval=True` so the run pauses and re-checks the gate on resume
* unreachable gate / HTTP error / unknown decision -> `Deny(...)` (fail closed, with
  `gate_unreachable` / `gate_http_error` distinct from policy denials)

`strands-agents` is kept as an optional extra (`strands`) and imported lazily.

## Setup

Start the closegate HTTP gate with the example tool-gate map:

```bash
CLOSEGATE_TOOL_GATE_MAP=examples/strands-tool-gate/tool-gate.yaml \
  closegate-engine mcp serve --transport http --host 127.0.0.1 --port 8001
```

Attach `ClosegateToolGate` to your Strands `Agent`:

```python
from closegate_strands import ClosegateToolGate
from strands import Agent

gate = ClosegateToolGate(
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:strands-agent",
    name_prefix="mcp__ledger__",
    tools=["post_journal", "create_payment"],
    wait_for_approval=True,
)
agent = Agent(tools=[post_journal, create_payment], interventions=[gate])
```

## Offline verification

Run the offline smoke test (no LLM keys or external network required):

```bash
uv run --project examples/strands-tool-gate --extra strands \
  python examples/strands-tool-gate/smoke_test.py
```

And the unit tests against a local stub HTTP gate:

```bash
pytest tests/test_strands_tool_gate.py -v
```
