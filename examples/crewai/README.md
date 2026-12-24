# CrewAI + closegate

[`crewai`](https://pypi.org/project/crewai/) and `crewai-tools[mcp]` (both tested
with 1.15.52, on Python 3.12; CrewAI requires Python < 3.14) using
`crewai_tools.MCPServerAdapter`:

- `MCPServerAdapter(StdioServerParameters(...), *tool_names, connect_timeout=60)`
  spawns closegate and returns CrewAI tools, filtered to the reconciliation
  tools.
- `@before_tool_call(tools=[T1/T2 tools])` registers a hook. It returns
  `False` to block a call unless `APPROVER` says yes; the default approver
  asks at the terminal.

The agent runs as `llm:crewai-agent`. Heads-up: `crewai-tools` installs a
large dependency tree (about 900 MB in a fresh venv).

```bash
# needs OPENAI_API_KEY, or set CREWAI_LLM to another provider's model
uv run --project examples/crewai python examples/crewai/agent.py

# keyless smoke test
uv run --project examples/crewai python examples/crewai/smoke_test.py
```

The smoke test runs `Crew.kickoff()` with a scripted `BaseLLM` that writes
ReAct steps. The hook blocks the first `confirm_match` and approves the
second, and the test checks that closegate still refuses the approved one.

## Gate the crew's own tools

`closegate_crewai_gate.py` has `ClosegateToolGate`, which sends each call to
the tools you name to closegate's tool-call gate (`POST /gate/tool-call`)
before it runs. See
[Gate your crew's own tools](../../documentation/integrations/agent-crewai.md#gate-your-crews-own-tools).
The smoke test runs it against a real gate on 127.0.0.1.
