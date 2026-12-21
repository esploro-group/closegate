---
title: MCP as contract — why closegate exposes its policy gate over MCP
description: closegate picks the Model Context Protocol as its tool surface so every LLM, framework, and IDE can drive finance workflows without vendor lock-in.
---

# MCP as contract

<div class="answer-box" markdown>
closegate exposes its policy gate, audit log, and reference workflows as an
[MCP server](https://modelcontextprotocol.io) — not as a Python SDK, REST API,
or framework-specific plugin. That choice is deliberate: MCP is the emerging
neutral protocol between LLM clients (Claude Desktop, Cursor, ChatGPT,
LangGraph, Mastra) and tool servers. Wire once; switch models and frameworks
freely.
</div>

## Why MCP and not a Python SDK?

| | Python SDK | MCP server |
|---|---|---|
| LLM compatibility | Whichever you wrap | Any MCP client (Claude, GPT via Cursor, Mastra) |
| Framework compatibility | Tightly coupled | LangGraph, Mastra, Claude Agent SDK, LangChain |
| Hot-swap models | Re-wire the SDK | Re-point the client; no code change |
| Process isolation | In-process | Subprocess (stdio) or HTTP / SSE |
| Audit-log boundary | Trust the caller | Server-side; can't be bypassed |
| Versioning | Your SDK's | MCP capability negotiation |

For closegate's threat model — where the **gate must be uncircumventable** —
running the gate as a server with its own process, its own database
connection, and its own audit log writer is the correct boundary. A Python
SDK can be shimmed; a process can't.

## What "MCP as contract" actually means

The closegate MCP server exposes three primitives:

- **Tools** — actions the agent can call (`run_recon_pass`, `confirm_match`,
  `ap_submit_payment_run`). Each is annotated with a [tier](../concepts/what-we-automate.md):
  T0 read-only, T1 reversible, T2 above-materiality requires HITL, T3
  irreversible requires dual-HITL.
- **Resources** — read-only views the agent can read (`recon://status`,
  `ap://invoices`, `recon://audit/match/{id}`). Resources don't change state.
- **Prompts** — none yet. closegate is opinionated that prompting belongs in
  the agent layer, not the policy layer.

The contract is the [`server.json` manifest](https://github.com/esploro-group/closegate/blob/main/mcp/server.json).
The [registry submission guide](../about/mcp-registry-submission.md) tracks publication to the MCP Registry and Smithery.

## The tier annotations are part of the contract

Every tool in `server.json` carries a `tier` field. The client (your agent)
can read this metadata and route accordingly:

```json
{
  "name": "confirm_match",
  "description": "Confirm a proposed match. SoD + materiality enforced by the policy gate.",
  "tier": "T2"
}
```

If your framework wants to gate T2/T3 calls behind a UI confirmation step
*before* the call reaches closegate, that's fine — closegate will *also*
gate it. Defence in depth. But the tier annotation is what makes it possible
for clients to opt into UI-side HITL without parsing arbitrary tool
descriptions.

## What the gate refuses

The MCP server's job isn't just to expose tools. It's to **refuse calls** that
violate policy. Concretely:

- **Wrong actor.** A T2 `confirm_match` from the same actor that proposed
  the match → refused with a `SoD violation` error.
- **Above materiality without rationale.** A T2 call where the rationale
  string is empty → refused.
- **Concurrent writer.** A workflow holding an advisory lock has a parallel
  call attempted → refused with `LockHeld`.
- **Unknown actor identity.** An MCP client that hasn't sent `CLOSEGATE_ACTOR_ID`
  → refused on the first state-changing call.

These refusals happen *server-side*, in Python, before any database write.
They're audit-logged with the verbatim policy rule + JSON-pointer source
(see [reasoning replay](../concepts/reasoning-replay.md)).

## Install paths

To start the server from GitHub, set `CLOSEGATE_ACTOR_ID` for the caller and run

```bash
uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve --transport stdio
```

Keep the GitHub source until the [0.1.1 PyPI release](https://github.com/esploro-group/closegate/issues/3).
After release, you can omit `--from` and its URL. The [Smithery listing is pending](https://github.com/esploro-group/closegate/issues/6).

| Client | Install |
|---|---|
| Claude Desktop | Use the [GitHub configuration](https://github.com/esploro-group/closegate/blob/main/mcp/README.md) in `claude_desktop_config.json`. |
| Cursor | Use the same command and arguments in `.cursor/mcp.json`. |
| Smithery CLI | [Listing pending](https://github.com/esploro-group/closegate/issues/6) |
| LangGraph | `langchain-mcp-adapters` ([template](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon)) |
| Mastra | `@mastra/mcp` ([template](https://github.com/esploro-group/closegate/tree/main/templates/mastra-recon)) |
| Claude Agent SDK | Native MCP support; spawn the server, bind tools |
| Direct Python | `from closegate_engine.mcp_server import ...` (not recommended — bypasses process isolation) |

## When NOT to use MCP

- **You're embedding closegate in a single Python process** where you control
  every caller and trust them. Then importing `closegate_policy.gate.evaluate`
  directly is faster. You lose the process-isolation boundary; you keep the
  rule-evaluation logic.
- **You need sub-millisecond gate-decision latency.** MCP over stdio is
  ~1–2ms per call; in-process is ~50µs. Reconciliation passes don't care;
  high-frequency trading systems would.

For everything else, MCP is the right contract.

## Related

- [MCP tools reference](../reference/mcp-tools.md) — every tool, every argument
- [Policy gate pattern](policy-gate-pattern.md) — how the gate decides
- [Integration patterns](integration-patterns.md) — LangGraph, Mastra, etc.
- Upstream: [Model Context Protocol specification](https://modelcontextprotocol.io)
