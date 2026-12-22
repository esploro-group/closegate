# closegate-engine — open-source MCP server for finance close, reconciliation, and AP 3-way match

<!-- mcp-name: io.github.esploro-group/closegate-engine -->

[![PyPI](https://img.shields.io/pypi/v/closegate-engine.svg)](https://pypi.org/project/closegate-engine/)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://pypi.org/project/closegate-engine/)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/esploro-group/closegate/blob/main/LICENSE)
[![MCP server](https://img.shields.io/badge/MCP-server-7c3aed.svg)](https://modelcontextprotocol.io)
[![Docs](https://img.shields.io/badge/docs-docs.esploro.group-blue.svg)](https://docs.esploro.group/closegate/)

**`closegate-engine` is the open-source [Model Context Protocol (MCP)](https://modelcontextprotocol.io) server that lets [Claude Desktop](https://claude.ai/download), [Cursor](https://cursor.sh), the [OpenAI Apps SDK](https://platform.openai.com/docs/apps), and any other MCP-compliant client run the monthly close, account reconciliation, and accounts-payable (AP) 3-way match workflows safely against your real general ledger.**

It ships 19 finance tools (`run_recon_pass`, `propose_match`, `confirm_match`, `ap_match_three_way`, `ap_approve_payment_run`, `ap_submit_payment_run`, `query_audit`, `generate_close_summary`, …) tier-routed by reversibility per the NIST AI RMF Agentic Profile, with **segregation of duties (SoD), materiality thresholds, sensitive-account routing, and an append-only SQLite audit log** enforced server-side by the [closegate-policy](https://pypi.org/project/closegate-policy/) gate.

## Install

> **Not installable from PyPI yet.** `closegate-engine` 0.1.0 on PyPI depends on
> `closegate-policy`, which is not published, so `pip install closegate-engine` and
> `uvx closegate-engine` fail until the 0.1.1 release ([#3](https://github.com/esploro-group/closegate/issues/3)). Install from GitHub
> instead; the commands below work today.

```sh
# pip needs both packages named, because closegate-policy is not on PyPI either
pip install "closegate-policy @ git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_policy" \
            "closegate-engine @ git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine"
```

Or via `uv`, without installing:

```sh
uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine --help
uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve --transport stdio
```

After the 0.1.1 release the short forms work: `pip install closegate-engine`,
`uvx closegate-engine ...`.

Or Docker (images are not published yet, [#6](https://github.com/esploro-group/closegate/issues/6); build one from
[`deploy/`](https://github.com/esploro-group/closegate/blob/main/deploy/README.md) and use your
own tag in place of the one below):

```sh
docker run --rm -i \
  -v $HOME/.closegate:/data \
  -e CLOSEGATE_ACTOR_ID="human:you" \
  -e CLOSEGATE_DB_PATH=/data/recon.db \
  ghcr.io/esploro-group/closegate-engine:0.1.0 \
  closegate-engine mcp serve --transport stdio
```

## Drop into Claude Desktop / Cursor / OpenAI Apps SDK

`closegate-engine` is a standards-compliant MCP server. Add it to your client config and the 19 tools appear in the agent's tool palette automatically.

### Claude Desktop

```jsonc
// macOS:  ~/Library/Application Support/Claude/claude_desktop_config.json
// Windows: %APPDATA%\Claude\claude_desktop_config.json
{
  "mcpServers": {
    "closegate": {
      "command": "uvx",
      "args": ["closegate-engine", "mcp", "serve", "--transport", "stdio"],
      "env": {
        "CLOSEGATE_ACTOR_ID": "human:your-name",
        "CLOSEGATE_DB_PATH": "/Users/you/.closegate/recon.db"
      }
    }
  }
}
```

### Cursor

```jsonc
// .cursor/mcp.json
{
  "mcpServers": {
    "closegate": {
      "command": "uvx",
      "args": ["closegate-engine", "mcp", "serve"],
      "env": { "CLOSEGATE_ACTOR_ID": "human:your-name" }
    }
  }
}
```

### Smithery (one-line installer)

```sh
npx -y @smithery/cli install closegate-engine --client claude
```

### OpenAI Apps SDK / Mastra / LangGraph

Point your MCP client at `uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve` (stdio; `uvx closegate-engine mcp serve` after the 0.1.1 release) or `http://localhost:8001/mcp` (HTTP transport — `--transport http --port 8001`).

## Scaffold a new closegate project

```sh
# with closegate-engine installed as above
closegate-engine init my-recon
cd my-recon
closegate-engine seed                  # create data/recon.db and load the bundled demo data
closegate-engine validate              # schema, spec and audit-trigger checks
closegate-engine recon                 # run the deterministic recon pass
closegate-engine state                 # KPI dump
```

`init` drops a `policy/policy.yaml`, a `.env.example` and a quickstart README into the target
directory. The bundled demo data is the April close used in the main README. Six more synthetic
packs (`saas`, `acme`, `holdco`, `fintech`, `jp-multi`, `apac-holdco`) and the AP demo data
live in the repository's `seeds/` directory and are not in the wheel, so
`closegate-engine seed --pack <name>` and `closegate-engine ap seed` only work from a clone of
the repository today.

## The 19 MCP tools — tier-routed by reversibility

Every tool's tier is enforced server-side by the [closegate-policy](https://pypi.org/project/closegate-policy/) gate. Auto-confirms below materiality run unattended; above-materiality or sensitive-account actions route to a human-in-the-loop (HITL) approval inbox; irreversible actions (T3 — payment submission) require dual HITL with `requestor ≠ approver ≠ payer`.

### Reconciliation workflow

| Tool | Tier | What it does |
|---|---|---|
| `run_recon_pass` | T0 | Deterministic pipeline: exact → multi-to-one → fuzzy matching across all unmatched GL/SL entries. |
| `propose_match` | T0 | Propose a match between a GL entry and one or more SL entries. |
| `confirm_match` | T2 | Confirm a proposal. SoD + materiality enforced. |
| `reject_match` | T1 | Reject a proposal. Frees entries back to UNMATCHED. |
| `flag_exception` | T1 | Mark an unmatched entry as EXCEPTION with rationale. |
| `investigate_exception` | T0 | Read-only: return an entry + curated near-misses. |
| `escalate_match` | T1 | Escalate a proposed match to a named approver. |
| `list_pending_escalations` | T0 | List pending escalations, filterable by approver. |
| `resolve_escalation` | T1 | Approver acts on a pending escalation (SoD enforced). |
| `generate_close_summary` | T0 | Read-only synthesis for audit review. |
| `query_audit` | T0 | Query the append-only audit log (filters: actor, event_type, match_id, time). |

### Accounts payable (AP) 3-way match workflow

| Tool | Tier | What it does |
|---|---|---|
| `ap_ingest_invoice` | T0 | Persist a vendor invoice. |
| `ap_propose_invoice_coding` | T0 | LLM proposes GL-account codings for invoice lines. |
| `ap_match_three_way` | T0 | Deterministic 3-way matcher: PO ↔ invoice ↔ goods-receipt. |
| `ap_confirm_invoice_coding` | T1 | RECEIVED → CODED transition. |
| `ap_approve_invoice_for_payment` | T2 | Approve invoice. SoD: actor ≠ PO requestor. |
| `ap_propose_payment_run` | T2 | Group APPROVED invoices into a DRAFT payment run. |
| `ap_approve_payment_run` | T2 | Approve a payment run. SoD: approver ≠ requestor. |
| `ap_submit_payment_run` | **T3** | Submit to bank / ACH. **Dual SoD**: payer ≠ approver ≠ requestor. **Irreversible.** |

## Ingestion adapters — Stripe, Plaid, Mercury, QuickBooks, NetSuite, Codat, Merge

Reference adapters ship for **Stripe, Plaid, Mercury, QuickBooks, NetSuite, Codat, and [Merge.dev](https://merge.dev)**, plus CSV + JSON file-drop. Each conforms to a single `IngestionAdapter` Protocol. New adapters typically take ~150 lines; we accept community PRs for QuickBooks Desktop, Xero, Sage Intacct, Oracle Fusion, SAP S/4HANA, Workday Financials.

```python
# Vendor adapter contract — implement two methods, register once
from closegate_engine.ingest import IngestionAdapter, register_adapter

class StripeIngestionAdapter:
    name = "stripe"
    def fetch(self, since, until): ...
    def normalize(self, raw): ...   # → list[Entry]

register_adapter("stripe", StripeIngestionAdapter())
```

## Append-only SQLite audit log

Every gate decision writes a row to `audit_events`. The table is enforced append-only at the database level via `BEFORE UPDATE` / `BEFORE DELETE` SQLite triggers — no application code is trusted with that invariant. Every row carries:

- The **verbatim policy clause text** that fired (auditors quote this verbatim)
- A JSON-pointer into the policy.yaml source
- The actor identity (`human:<id>` / `engine:<id>` / `llm:<id>`)
- A monotonic timestamp via `gate_now_utc()`

`closegate-engine audit verify` asserts that the triggers reject `UPDATE` and `DELETE`. Hash-chaining the rows is on the roadmap, not shipped.

Query via `query_audit` MCP tool or the CLI:

```sh
closegate-engine audit tail -n 50                       # recent events
closegate-engine audit verify                           # check the append-only triggers fire
closegate-engine audit-evidence-export --since 2026-01-01 --until 2026-03-31 \
  --out evidence.zip                                    # SOC 2 PBC bundle
```

## SOC 2 Type 2 — operational monitoring loop

`closegate-engine` ships the **operational** half of SOC 2 Type 2 readiness, not just the documentation half:

- `closegate-engine soc2-monitor` — nightly evidence sweep (run via `.github/workflows/soc2-monitor-nightly.yml`)
- `closegate-engine audit-evidence-export` — 7-file PBC bundle (audit sample, actors, dead letters, policy versions, eval runs, sweeper runs, README) for your auditor
- `closegate-engine sweep-stale-locks` — recovery sweeper for orphan workflow runs (advisory-lock release)
- `closegate-engine outbox status | drain` — outbox dead-letter operations

Control mappings (SOC 2 CC6.x, NIST AI RMF Agentic Profile, PCAOB AS 1215, SOX 404 ICFR, EU GDPR Article 22) cite `file.py:line` — see [`COMPLIANCE.md`](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md).

## Notifiers — Slack + Microsoft Teams approval bots

Approval envelopes deeplink back to the canonical web record via Block Kit (Slack) and Adaptive Card 1.5 (Teams). Wire by setting `SLACK_WEBHOOK_URL` / `TEAMS_WEBHOOK_URL`; adopters who don't wire them pay zero runtime cost.

## Configuration

| Environment variable | Default | Purpose |
|---|---|---|
| `CLOSEGATE_ACTOR_ID` | *(required)* | Per-process actor identity: `human:<id>` / `engine:<id>` / `llm:<id>`. Used for SoD + audit attribution. |
| `CLOSEGATE_DB_PATH` | `./data/recon.db` | SQLite recon database location. |
| `CLOSEGATE_MCP_TRANSPORT` | `stdio` | `stdio` (Claude Desktop / Cursor) / `http` (REST clients) / `sse`. |
| `CLOSEGATE_MCP_PORT` | `8001` | HTTP/SSE port. |
| `CLOSEGATE_AGENT_MODEL` | — | Claude model ID, e.g. `claude-sonnet-4-6`. Pin in production for reproducibility. |
| `CLOSEGATE_FX_ADAPTER` | `fixed` | `fixed` / `ecb_daily` / `open_exchange_rates` / your own via `register_fx_adapter`. |
| `CLOSEGATE_SEED_PACK` | `saas` | `saas` / `acme` / `holdco` / `fintech` / `jp-multi` / `apac-holdco` / `none`. |
| `ANTHROPIC_API_KEY` | — | Required only if you use the bundled agent. The MCP server itself is LLM-agnostic — your client provides its own model. |

## Frequently asked questions

### What is `closegate-engine`?

`closegate-engine` is an **open-source [MCP server](https://modelcontextprotocol.io) for finance close, account reconciliation, and AP 3-way match workflows**. It ships 19 tools tier-routed by reversibility (T0/T1/T2/T3), an append-only SQLite audit log, deterministic matchers (exact → multi-to-one → fuzzy), AP 3-way matching, and vendor ingestion adapters for Stripe / Plaid / Mercury / QuickBooks / NetSuite / Codat / Merge.

### Which AI clients can use this MCP server?

Any MCP-compliant client. Verified: **Claude Desktop**, **Cursor**, the **OpenAI Apps SDK**, **Mastra**, **LangGraph**, custom clients built on the `@modelcontextprotocol/sdk`. The server speaks stdio, HTTP, and SSE transports.

### Does `closegate-engine` lock me into Anthropic / Claude?

No. The MCP server is **LLM-agnostic** — your client provides the model. The bundled `closegate-agent` reference loop uses the Claude Agent SDK by default but is swappable; pin via `CLOSEGATE_AGENT_MODEL=...`. You can run `closegate-engine` against GPT-4 (OpenAI Apps SDK), Gemini, Llama, or open-weight models.

### How is this different from BlackLine, FloQast, Numeric, or Vic.ai?

`closegate-engine` is open source (Apache-2.0), self-hostable, LLM-agnostic, and free. The commercial vendors keep the policy gate closed as their compliance moat and require their own SaaS deployment. See the [full comparison table](https://github.com/esploro-group/closegate#how-closegate-compares-to-commercial-finance-ai-vendors).

### Is `closegate-engine` SOX / SOC 2 / NIST AI RMF compliant?

`closegate-engine` ships control mappings for **SOX 404, SOC 2 Trust Services Criteria (CC6.1, CC6.2, CC6.3, CC4.1, CC7.2), NIST AI RMF Agentic Profile, PCAOB AS 1215, EU GDPR Article 22**, and state sales-tax rounding rules, with `file.py:line` citations. Compliance is a property of your **deployment** (your policy.yaml, your IdP-bound actors, your retention policy) — see [`COMPLIANCE.md`](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md).

### What ERPs / banks / accounting systems does it ingest?

Stripe, Plaid, Mercury, QuickBooks, NetSuite, Codat, Merge.dev, plus CSV + JSON file-drop. New adapters take ~150 lines.

### Can I add my own MCP tool?

Yes — `@register_tool(tier=Tier.T2, name="my_tool")` decorator in `closegate_engine.mcp_server.tools`. The tier annotation routes the tool through the policy gate automatically.

### Is this production-ready?

**Status: alpha.** 986 passing tests; the reconciliation reference workflow is end-to-end functional. Pre-1.0 means breaking changes are possible at minor bumps — [pin tight](https://github.com/esploro-group/closegate/blob/main/ROADMAP.md#versioning-policy-pre-10) (`closegate-engine==0.1.0`) until 1.0. Do not point at real financial data without the [SECURITY.md go-live checklist](https://github.com/esploro-group/closegate/blob/main/SECURITY.md#running-closegate-against-real-data).

## Related packages

| Package | Role |
|---|---|
| [`closegate-policy`](https://pypi.org/project/closegate-policy/) | The standalone policy gate primitive. No MCP, no Docker, no FastAPI — pure Python. |
| **[`closegate-engine`](https://pypi.org/project/closegate-engine/)** | MCP server + reconciliation engine + AP 3-way matcher (this package). |
| [`closegate-agent`](https://pypi.org/project/closegate-agent/) | FastAPI agent loop + HITL approval inbox + OIDC SSO (Entra ID / Okta / Google Workspace / Cloudflare Access). |
| [`closegate`](https://pypi.org/project/closegate/) | Umbrella metapackage — installs all three siblings together. |

## Links

- **Documentation** — [docs.esploro.group/closegate/](https://docs.esploro.group/closegate/)
- **Source** — [github.com/esploro-group/closegate](https://github.com/esploro-group/closegate)
- **MCP server.json** — [mcp/server.json](https://github.com/esploro-group/closegate/blob/main/mcp/server.json)
- **Smithery listing** — [smithery.ai/server/closegate-engine](https://smithery.ai)
- **Docker image** — `ghcr.io/esploro-group/closegate-engine:0.1.0`
- **Changelog** — [CHANGELOG.md](https://github.com/esploro-group/closegate/blob/main/CHANGELOG.md)
- **Security** — [SECURITY.md](https://github.com/esploro-group/closegate/blob/main/SECURITY.md)

License: **Apache-2.0**.

## Part of Esploro

`closegate` is built by **[Esploro](https://www.esploro.group)**, which does evidence-first investment research and open-sources the tools it builds to do it.

| Project | Description |
| --- | --- |
| [sigc](https://github.com/esploro-group/sigc) | The quant's compiler: write an alpha idea once, then backtest it and run it in production. |
| [bondfoundry](https://github.com/esploro-group/bondfoundry) | AI assistant for the buy-side fixed-income desk; reference implementation of FINOS AIGF v2.0. |
