---
title: Agent framework integrations for closegate (MCP)
description: Working, smoke-tested examples that connect Claude Agent SDK, OpenAI Agents SDK, LangGraph, Google ADK, CrewAI and Mastra to the closegate MCP server, plus Slack HITL and SIEM export.
---

# Agent framework integrations

<div class="answer-box" markdown>
closegate is an MCP server, so any agent framework with an MCP client can
use it. The repository ships working examples for six frameworks, a Slack
approval loop and a SIEM export. Each one has a smoke test that runs
against the real server without an LLM API key.
</div>

| Integration | Mechanism used | Example | Smoke test |
|---|---|---|---|
| [Claude Agent SDK](agent-claude-agent-sdk.md) | `mcp_servers`, `allowed_tools`, `can_use_tool` | [`examples/claude-agent-sdk`](https://github.com/esploro-group/closegate/tree/main/examples/claude-agent-sdk) | CLI connects, tools listed, refusal, callback |
| [OpenAI Agents SDK](agent-openai-agents.md) | `MCPServerStdio`, `require_approval` | [`examples/openai-agents`](https://github.com/esploro-group/closegate/tree/main/examples/openai-agents) | full agent loop, scripted model |
| [LangGraph](agent-langgraph.md) | `langchain-mcp-adapters`, `HumanInTheLoopMiddleware` | [`templates/langgraph-recon`](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon) | full graph, scripted model |
| [Google ADK](agent-google-adk.md) | `McpToolset`, `require_confirmation` | [`examples/google-adk`](https://github.com/esploro-group/closegate/tree/main/examples/google-adk) | full runner, scripted model |
| [Pydantic AI](agent-pydantic-ai.md) | `WrapperToolset`, deferred approval | [Local journal](agent-pydantic-ai.md#wrap-the-tools) | scripted agent, loopback gate |
| [DSPy](#dspy) | `gate_tool` / `gate_tools` wrapping `dspy.Tool` | [DSPy snippet](#dspy) | `DummyLM` + fake gate (`tests/test_toolgate_dspy.py`) |
| [Haystack](#haystack) | `ConfirmationHook` with `ClosegateConfirmationStrategy` | [Haystack snippet](#haystack) | scripted Agent + fake gate (`tests/test_toolgate_haystack.py`) |
| [CrewAI](agent-crewai.md) | `MCPServerAdapter`, `before_tool_call` | [`examples/crewai`](https://github.com/esploro-group/closegate/tree/main/examples/crewai) | full crew, scripted model |
| [Mastra](agent-mastra.md) | `MCPClient`, Agent `beforeToolCall` hook | [`templates/mastra-recon`](https://github.com/esploro-group/closegate/tree/main/templates/mastra-recon) | tools listed and executed |
| [Slack HITL via webhook](slack-hitl-webhook.md) | escalation → outbox → `SlackNotifier` blocks | [`examples/slack-hitl-webhook`](https://github.com/esploro-group/closegate/tree/main/examples/slack-hitl-webhook) | local webhook receiver |
| [SIEM audit export](siem-audit-export.md) | `audit_events` → ECS-style JSON Lines | [`examples/siem-audit-export`](https://github.com/esploro-group/closegate/tree/main/examples/siem-audit-export) | unit tests + smoke |

Run every smoke test with `examples/run_smoke.sh`.

## Three rules every example follows

1. **Identity is bound by the transport.** Set `CLOSEGATE_ACTOR_ID`
   (stdio) or the `X-Actor-Id` header (HTTP). Tools never accept an
   `actor_id` argument.
2. **The framework's approval prompt doesn't replace the gate.** Each
   example pauses T1/T2 calls for a human on the client side. An approved
   call still runs through closegate's [policy gate](../concepts/the-policy-gate.md)
   under the agent's `llm:` identity. A match on an always-human account
   still comes back as `requires_human_approval` with verbatim
   `rule_text` and `rule_source`. The smoke tests check exactly this.
3. **Humans approve as themselves.** The final confirm is made by a
   `human:` actor through their own session (see the
   [Slack example](slack-hitl-webhook.md)), so segregation of duties holds.

## Tool tiers used for routing

| Tier | Tools | Suggested client handling |
|---|---|---|
| T0 | `generate_close_summary`, `investigate_exception`, `query_audit`, `list_pending_escalations`, `propose_match` | allow without prompting |
| T1 | `reject_match`, `flag_exception`, `escalate_match`, `resolve_escalation` | ask a human |
| T2 | `confirm_match` | ask a human; expect the gate to hold it anyway |

`run_recon_pass` is T0 but only accepts `engine:` actors, so the examples
run it through the operator CLI (`closegate-engine recon`).

## Launching the server

The `closegate-engine` package on PyPI can't be installed on its own yet,
because `closegate-policy` isn't published. Until it is, run the server
from a checkout:

```bash
uv run --directory /path/to/closegate closegate-engine mcp serve --transport stdio
```

Once both packages are published:

```bash
uvx closegate-engine mcp serve --transport stdio
```

## DSPy

Install the optional `dspy` extra (`dspy>=3.5,<4`). Because DSPy swallows exceptions raised in callbacks, `gate_tool` and `gate_tools` wrap each `dspy.Tool` directly so `allow` runs the tool, `requires_human_approval` / `deny` return a short status string to the model, and gate errors fail closed:

```python
import dspy
from closegate_engine.toolgate_dspy import gate_tools

def post_journal(account: str, amount: float) -> str:
    return f"posted {amount} to {account}"

tools = gate_tools(
    [dspy.Tool(post_journal)],
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:dspy-agent",
    name_prefix="mcp__ledger__",
)
react = dspy.ReAct("question -> answer", tools=tools)
```

## Haystack

Install the optional `haystack` extra (`uv sync --extra haystack` from this checkout).
Register a `ConfirmationHook` on the Agent's `before_tool` hook. The wildcard
applies the gate to every registered tool. Only an allow decision runs the
tool. A hold returns the approval request ID, a denial returns the rule and
audit ID, and a gate error blocks the call.

Haystack sends anonymous usage telemetry by default. Set `HAYSTACK_TELEMETRY_ENABLED=False` before starting your agent to [disable telemetry](https://docs.haystack.deepset.ai/docs/telemetry).

```python
from haystack.components.agents import Agent
from haystack.hooks.human_in_the_loop import ConfirmationHook

from closegate_engine.toolgate_haystack import ClosegateConfirmationStrategy

strategy = ClosegateConfirmationStrategy(
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:haystack-agent",
)
agent = Agent(
    chat_generator=chat_generator,
    tools=tools,
    hooks={"before_tool": [ConfirmationHook(confirmation_strategies={"*": strategy})]},
)
```

The DB must be seeded first (`closegate-engine seed` with the same
`CLOSEGATE_DB_PATH`). When you launch from outside the repo, point
`CLOSEGATE_SEED_DIR` at the repo's `seed/`.
