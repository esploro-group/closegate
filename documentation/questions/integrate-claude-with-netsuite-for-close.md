---
title: How do I integrate Claude with NetSuite for close automation?
description: Integrate Claude with NetSuite by running closegate's MCP server as the policy chokepoint between Claude's tool calls and NetSuite's SuiteTalk REST API. closegate ships a NetSuite adapter; Claude calls closegate's MCP tools; the gate enforces SoD and audit-log everything.
schema_type: FAQPage
faq:
  - question: How do I integrate Claude with NetSuite for close automation?
    answer: Run closegate as the MCP-server middleman. Claude (Desktop, Cursor, Agent SDK, LangGraph) calls closegate's MCP tools; closegate's NetSuite adapter pulls journal entries via SuiteTalk REST; the policy gate enforces SoD and tier-routing; the audit log records every decision. You write zero glue code — closegate ships the adapter + the gate + the audit log; you set ANTHROPIC_API_KEY and NetSuite OAuth tokens.
---

# How do I integrate Claude with NetSuite for close automation?

<div class="answer-box" markdown>
**Run closegate as the MCP middleman.** Claude (Desktop, Cursor, Agent SDK,
LangGraph) calls closegate's MCP tools. closegate's NetSuite adapter pulls
journal entries via SuiteTalk REST. The [policy gate](../concepts/the-policy-gate.md)
enforces SoD and tier-routing. The [audit log](../concepts/audit-trail.md)
records every decision. You write zero glue code — closegate ships the
adapter, the gate, and the audit log; you set `ANTHROPIC_API_KEY` and
NetSuite OAuth tokens.
</div>

## The architecture

```text
Claude Desktop / Cursor / Mastra
        │ (MCP tool calls)
        ▼
closegate MCP server  ◀──── policy.yaml (your rules)
        │
        ├─ policy gate (SoD, materiality, tier-routing)
        ├─ audit log (append-only, verbatim policy citation)
        └─ NetSuite adapter
                │ (SuiteTalk REST + OAuth 2.0)
                ▼
        NetSuite GL / Subledger / AP
```

The gate is between Claude and NetSuite. Claude can't bypass it; SuiteTalk
calls only flow through the gate.

## Wiring it up

### 1. Check the MCP server

Use `uvx` to inspect the tools from GitHub before configuring the client.

```bash
CLOSEGATE_ACTOR_ID=human:me uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp inspect
```

Keep the GitHub source until the [0.1.1 PyPI release](https://github.com/esploro-group/closegate/issues/3).
After release, you can omit `--from` and its URL. The [Smithery listing is pending](https://github.com/esploro-group/closegate/issues/6).

### 2. Provision NetSuite

In NetSuite Setup → Integration → Manage Integrations:

- Create an integration record (note `Consumer Key` + `Consumer Secret`)
- Token-based authentication for a service user
- Note `Token ID` + `Token Secret` + your `Account ID`

### 3. Set environment variables

```bash
export ANTHROPIC_API_KEY=sk-ant-...
export NS_ACCOUNT_ID=123456_SB1
export NS_CONSUMER_KEY=...
export NS_CONSUMER_SECRET=...
export NS_TOKEN_ID=...
export NS_TOKEN_SECRET=...
export CLOSEGATE_ACTOR_ID=llm:claude-netsuite-recon
```

### 4. Configure Claude Desktop / Cursor

```json
{
  "mcpServers": {
    "closegate": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine",
        "closegate-engine", "mcp", "serve", "--transport", "stdio"
      ],
      "env": {
        "CLOSEGATE_ACTOR_ID": "llm:claude-netsuite-recon",
        "CLOSEGATE_DB_PATH": "~/.closegate/recon.db",
        "NS_ACCOUNT_ID": "123456_SB1",
        "NS_CONSUMER_KEY": "...",
        "NS_CONSUMER_SECRET": "...",
        "NS_TOKEN_ID": "...",
        "NS_TOKEN_SECRET": "..."
      }
    }
  }
}
```

### 5. Use it

In Claude: *"Run a reconciliation pass against NetSuite GL for April
2026."* Claude discovers closegate's MCP tools, calls `run_recon_pass`,
the NetSuite adapter pulls the data, the gate runs, the audit log fills,
and Claude reports back.

## What stays in your hands

- **NetSuite credentials.** closegate never sends them to Claude (or
  anywhere else). They live in environment variables on the box running
  the MCP server.
- **The `policy.yaml`.** Your materiality threshold, your sensitive
  accounts, your tier overrides — all in YAML you control.
- **The actor identities.** You decide which human can confirm what.

## What about ingestion adapters

closegate's NetSuite adapter is a *scaffold* — `name`, `source_kind`,
`list_periods`, `health_check`, `schema_fingerprint` all work out of the
box. `fetch_entries` is where you wire your specific saved-search,
fiscal-calendar, and account-mapping logic. See
[NetSuite integration page](../integrations/netsuite.md) for the
extension points.

For zero-customization adoption, use the unified-accounting aggregators
(Codat or Merge.dev) which abstract the SuiteTalk REST calls behind a
single API. Trade-off: data is ~1-day stale.

## What if I'm not using NetSuite?

Same pattern with different adapters:

- QuickBooks Online → [QBO adapter](../integrations/quickbooks.md)
- Stripe → [Stripe adapter](../integrations/stripe.md)
- Plaid → [Plaid adapter](../integrations/plaid.md)
- Mercury → [Mercury adapter](../integrations/mercury.md)
- Your bespoke ERP → [bring your own](../integrations/bring-your-own.md)

## Related

- [NetSuite integration](../integrations/netsuite.md)
- [Integrations overview](../integrations/overview.md)
- [MCP tools reference](../reference/mcp-tools.md)
- [Model-agnostic design](../for-ai-architects/model-agnostic-design.md)
