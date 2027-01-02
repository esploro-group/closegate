---
title: Use closegate with Google ADK
description: Connect a Google Agent Development Kit agent to closegate with McpToolset and hold gated tools for sign-off with ClosegateAdkPlugin.
---

# Google ADK

Example: [`examples/google-adk`](https://github.com/esploro-group/closegate/tree/main/examples/google-adk)
(`google-adk[mcp]` 2.17 or later; the `[mcp]` extra is required).

```python
conn = StdioConnectionParams(server_params=StdioServerParameters(command="uv", args=[...], env={...}),
                             timeout=60)
agent = LlmAgent(name="closegate_recon", model="gemini-2.5-flash", instruction=...,
                 tools=[McpToolset(connection_params=conn, tool_filter=TOOLS)])
plugin = ClosegateAdkPlugin(gate_url="http://127.0.0.1:8001", actor_id="llm:adk-agent",
                            name_prefix="mcp__closegate__")
runner = InMemoryRunner(app=App(name="closegate_recon", root_agent=agent, plugins=[plugin]))
```

The plugin asks the [tool-call gate](agent-harnesses.md#google-adk-plugin) about
each call by name and arguments. A held call pauses with an
`adk_request_confirmation` function call whose payload has the gate's request
id as `approval_id`. After a human has run `closegate-engine toolgate approve
<approval_id>`, resume with a user message that carries a
`FunctionResponse(id=<that call id>, name="adk_request_confirmation",
response={"confirmed": True, "payload": {"approval_id": <approval_id>}})`.

```bash
uv run --project examples/google-adk python examples/google-adk/agent.py       # needs GOOGLE_API_KEY
uv run --project examples/google-adk python examples/google-adk/smoke_test.py  # keyless
```
