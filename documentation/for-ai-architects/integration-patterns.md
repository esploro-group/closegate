---
title: Integration patterns — LangGraph, Mastra, Claude Agent SDK with closegate
description: Concrete code patterns for wiring closegate's MCP server into LangGraph, Mastra, Claude Agent SDK, LangChain, and raw MCP clients. Working templates ship in the templates/ directory.
---

# Integration patterns

<div class="answer-box" markdown>
closegate's MCP server is framework-agnostic. Five integration patterns
ship in this repo as working templates: LangGraph (Python), Mastra
(TypeScript), Claude Agent SDK, LangChain, and raw MCP (any client). All
five route every tool call through the same server-side policy gate; only
the orchestration layer differs.
</div>

## Pattern 1 — LangGraph (Python)

**When to use.** You're building a Python-stack finance agent with explicit
state-machine orchestration. LangGraph's checkpoint store gives you
durable agent state across HITL waits.

**Wiring:**

```python
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.prebuilt import create_react_agent
from langchain_anthropic import ChatAnthropic

client = MultiServerMCPClient({
    "closegate": {
        "command": "uvx",
        "args": ["closegate-engine", "mcp", "serve", "--transport", "stdio"],
        "transport": "stdio",
        "env": {
            "CLOSEGATE_ACTOR_ID": "llm:langgraph-recon",
            "CLOSEGATE_DB_PATH": "/var/closegate/recon.db",
        },
    },
})
tools = await client.get_tools()
agent = create_react_agent(ChatAnthropic(model="claude-sonnet-4-6"), tools=tools)
```

**Working template:** [`templates/langgraph-recon/`](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon)

## Pattern 2 — Mastra (TypeScript)

**When to use.** You're building a TypeScript-stack finance agent, often
embedded in a Next.js / Astro / Remix app. Mastra's workflow primitive
plays well with Vercel-style deployments.

**Wiring:**

```ts
import { MCPClient } from "@mastra/mcp";
import { Agent } from "@mastra/core/agent";
import { anthropic } from "@ai-sdk/anthropic";

const mcp = new MCPClient({
  servers: {
    closegate: {
      command: "uvx",
      args: ["--from", "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine",
             "closegate-engine", "mcp", "serve", "--transport", "stdio"],
      env: {
        CLOSEGATE_ACTOR_ID: "llm:mastra-recon",
        CLOSEGATE_DB_PATH: "/var/closegate/recon.db",
      },
    },
  },
});
const tools = await mcp.listTools();

const agent = new Agent({
  name: "recon-orchestrator",
  model: anthropic("claude-sonnet-4-6"),
  tools,
});
```

**Working template:** [`templates/mastra-recon/`](https://github.com/esploro-group/closegate/tree/main/templates/mastra-recon)

## Pattern 3 — Claude Agent SDK

**When to use.** You want the tightest Anthropic-native experience. The
Claude Agent SDK supports MCP servers natively and handles HITL flows via
its built-in `request_user_confirmation` primitive.

**Wiring:**

```python
from anthropic import Anthropic
from anthropic.types.beta import BetaToolUseBlock

client = Anthropic()
response = client.messages.create(
    model="claude-sonnet-4-6",
    max_tokens=4096,
    tools=[{"type": "mcp", "server": {
        "command": "uvx",
        "args": ["closegate-engine", "mcp", "serve", "--transport", "stdio"],
        "env": {"CLOSEGATE_ACTOR_ID": "llm:claude-sdk-recon"},
    }}],
    messages=[...],
)
```

Tool calls flow through closegate's gate just like the other patterns; the
Anthropic SDK handles transport. HITL waits manifest as agent-side pauses
that you wire to your UI (Slack, Teams, your own dashboard).

## Pattern 4 — LangChain (legacy ReAct)

**When to use.** You have an existing LangChain ReAct agent and want to
add a finance-specific policy gate. LangChain doesn't have first-class
MCP support, but `langchain-mcp-adapters` bridges the gap.

```python
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain.agents import initialize_agent, AgentType

# Same client setup as LangGraph...
tools = await client.get_tools()
agent = initialize_agent(
    tools=tools,
    llm=ChatAnthropic(model="claude-sonnet-4-6"),
    agent=AgentType.OPENAI_FUNCTIONS,
)
```

LangChain isn't recommended for new closegate integrations — LangGraph
(same maintainers) has cleaner ergonomics for HITL flows. But it works if
you're migrating from existing code.

## Pattern 5 — raw MCP (any client)

**When to use.** You don't want a framework — just call MCP tools directly.

```python
from mcp.client.stdio import stdio_client
from mcp.client.session import ClientSession

async with stdio_client({
    "command": "uvx",
    "args": ["closegate-engine", "mcp", "serve", "--transport", "stdio"],
    "env": {"CLOSEGATE_ACTOR_ID": "llm:custom-orchestrator"},
}) as (read, write):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        result = await session.call_tool("run_recon_pass", {})
```

This is the lowest-level pattern. The official [`mcp` Python SDK](https://github.com/modelcontextprotocol/python-sdk)
gives you full control over tool selection, retries, and transport.

## What changes per pattern

| Concern | LangGraph | Mastra | Claude Agent SDK | LangChain | Raw MCP |
|---|---|---|---|---|---|
| Language | Python | TypeScript | Python | Python | Any (SDKs exist for Python, TS, Go) |
| Durable state | Built-in checkpoint store | Built-in workflow runs | Anthropic-managed | External (Redis, etc.) | DIY |
| HITL primitive | Interrupt + resume | Workflow pause | `request_user_confirmation` | Custom | Custom |
| Streaming | Yes | Yes | Yes | Partial | Yes |
| Best for | Complex multi-step closes | Web-app embedded agents | Anthropic-first | Legacy integrations | Lowest-overhead |

## What stays the same regardless of pattern

- **closegate's MCP server.** One process, one policy.yaml, one audit log.
- **The 19 tools and their tier annotations.** The gate decides; the agent doesn't.
- **The actor identity convention.** `CLOSEGATE_ACTOR_ID` set at connection
  time; SoD enforced server-side. Re-use the same actor across patterns at
  your own risk (it elides SoD differences between agent instances).
- **The audit log.** Every tool call → one row, regardless of caller.

## Going further

- [MCP as contract](mcp-as-contract.md) — the design rationale
- [Model-agnostic design](model-agnostic-design.md) — swapping LLMs across patterns
- [vs frameworks](vs-frameworks.md) — choosing between LangGraph / Mastra / Claude Agent SDK
- [Template submission checklist](https://github.com/esploro-group/closegate/blob/main/docs/template-submission-checklist.md) — contributing a new pattern
