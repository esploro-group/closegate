---
title: closegate for AI architects — the policy chokepoint for finance agents
description: Architecture overview for LLM engineers wiring closegate as the policy gate for agentic finance workflows. MCP-as-contract, gate pattern, model-agnostic design, eval harness, threat model.
---

# closegate for AI architects

<div class="answer-box" markdown>
You're building an AI agent that touches finance systems and you need a policy
chokepoint that enforces SoD, materiality, HITL, and audit — without locking
yourself into a specific LLM, framework, or vendor. closegate is that
chokepoint, shipped as an MCP server. The gate runs server-side; your agent
calls tools, the gate decides, the audit log records. Drop-in compatible with
LangGraph, Mastra, Claude Agent SDK, and any other MCP client.
</div>

## What this section covers

This is the AI-architect-specific entry point. If you're evaluating closegate
as the policy chokepoint for an agentic workflow, these are the eight
documents you want to read first:

| Page | Read it when |
|---|---|
| [MCP as contract](mcp-as-contract.md) | Deciding whether to use MCP or call closegate as a direct Python SDK |
| [The policy gate pattern](policy-gate-pattern.md) | Designing your own gate; understanding what closegate's gate enforces |
| [Model-agnostic design](model-agnostic-design.md) | Swapping Claude ↔ GPT ↔ Gemini ↔ local model in your agent |
| [Eval harness](eval-harness.md) | Measuring agent accuracy, policy enforcement, adversarial robustness, latency |
| [Threat model summary](threat-model-summary.md) | Prompt injection, tool poisoning, vendor-bank-change attacks, exfiltration |
| [Integration patterns](integration-patterns.md) | LangGraph, Mastra, Claude Agent SDK, LangChain, raw MCP — concrete examples |
| [vs frameworks](vs-frameworks.md) | When to use closegate vs ag2, Mastra, LangGraph alone, or a homegrown gate |

## The four pillars (architect-eye view)

| Pillar | Why an architect cares |
|---|---|
| **MCP server** | Your LLM calls tools through the standard [Model Context Protocol](https://modelcontextprotocol.io). Zero vendor lock-in: works with Claude, GPT, Gemini, Llama, any MCP-capable client. The server runs as a process or container; tools are tier-annotated. |
| **Policy gate** | Single chokepoint every state-changing call passes through. Encodes [segregation-of-duties](../concepts/segregation-of-duties.md), [materiality](../concepts/materiality.md), [tier-routing](../concepts/what-we-automate.md), and refuses bad calls server-side — the gate decides; the agent can't argue. |
| **Audit log** | Append-only SQLite (or Postgres) table with `BEFORE UPDATE` / `BEFORE DELETE` triggers. Verbatim policy rule + JSON-pointer source per decision. Replayable: an auditor can reconstruct *why* the agent did what it did, six months later. |
| **Eval harness** | Four-dimension continuous eval (matching accuracy, policy enforcement, adversarial robustness, latency). Drops into CI. Your audit committee gets numbers; SOC 2 maps it as a monitoring control. |

## A 5-minute quickstart

```bash
# 1. Spawn the MCP server (or let Claude Desktop / Cursor / Mastra do it for you).
CLOSEGATE_ACTOR_ID=llm:my-agent \
  uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" \
  closegate-engine mcp serve --transport stdio

# 2. From any MCP client, list tools
# You'll see 19 tier-annotated tools: run_recon_pass (T0), propose_match (T0),
# confirm_match (T2, requires distinct human actor), ap_submit_payment_run (T3,
# requires dual SoD), etc.

# 3. Call a tool from your agent (LangGraph example)
from langchain_mcp_adapters.client import MultiServerMCPClient

client = MultiServerMCPClient({
    "closegate": {
        "command": "uvx",
        "args": ["closegate-engine", "mcp", "serve", "--transport", "stdio"],
        "transport": "stdio",
        "env": {"CLOSEGATE_ACTOR_ID": "llm:my-recon-agent"},
    },
})
tools = await client.get_tools()
# Bind to a ReAct agent, LangGraph state machine, or whatever your framework
# wants — the gate decides what each call can do.
```

See [`templates/langgraph-recon/`](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon)
and [`templates/mastra-recon/`](https://github.com/esploro-group/closegate/tree/main/templates/mastra-recon)
for end-to-end working examples.

## What you *don't* get (and why)

- **A model.** closegate is BYO-LLM. We test with Claude Sonnet 4.6, but the
  protocol is MCP — bring whatever model your team trusts. See
  [model-agnostic design](model-agnostic-design.md).
- **A UI.** The bundled Vue workspace is a reference HITL surface; in
  production you wire approvals through Slack, Teams, your inbox, or your
  own ticketing system. See [HITL approvals](../concepts/hitl-approvals.md).
- **Opinions about your LLM framework.** LangGraph, Mastra, Claude Agent
  SDK, LangChain, AutoGen, your own loop — all of them work. closegate is
  the chokepoint *between* the agent and the systems of record.

## Where to go next

- New to MCP? [MCP as contract](mcp-as-contract.md) explains why we picked it.
- New to closegate? Skim [the policy gate](../concepts/the-policy-gate.md) first.
- Building with LangGraph / Mastra? Jump to [integration patterns](integration-patterns.md).
- Evaluating against existing frameworks? See [vs frameworks](vs-frameworks.md).

## Related

- [Architecture at a glance](../for-engineers/architecture-at-a-glance.md) — same overview, engineering-team-flavored
- [MCP tools reference](../reference/mcp-tools.md) — every tool, every argument, every tier annotation
- [`closegate_policy`](https://github.com/esploro-group/closegate/tree/main/packages/closegate_policy) — the gate package, importable without the engine
