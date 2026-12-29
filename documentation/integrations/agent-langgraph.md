---
title: Use closegate with LangGraph
description: Load closegate's MCP tools with langchain-mcp-adapters and pause gated calls with LangChain's HumanInTheLoopMiddleware on a LangGraph agent.
---

# LangGraph

Template: [`templates/langgraph-recon`](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon)
(tested with `langchain-mcp-adapters` 0.3.2, `langchain` 1.6, `langgraph` 1.3.3).

```python
tools = await MultiServerMCPClient({"closegate": {
    "transport": "stdio", "command": "uv", "args": [...],
    "env": {"CLOSEGATE_ACTOR_ID": "llm:langgraph-demo", ...},
}}).get_tools()

agent = create_agent(model, tools=tools, middleware=[
    HumanInTheLoopMiddleware(interrupt_on={t: {"allowed_decisions": ["approve", "reject"]}
                                           for t in GATED_TOOLS}),
], checkpointer=InMemorySaver())

result = await agent.ainvoke({"messages": [("user", task)]}, config)
while "__interrupt__" in result:
    decisions = [decide(r) for r in result["__interrupt__"][0].value["action_requests"]]
    result = await agent.ainvoke(Command(resume={"decisions": decisions}), config)
```

```bash
uv run --project templates/langgraph-recon python templates/langgraph-recon/main.py       # needs a key
uv run --project templates/langgraph-recon python templates/langgraph-recon/smoke_test.py  # keyless
```

This template replaces an earlier version that launched the server with
`uvx closegate-engine`, which can't be installed from PyPI yet.

## Gate your agent's own tools

If your agent calls a ledger function such as `post_journal`, use
`ClosegateToolGateMiddleware` to check the call before the function runs.
The middleware lives in `templates/langgraph-recon/tool_gate.py`. LangChain
stays in the template's dependencies.

For a local demo, start the HTTP gate from the repository root in a separate
terminal. Use a temporary database and the example ledger rules.

```bash
export CLOSEGATE_DB_PATH="$(mktemp -d)/gate.db"
export CLOSEGATE_TOOL_GATE_MAP="$PWD/examples/harness-hook/tool-gate.yaml"
uv run --frozen closegate-engine mcp serve --transport http --host 127.0.0.1 --port 8001
```

In the template, use your chat model and a LangChain tool named `post_journal`
that accepts `lines` and `memo`. If the server requires a bearer token, set
`CLOSEGATE_MCP_AUTH_TOKEN` in the agent's environment too.

```python
import os

from langchain.agents import create_agent
from tool_gate import ClosegateToolGateMiddleware

gate = ClosegateToolGateMiddleware(
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:langgraph-demo",
    token=os.getenv("CLOSEGATE_MCP_AUTH_TOKEN"),
    timeout=10.0,
    tools=["post_journal"],
    name_prefix="mcp__ledger__",
)
agent = create_agent(model, tools=[post_journal], middleware=[gate])
```

Put the gate **last** in `middleware=[...]` so it checks the final arguments
and every retry passes through the gate again.

Set `timeout` to a positive, finite number of seconds. If you supply a bearer
token, use HTTPS. Plain HTTP with a token is accepted only for `localhost`,
addresses in `127.0.0.0/8` and `::1`. Other HTTP hosts raise `ValueError`
when you create the middleware.

Set the `llm:` identity in your application. The model cannot supply it as a
tool argument. The middleware matches names or a regular expression before
adding the prefix. Here it sends `mcp__ledger__post_journal` to
`POST /gate/tool-call` with `harness="langchain"`. Other tools run without
contacting the gate. Omit `tools` to check every tool. A name in the list
that already starts with `name_prefix` triggers a warning.

Every blocked call returns a `ToolMessage` with `status="error"`, including
calls waiting for human approval. For a non-200 response the message includes
the HTTP status code and omits the response body.

- **Allow** runs the tool.
- **Deny** returns a `ToolMessage` with the rule text, rule source and audit row ID.
- **Waiting for approval** returns a `ToolMessage` with the request ID and
  approval command. A human reviews the request and runs the command against
  the same database outside the agent. The same actor can retry the identical
  call once per approval.
- **Gate unavailable** blocks the call and returns a separate message. HTTP
  errors and unknown decisions also block execution.

The keyless smoke test above runs this flow with a scripted model, an
in-memory ledger tool and a temporary gate on loopback.
