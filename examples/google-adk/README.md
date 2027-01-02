# Google ADK + closegate

[`google-adk[mcp]`](https://pypi.org/project/google-adk/) (2.17 or later) using one
`McpToolset` over `StdioConnectionParams`, with
[`ClosegateAdkPlugin`](../../packages/closegate_engine/src/closegate_engine/toolgate_adk.py)
in front of every tool call:

- The plugin asks the tool-call gate about each call. [`tool-gate.yaml`](tool-gate.yaml)
  lets the read-only (T0) tools run and holds the T1/T2 tools for sign-off.
- For a held call ADK pauses with an `adk_request_confirmation` function call
  whose payload has the gate's request id as `approval_id`. A human approves
  that id with `closegate-engine toolgate approve`. The example then answers with a
  `FunctionResponse` carrying `{"confirmed": true, "payload": {"approval_id": ...}}`,
  ADK resumes the call, and the gate checks it again before it runs.

The `[mcp]` extra is required: without it, `google.adk.tools.mcp_tool`
exports nothing.

The agent runs as `llm:adk-agent`. At the terminal you are the reviewer, so
answering `y` records the approval as `human:controller`.

```bash
# needs GOOGLE_API_KEY (or Vertex AI credentials); model via ADK_MODEL
uv run --project examples/google-adk python examples/google-adk/agent.py

# keyless smoke test
uv run --project examples/google-adk python examples/google-adk/smoke_test.py
```

The smoke test runs `InMemoryRunner` with a scripted `BaseLlm`, approves the
held `confirm_match`, and checks that closegate's own policy still refuses it.
