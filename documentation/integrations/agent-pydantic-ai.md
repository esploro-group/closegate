# Pydantic AI

Install the optional adapter from a closegate checkout with
`uv sync --all-packages --extra pydantic-ai`. The base engine does not import
Pydantic AI. The example uses a local HTTP gate configured with
`examples/harness-hook/tool-gate.yaml`. Start it with a fresh test database.

```bash
export CLOSEGATE_DB_PATH="$(mktemp -d)/gate.db"
export CLOSEGATE_TOOL_GATE_MAP="$PWD/examples/harness-hook/tool-gate.yaml"
uv run --frozen closegate-engine mcp serve --transport http --port 8001
```

## Wrap the tools

This example uses a scripted model and an inert journal tool. No model API key
or ledger connection is needed. Run the Python snippets in the same interpreter.

```python
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, FunctionToolset
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from closegate_engine.toolgate_pydantic_ai import ClosegateToolGateToolset

def post_journal(lines: list[dict]) -> str:
    return "Simulated journal"

def script(messages, info):
    for part in messages[-1].parts:
        if isinstance(part, ToolReturnPart):
            return ModelResponse(parts=[TextPart(part.content)])
    lines = [
        {"account": "2010", "debit": 25000, "credit": 0},
        {"account": "1010", "debit": 0, "credit": 25000},
    ]
    return ModelResponse(parts=[ToolCallPart("post_journal", {"lines": lines})])

tools = ClosegateToolGateToolset(
    FunctionToolset([post_journal]),
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:journal-demo",
    name_prefix="mcp__ledger__",
)
agent = Agent(FunctionModel(script), toolsets=[tools],
              output_type=[str, DeferredToolRequests])
first = agent.run_sync("Simulate the journal")
assert isinstance(first.output, DeferredToolRequests)
call = first.output.approvals[0]
metadata = first.output.metadata[call.tool_call_id]
print(call.args, metadata)
```

Configure the actor and any bearer token in the host application. By default every
tool is checked. A collection of names or a compiled regular expression in
`tools=` selects names **before** prefixing. Unmatched tools run without a check.
Only use this filter for tools you explicitly intend to leave outside the gate.

## Record the human decision

The reviewer should inspect the pending request, arguments, rule and audit ID.
In a separate terminal using the same test database, substitute the reviewed
request ID and an appropriate rationale. Do not execute model-generated commands.

```bash
export CLOSEGATE_DB_PATH=/path/to/the/same/gate.db
CLOSEGATE_ACTOR_ID=human:controller uv run --frozen closegate-engine toolgate approve REQUEST_ID --rationale "Reviewed synthetic journal"
```

After approval, resume the original run.

```python
result = agent.run_sync(
    message_history=first.all_messages(),
    deferred_tool_results=DeferredToolResults(approvals={call.tool_call_id: True}),
)
print(result.output)
```

The adapter asks the gate again. Only an allow decision runs the tool.
If the request is still pending, the tool result identifies the approval
needed. A denial cites the policy and audit row. An unavailable gate stops the
call with a separate error. A consumed approval cannot authorize another journal.
Run `uv run --frozen pytest tests/test_toolgate_pydantic_ai.py -q` for the offline examples.
