---
title: Use closegate with CrewAI
description: Give a CrewAI agent closegate's MCP tools with crewai-tools' MCPServerAdapter and gate T1/T2 tools with a before_tool_call hook.
---

# CrewAI

Example: [`examples/crewai`](https://github.com/esploro-group/closegate/tree/main/examples/crewai)
(tested with `crewai` and `crewai-tools[mcp]` 1.15.52 on Python 3.12;
CrewAI requires Python < 3.14).

```python
@before_tool_call(tools=GATED_TOOLS)
def require_human(context):
    return None if APPROVER(context) else False   # False blocks the call

with MCPServerAdapter(StdioServerParameters(command="uv", args=[...], env={...}),
                      *EXPOSED_TOOLS, connect_timeout=60) as tools:
    Crew(agents=[Agent(..., tools=tools)], tasks=[...]).kickoff()
```

```bash
uv run --project examples/crewai python examples/crewai/agent.py       # needs OPENAI_API_KEY or CREWAI_LLM
uv run --project examples/crewai python examples/crewai/smoke_test.py  # keyless
```

`crewai-tools` installs a large dependency tree (about 900 MB in a fresh
virtualenv).

## Gate your crew's own tools

The hook above guards closegate's own MCP tools. To police the crew's **own**
tools, such as a ledger function or a payments API wrapped with `@tool`, use
`ClosegateToolGate` from
[`examples/crewai/closegate_crewai_gate.py`](https://github.com/esploro-group/closegate/blob/main/examples/crewai/closegate_crewai_gate.py).
It registers a CrewAI `PRE_TOOL_CALL` and a `POST_TOOL_CALL` hook and sends
each matching call to the tool-call gate, the same `POST /gate/tool-call` the
[Claude Code and Codex hook](agent-harnesses.md) uses. It needs only the
standard library and CrewAI.

```python
from closegate_crewai_gate import ClosegateToolGate

gate = ClosegateToolGate(
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:crewai-agent",        # must start with llm:; never read from the tool call
    tools=["post_journal", "create_payment"],  # or a regex; other tools never reach the gate
    name_prefix="mcp__ledger__",        # reuse a tool-gate map written for the harness hook
)
gate.register()      # gate.unregister() removes both hooks
crew.kickoff()
```

Start the gate with a tool-gate map (`CLOSEGATE_TOOL_GATE_MAP`, see
[agent harnesses](agent-harnesses.md)) and
`closegate-engine mcp serve --transport http`. Each call is sent with
`harness: "crewai"` and the crew's id as `session_id`; `token` and `timeout`
set the bearer token and the request timeout.

| Gate answer | What happens | What the agent sees |
|---|---|---|
| allow | the tool runs | the tool result |
| deny | blocked | closegate's `rule_text`, `rule_source` and audit row id |
| requires_human_approval | blocked | the request id and the `closegate-engine toolgate approve` command for a human; after approval the identical call runs once |
| unreachable, HTTP error, unknown decision | blocked (fail closed) | that the gate could not be reached, worded differently from a policy denial |

On a blocked call CrewAI hands the agent a fixed
`Tool execution blocked by hook` string and drops the hook's reason. It still
runs `POST_TOOL_CALL` hooks on a blocked call, so the post hook replaces that
string with closegate's answer. CrewAI swallows other exceptions from a hook
and lets the call run, so the pre hook turns any internal error into a block.
