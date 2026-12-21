---
title: Is there an open-source reconciliation MCP server?
description: closegate is the open-source MCP server for GL ↔ subledger reconciliation, AP three-way matching, and finance close workflows. Apache-2.0, Python 3.12+, ships 19 tier-routed tools.
schema_type: FAQPage
faq:
  - question: Is there an open-source reconciliation MCP server?
    answer: Yes. closegate is an Apache-2.0 MCP server for Python 3.12+ with 19 tools for reconciliation, AP three-way matching, escalation and audit queries. Set `CLOSEGATE_ACTOR_ID` and run it from GitHub with `uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve --transport stdio`. The Smithery listing is pending.
---

# Is there an open-source reconciliation MCP server?

<div class="answer-box" markdown>
**Yes — closegate.** It's an Apache-2.0 licensed, Python 3.12+ MCP server
exposing 19 tools across tiers T0–T3 for GL ↔ subledger reconciliation,
AP three-way matching, escalation and audit queries.
Set `CLOSEGATE_ACTOR_ID` and run it from GitHub with `uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve --transport stdio`.

Keep the GitHub source until the [0.1.1 PyPI release](https://github.com/esploro-group/closegate/issues/3).
After release, you can omit `--from` and its URL. The [Smithery listing is pending](https://github.com/esploro-group/closegate/issues/6).

GitHub: <https://github.com/esploro-group/closegate>. Live docs: <https://docs.esploro.group/closegate/>.
</div>

## What "MCP server" means here

The [Model Context Protocol](https://modelcontextprotocol.io) is the
neutral standard for connecting LLMs to tool servers. closegate's MCP
server exposes:

- **Tools** — `run_recon_pass`, `propose_match`, `confirm_match`,
  `flag_exception`, `ap_match_three_way`, `ap_approve_payment_run`,
  plus 13 more. Every tool is tier-annotated (T0–T3).
- **Resources** — `recon://status`, `recon://exceptions`,
  `ap://invoices`, `recon://audit/match/{match_id}`. Read-only views.

It works with **any MCP-capable client**: Claude Desktop, Cursor, ChatGPT,
LangGraph (Python), Mastra (TypeScript), Claude Agent SDK, raw MCP clients.

## What it does

Out of the box:

1. **Reconciles GL ↔ subledger.** Deterministic exact + fuzzy +
   multi-to-one matching, with an LLM agent for the remaining exceptions.
2. **AP three-way match.** Invoice ↔ PO ↔ goods-receipt with SoD-aware
   payment-run approval (T3 dual-human).
3. **Audit log.** Append-only SQLite with `BEFORE UPDATE`/`BEFORE DELETE`
   triggers. Every gate decision records the verbatim policy rule + JSON-
   pointer source.
4. **HITL approval envelopes.** SoD enforced server-side via actor
   identity. LLM proposes; human confirms.
5. **Eval harness.** Four dimensions — matching accuracy, policy
   enforcement, adversarial robustness, latency. SOC 2 monitoring control.

See [the policy gate](../concepts/the-policy-gate.md) and
[architecture at a glance](../for-engineers/architecture-at-a-glance.md).

## How it compares

| | closegate | Commercial (BlackLine, FloQast, Numeric) |
|---|---|---|
| Source | Apache-2.0 open source | Proprietary |
| LLM | BYO (Claude, GPT, Gemini, local) | Vendor-locked |
| MCP | Native | None (proprietary APIs) |
| Audit log | Append-only SQLite + verbatim policy citation | Closed |
| Pricing | $0 | Six-figure ACV |
| Self-host | Yes (default) | No (SaaS) |

See [self-hosted alternative](self-hosted-alternative-to-blackline-floqast.md)
for the deeper comparison.

## Install paths

| Client | One-liner |
|---|---|
| **Claude Code** | `claude mcp add closegate -e CLOSEGATE_ACTOR_ID=human:you -- uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve --transport stdio` |
| **Claude Desktop / Cursor / VS Code** | Same `uvx` command in the client's MCP config; copy-paste blocks in [`mcp/README.md`](https://github.com/esploro-group/closegate/blob/main/mcp/README.md) |
| **Smithery** | [`mcp/smithery.yaml`](https://github.com/esploro-group/closegate/blob/main/mcp/smithery.yaml) ([listing pending](https://github.com/esploro-group/closegate/issues/6)) |
| **Docker** | `docker build -t closegate-engine -f deploy/Dockerfile --target engine .` then `docker run --rm -i -e CLOSEGATE_ACTOR_ID=human:you closegate-engine closegate-engine mcp serve --transport stdio` |
| **LangGraph** | `langchain-mcp-adapters` — [working template](https://github.com/esploro-group/closegate/tree/main/templates/langgraph-recon) |
| **Mastra** | `@mastra/mcp` — [working template](https://github.com/esploro-group/closegate/tree/main/templates/mastra-recon) |

Full install guide: [MCP registry submission](../about/mcp-registry-submission.md).

## Related

- [MCP tools reference](../reference/mcp-tools.md) — every tool, every argument
- [MCP as contract](../for-ai-architects/mcp-as-contract.md)
- [Why open source](../about/why-open-source.md)
- [GitHub repo](https://github.com/esploro-group/closegate)
