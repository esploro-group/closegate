---
title: Model-agnostic design — using closegate with Claude, GPT, Gemini, or local models
description: closegate is BYO-LLM by design. The policy gate, audit log, and HITL envelopes run server-side via MCP, so swapping models is a configuration change, not a refactor.
---

# Model-agnostic design

<div class="answer-box" markdown>
closegate ships zero model-specific code in its gate, audit, or HITL paths.
Every model interaction happens in the agent layer (your code or the bundled
`closegate-agent` reference). The MCP server doesn't care whether the caller
is Claude Sonnet 4.6, GPT-5, Gemini Pro, or a local Llama. Swapping models is
a one-line config change in your agent; the gate, audit log, and eval harness
don't move.
</div>

## What "model-agnostic" actually means here

| Layer | Model-aware? |
|---|---|
| Policy gate (`closegate_policy.gate`) | **No.** Pure Python rule evaluation. |
| Audit log writers | **No.** Decimal-safe, deterministic. |
| FSM transitions | **No.** Declarative state machines. |
| MCP tools | **No.** Tools take typed arguments; how you got them is your problem. |
| HITL approval envelopes | **No.** Server-side SoD enforcement against actor IDs. |
| `closegate-agent` reference | **Yes.** Uses Claude by default; swap via env var. |
| Eval harness adversarial dimension | **Yes.** Issues prompts to whichever model you point it at. |

If you're using closegate from your own LangGraph / Mastra / LangChain code,
the only model-aware code is *yours*. closegate provides the contract; you
provide the brain.

## The contract: MCP tool calls

Your agent's loop looks like this regardless of which model you use:

```python
# 1. Tell your model what tools are available.
tools = await mcp_client.get_tools()

# 2. Loop: model emits tool calls → MCP server executes → gate decides.
while not done:
    response = model.chat(
        messages=conversation,
        tools=tools,             # Standard tool-use schema; model-portable.
    )
    for tool_call in response.tool_calls:
        result = await mcp_client.call_tool(tool_call.name, tool_call.arguments)
        # The gate already decided. If result is an error, the gate refused.
        conversation.append(...)
```

The `tools=` parameter shape is standardized across Anthropic, OpenAI,
Google, and most major LLM providers (often called "function calling" or
"tool use"). The MCP adapter for your chosen framework maps closegate's MCP
tools into the model-native tool schema.

## Concrete swaps

### Swap Claude → GPT-5

```python
# Before
from anthropic import Anthropic
llm = Anthropic()
response = llm.messages.create(model="claude-sonnet-4-6", tools=tools, ...)

# After
from openai import OpenAI
llm = OpenAI()
response = llm.responses.create(model="gpt-5", tools=tools, ...)
```

The `tools=` list is the same; closegate's MCP server is the same; the
audit log captures the same decisions. Only the actor identity changes
(`llm:claude-recon-agent` → `llm:gpt5-recon-agent`) so SoD checks remain
meaningful.

### Swap to Gemini

The `langchain-mcp-adapters` (or `mastra-mcp`) package abstracts the
tool-schema translation. Wire Gemini via its native LangChain integration;
the MCP tools surface identically.

### Swap to a local model (Llama, Mistral)

Use [Ollama](https://ollama.com) or [vLLM](https://github.com/vllm-project/vllm)
with an MCP-aware client (Claude Agent SDK supports OpenAI-compatible
endpoints; LangGraph supports anything LangChain supports).

Local models work *if* they have reliable tool-use. As of 2026, Llama 3.3
70B and Mistral Large 2 are usable; smaller open models still hallucinate
tool arguments under load. The eval harness measures this — see
[adversarial robustness](eval-harness.md).

## How identity stays meaningful across models

Every closegate tool call carries an `actor_id` set by the MCP client at
connection time (via `CLOSEGATE_ACTOR_ID` env var or the equivalent
config). The actor table records:

- `actor_id` — stable per-process identity (`llm:claude-recon-agent`)
- `kind` — `llm`, `human`, or `engine`
- `display_name` — UX label for the audit log

When you swap models, **change the actor_id**. This preserves SoD: an LLM
proposing a match yesterday (`llm:claude-...`) can't confirm its own match
today (`llm:gpt5-...`) — they're different actor identities, and the gate
sees them as such.

If you re-use the same actor_id across models, you're declaring "this is
the same actor with a new brain." That's fine, but it has consequences for
SoD: the old `claude` proposals are confirmable by the new `gpt5` agent
because the actor identity matches.

## What's the same regardless of model

- The 19 MCP tools and their tier annotations
- The 7 FSMs and their transitions
- The audit log schema and the append-only triggers
- The policy.yaml schema and the migration framework
- The four-dimension eval harness (you re-run it per model to compare)

## What's different per model

- **Eval scores.** The four-dimension eval harness runs per model. Numbers
  go up and down depending on the model's tool-use reliability, reasoning,
  and prompt-injection resistance. See [eval harness](eval-harness.md).
- **Cost per close.** A Claude Sonnet 4.6 close is ~$0.40 in tokens at
  closegate's reference seed; GPT-5 is similar; local Llama 3.3 70B is
  $0 in API cost but consumes a GPU.
- **Latency.** Local models on a single GPU can be 10× slower per call than
  hosted Claude / GPT. The policy gate adds ~1ms; the LLM is the dominant
  cost.

## Recommended baseline (2026)

For production pilots, we recommend:

- **Claude Sonnet 4.6** as the default agent model. Best tool-use reliability,
  acceptable cost, strong adversarial robustness in our eval suite.
- **GPT-5** as the redundancy model. Different failure modes, different
  prompt-injection susceptibilities. Useful for A/B and audit cross-checks.
- **Llama 3.3 70B (local)** for air-gapped pilots that can't send data to a
  hosted API. Expect a 5–10pt drop in matching-accuracy eval.

The eval harness ships a leaderboard you can update with your own model
runs: [eval leaderboard](../about/eval-leaderboard.md).

## Related

- [MCP as contract](mcp-as-contract.md) — why MCP is the right abstraction
- [Eval harness](eval-harness.md) — measuring agent quality across models
- [Integration patterns](integration-patterns.md) — LangGraph, Mastra, Claude Agent SDK
- [`templates/langgraph-recon/`](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon)
