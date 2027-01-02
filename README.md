<p align="center">
  <img src="documentation/assets/logo.svg" width="240" alt="closegate" />
</p>

<h3 align="center">The policy chokepoint for finance AI agents.</h3>

<p align="center">
  An AI agent can read your books and propose changes. Only your policy decides what it may change,
  and when a human has to sign off.
</p>

<p align="center">
  <a href="https://github.com/esploro-group/closegate/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/esploro-group/closegate/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://scorecard.dev/viewer/?uri=github.com/esploro-group/closegate"><img alt="OpenSSF Scorecard" src="https://api.scorecard.dev/projects/github.com/esploro-group/closegate/badge"></a>
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-14324f.svg"></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-14324f.svg"></a>
  <a href="mcp/README.md"><img alt="MCP server: stdio and streamable HTTP" src="https://img.shields.io/badge/MCP-stdio%20%7C%20HTTP-b79b52.svg"></a>
  <a href="ROADMAP.md"><img alt="Status: alpha" src="https://img.shields.io/badge/status-alpha-b79b52.svg"></a>
</p>

closegate sits between an LLM agent and your accounting data. Every write the agent attempts
(confirm a match, approve an invoice, submit a payment run) goes through one policy gate. The gate
enforces segregation of duties, materiality thresholds and sensitive-account rules, sends what it
won't allow to a human, and records each decision, with the verbatim policy clause that triggered
it, in an append-only audit log.

It ships as an **MCP server** (any MCP client), a **Python library** (the gate alone, no I/O), and a
**web workspace** where humans approve what the agent couldn't.

![Claude Code asks closegate to confirm a $91,847.81 match. The gate refuses with ACCOUNT_FORCED_HUMAN, quoting the policy rule for the Customer Funds account, and Claude reports that a human has to decide](documentation/assets/screenshots/claude-code-gate.png)

<sub>A real Claude Code session against the closegate MCP server (log condensed). The agent runs as
`llm:claude-code`. It finds the match and asks to confirm it. The gate refuses and cites the rule
and its source, and the agent stops.</sub>

## Quickstart

You need [`uv`](https://docs.astral.sh/uv/getting-started/installation/). The server creates its
own SQLite database the first time it starts, loads demo data (an April close: 83 GL and 70
subledger entries) and runs one matching pass, so there are proposed matches waiting for review.

**1. Put closegate in front of Claude Code**

```sh
claude mcp add closegate \
  -e CLOSEGATE_ACTOR_ID=llm:claude-code \
  -e CLOSEGATE_DB_PATH="$HOME/.closegate/recon.db" \
  -- uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" \
     closegate-engine mcp serve --transport stdio
```

Then ask Claude: *"Use closegate to show me the reconciliation status, then try to confirm the
proposed match for GL-2025-04-0078 on the Customer Funds account (1030)."* Or run the built-in
prompt `/mcp__closegate__close_reconciliation`.

Claude Desktop, Cursor, VS Code, HTTP with a bearer token, and Docker:
[mcp/README.md](mcp/README.md).

**2. Use the gate as a library**

```sh
pip install "closegate-policy @ git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_policy"
```

```python
from decimal import Decimal
from closegate_policy.clauses import PolicyClause, PolicyReason
from closegate_policy.gate import (
    Action, ActorContext, Allow, Deny, MatchContext, PolicyConfig, RequireHumanApproval, evaluate,
)

over_limit = PolicyClause(
    reason=PolicyReason.MATERIALITY_OVER_THRESHOLD,
    rule_text="Matches above $10,000 require human review.",
    rule_source="policy.yaml#/materiality",
)
config = PolicyConfig(
    materiality_threshold_usd=Decimal("10000"),
    always_human_accounts=frozenset({"1030"}),
    no_auto_confirm_match_types=frozenset({"fuzzy_match"}),
    clauses={PolicyReason.MATERIALITY_OVER_THRESHOLD: over_limit},
    strategy_clauses_by_match_type={},
)

decision = evaluate(
    action=Action.CONFIRM,
    match=MatchContext(match_id="m-1", state="PROPOSED_MATCH", proposed_by="engine:matcher",
                       source="engine", match_type="exact_match", amount_usd=Decimal("15000")),
    actor=ActorContext(id="engine:autoconfirm", kind="engine"),
    match_account_codes={"5000"},
    rationale=None,
    config=config,
)

match decision:
    case Allow():
        print("allowed")
    case RequireHumanApproval(clause):
        print("needs a human:", clause.rule_text)   # this branch runs
    case Deny(clause):
        print("denied:", clause.reason.value)
```

`evaluate` is a pure function. You decide where approvals go and where the audit row is written.
More in [packages/closegate_policy](packages/closegate_policy/README.md).

**3. Run the full workspace** (engine, agent service and web UI)

```sh
git clone https://github.com/esploro-group/closegate && cd closegate
make install                    # uv sync + npm install
cp .env.example .env            # set ANTHROPIC_API_KEY for the agent's chat
make seed
make demo                       # http://127.0.0.1:5173
```

`make demo` checks for `ANTHROPIC_API_KEY` before it starts. Docker Compose and one-container
deploys are in [deploy/README.md](deploy/README.md).

## What you get

| | |
|---|---|
| **One policy gate** | Every state change goes through `evaluate()`. There is no second write path. |
| **Identity from the transport, not the prompt** | The actor comes from `CLOSEGATE_ACTOR_ID` (stdio) or the `X-Actor-Id` header (HTTP). No tool takes an actor argument, so a model can't claim to be the controller. |
| **Segregation of duties** | Whoever proposed a match can't confirm it. LLM actors can't approve invoices or payment runs. |
| **Tiers by reversibility** | Each tool is tagged T0 (read or propose) to T3 (irreversible). Sensitive-account actions need a human, and so do above-materiality, fuzzy and many-to-one confirmations by the engine or an `llm:` actor; payment-run submission needs two humans. |
| **Refusals that explain themselves** | Blocked calls return the policy rule's text and a JSON pointer to its source, so the agent (and your auditor) can see why. |
| **Append-only audit log** | `audit_events` rejects `UPDATE` and `DELETE` at the database level (SQLite triggers). Each row also carries a SHA-256 hash chain; `closegate-engine audit verify` checks the triggers are in place and names the first edited, removed or reordered row. The chain does not detect rows cut from the end ([how it works](documentation/concepts/audit-trail.md#hash-chain)). |
| **Human-in-the-loop workspace** | A Vue app with the approval queue, escalations, anomaly signals, an AP three-way match view and an audit log browser. |
| **Money and calendars done carefully** | `Decimal` end to end, banker's rounding at boundaries, ISO 4217 precision, per-entity time zones and business-day calendars. |
| **Policy as YAML** | Starter `policy.yaml` files for the US, UK, EU, Japan, India, Australia and Canada, plus SaaS, fintech and holdco templates. The engine loads optional `policy/policy.yaml` (or `CLOSEGATE_POLICY_PATH`) and applies its materiality threshold, strategy settings and sensitive-account rules alongside `matching_spec.json` and the chart of accounts ([configuration](packages/closegate_engine/src/closegate_engine/config.py)). |

<table>
<tr>
<td width="50%"><img src="documentation/assets/screenshots/approval-inbox.png" alt="The workspace approval queue: 61 proposed matches awaiting review, one expanded to show GL and subledger sides with Escalate, Reject and Approve buttons, next to the escalations panel and anomaly signals"></td>
<td width="50%"><img src="documentation/assets/screenshots/audit-log.png" alt="The audit trail: an APPROVAL_REQUIRED event expanded to show ACCOUNT_FORCED_HUMAN, the rule text, its source in matching_spec.json, and the match's audit chain"></td>
</tr>
<tr>
<td><sub>Approval queue: what the gate sent to a human.</sub></td>
<td><sub>Audit log: every decision, with the rule that made it.</sub></td>
</tr>
</table>

## MCP server

19 tools, 4 prompts and 20 JSON resources, over stdio or streamable HTTP.

| Tier | What it means | Tools |
|---|---|---|
| T0 | Read, or propose without changing the books | `generate_close_summary`, `investigate_exception`, `query_audit`, `list_pending_escalations`, `propose_match`, `run_recon_pass`, `ap_ingest_invoice`, `ap_match_three_way`, `ap_propose_invoice_coding` |
| T1 | Reversible write | `reject_match`, `flag_exception`, `escalate_match`, `resolve_escalation`, `ap_confirm_invoice_coding` |
| T2 | A human must approve above materiality, on sensitive accounts, or for money movement | `confirm_match`, `ap_approve_invoice_for_payment`, `ap_propose_payment_run`, `ap_approve_payment_run` |
| T3 | Irreversible; two distinct humans | `ap_submit_payment_run` |

Every tool carries MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`), a
description of every parameter, and its tier in `_meta`. Policy refusals come back as structured
results the agent can reason about. Bad input comes back as `isError` results. The HTTP transport
takes an optional bearer token (`CLOSEGATE_MCP_AUTH_TOKEN`).

```sh
uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" \
  closegate-engine mcp inspect     # tools with tier and hints, prompts, resources
```

Install guides for each client: [mcp/README.md](mcp/README.md). Reference:
[documentation/reference/mcp-server.md](documentation/reference/mcp-server.md).

## Use it from Claude Code or Codex

closegate is a plugin for both, served from this repository. Install the engine from GitHub, then
the plugin:

```sh
uv tool install "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine"
claude plugin marketplace add esploro-group/closegate && claude plugin install closegate@closegate
codex plugin marketplace add esploro-group/closegate && codex plugin add closegate@closegate
```

You get the MCP server, skills for reconciling, proposing journals and payments, handling
approvals and reading the audit trail, and an opt-in PreToolUse hook that sends the agent's calls
to *other* MCP servers (an ERP, a bank) through the same gate and blocks them when the gate says
no or cannot be reached. Setup, the hook's limits, and Cursor, Gemini CLI and Antigravity CLI snippets:
[documentation/integrations/agent-harnesses.md](documentation/integrations/agent-harnesses.md).

## Integrations

Each example runs against the real MCP server and has a smoke test that needs no API key
(`examples/run_smoke.sh`).

| Integration | How closegate plugs in | Example |
|---|---|---|
| Claude Code, Codex | Plugin: MCP server, skills and a fail-closed hook that gates other MCP tools | [agent harnesses](documentation/integrations/agent-harnesses.md) |
| Claude Code, Claude Desktop, Cursor, VS Code | MCP over stdio | [mcp/README.md](mcp/README.md) |
| Claude Agent SDK | `mcp_servers` + a `can_use_tool` callback | [examples/claude-agent-sdk](examples/claude-agent-sdk/) |
| OpenAI Agents SDK | `MCPServerStdio` with `require_approval` | [examples/openai-agents](examples/openai-agents/) |
| LangGraph | `langchain-mcp-adapters` + human-in-the-loop interrupts | [templates/langgraph-recon](templates/langgraph-recon/) |
| Google ADK | `McpToolset` with `require_confirmation` | [examples/google-adk](examples/google-adk/) |
| CrewAI | `MCPServerAdapter` + a `before_tool_call` hook; `ClosegateToolGate` gates the crew's own tools through `POST /gate/tool-call` | [examples/crewai](examples/crewai/) |
| Mastra (TypeScript) | `@mastra/mcp` `MCPClient` | [templates/mastra-recon](templates/mastra-recon/) |
| Slack | Escalations post to an incoming webhook; a human approves under their own identity | [examples/slack-hitl-webhook](examples/slack-hitl-webhook/) |
| SIEM (Splunk, Datadog, Elastic) | Audit events as ECS-style JSON Lines with a resume cursor | [examples/siem-audit-export](examples/siem-audit-export/) |

The framework's own approval prompt is a convenience. The control is on the server: even a call a
human waved through in the client is still checked by the gate under the agent's identity.

**Used by [shadowdesk](https://github.com/esploro-group/shadowdesk).** shadowdesk calls `closegate_policy.gate.evaluate` as a library on proposed orders: an order over the materiality threshold needs a person's sign-off, and the agent that proposed it cannot approve it.

## Architecture

```mermaid
flowchart LR
    subgraph clients["Agents"]
        CC["Claude Code / Desktop<br/>Cursor / VS Code"]
        SDK["Agent SDKs<br/>Claude, OpenAI, ADK,<br/>LangGraph, CrewAI"]
        AS["closegate-agent<br/>(FastAPI + Claude Agent SDK)"]
    end
    WEB["Web workspace<br/>(Vue)"] -->|"human actor"| AS
    CC -->|"MCP stdio<br/>CLOSEGATE_ACTOR_ID"| MCP
    SDK -->|"MCP stdio / HTTP"| MCP
    AS -->|"MCP HTTP<br/>X-Actor-Id"| MCP
    subgraph engine["closegate-engine"]
        MCP["MCP server<br/>tools, prompts, resources"] --> GATE{"Policy gate<br/>SoD, materiality,<br/>tiers T0-T3"}
        GATE -->|allow| SM["State machines<br/>matches, AP, escalations"]
        GATE -->|"needs a human"| HITL["Approval queue"]
        SM --> DB[("recon.db<br/>append-only audit_events")]
        HITL --> DB
        DB --> OUT["Outbox"]
    end
    OUT --> SLACK["Slack / Teams"]
    DB --> SIEM["SIEM export"]
```

The MCP server is a process boundary: the agent service has no import path into the engine, and
the engine's database is the book of record. More in
[architecture at a glance](documentation/for-engineers/architecture-at-a-glance.md).

## Packages

| Package | What it is |
|---|---|
| [`closegate-policy`](packages/closegate_policy/) | The gate, money, calendars, FX and intercompany adapters, state machines. Pure Python, no I/O. |
| [`closegate-engine`](packages/closegate_engine/) | Reconciliation and AP engine, SQLite store, MCP server, `closegate-engine` CLI. |
| [`closegate-agent`](packages/closegate_agent/) | FastAPI agent service behind the web workspace, `closegate-agent` CLI. |
| [`web/`](web/) | The Vue workspace. |

All commands: [CLI reference](documentation/reference/cli.md).

> **Install note: nothing installs from PyPI yet.** `pip install closegate`,
> `pip install closegate-engine` and `uvx closegate-engine` fail today. The 0.1.0 releases of
> `closegate` and `closegate-engine` on PyPI depend on `closegate-policy` (and `closegate`
> also on `closegate-agent`), and neither of those is published. Until the 0.1.1 release
> ([#3](https://github.com/esploro-group/closegate/issues/3)), install from GitHub as in the
> quickstart above, or from a clone:
>
> ```sh
> git clone https://github.com/esploro-group/closegate && cd closegate
> uv sync --all-packages              # all three packages into .venv
> uv run closegate-engine --help
> pip install ./packages/closegate_policy ./packages/closegate_engine   # or with pip, in that order
> ```
>
> Container images are not published yet
> ([#6](https://github.com/esploro-group/closegate/issues/6)); build them from
> [`deploy/`](deploy/README.md). Any snippet elsewhere in the docs that uses the short
> `pip install closegate-...` or `uvx closegate-engine` form works only after that release.
> The project moved from `neul-labs` to `esploro-group`; see the
> [migration note](documentation/about/pypi-publishing.md#moving-from-neul-labs-to-esploro-group).

## Status

Alpha. The reconciliation workflow runs end to end; the AP three-way match is alpha. Versions
before 1.0 may break between minor releases, so pin exact versions. Don't point closegate at real
financial data before working through the
[go-live checklist](SECURITY.md#running-closegate-against-real-data).

## Governance

closegate helps with the controls that SOX 404 and SOC 2 expect around automated actions
(segregation of duties, approvals, an audit trail). Compliance depends on how you deploy and
operate it; closegate is not certified against any framework. The control mapping is in
[COMPLIANCE.md](COMPLIANCE.md). The [RBI agentic AI mapping](docs/regulatory/rbi-agentic-ai.md)
shows which safeguards the gate enforces and where operators need additional controls.

## Documentation

The documentation source is in [`documentation/`](documentation/) (MkDocs; `make docs-serve`).
Good places to start:

- [What is closegate?](documentation/for-finance-teams/what-is-closegate.md) for finance teams
- [MCP tools reference](documentation/reference/mcp-tools.md) and [integration patterns](documentation/for-ai-architects/integration-patterns.md) for AI engineers
- [Auditor one-pager](documentation/for-auditors/one-pager.md) and [control mapping](COMPLIANCE.md) for auditors
- [policy.yaml reference](documentation/reference/policy-yaml-reference.md) and the [policy library](documentation/policy-library/)

## Roadmap

Planned work is grouped into milestones; every item is an issue on the
[roadmap board](https://github.com/orgs/esploro-group/projects/1):

- [0.2: controls that match the docs](https://github.com/esploro-group/closegate/milestone/1): the
  LLM-actor materiality gap ([#2](https://github.com/esploro-group/closegate/issues/2), fixed), loading
  `policy.yaml` ([#20](https://github.com/esploro-group/closegate/issues/20), fixed), and installable
  releases ([#3](https://github.com/esploro-group/closegate/issues/3),
  [#6](https://github.com/esploro-group/closegate/issues/6)).
- [0.3: one gate for every action](https://github.com/esploro-group/closegate/milestone/2): AP and
  payment-run controls in the gate ([#30](https://github.com/esploro-group/closegate/issues/30)),
  decision records and policy what-if replay ([#31](https://github.com/esploro-group/closegate/issues/31)),
  policy tests ([#32](https://github.com/esploro-group/closegate/issues/32)), OpenTelemetry
  ([#33](https://github.com/esploro-group/closegate/issues/33)) and a real ingestion connector
  ([#34](https://github.com/esploro-group/closegate/issues/34)).
- [Later: beyond reconciliation and AP](https://github.com/esploro-group/closegate/milestone/3):
  journal entries with period close ([#36](https://github.com/esploro-group/closegate/issues/36)),
  Postgres ([#35](https://github.com/esploro-group/closegate/issues/35)) and a policy proxy for
  third-party MCP servers ([#37](https://github.com/esploro-group/closegate/issues/37)).

Items labelled [`roadmap`](https://github.com/esploro-group/closegate/issues?q=is%3Aopen+label%3Aroadmap)
are larger pieces one person can own end to end. [ROADMAP.md](ROADMAP.md) has the details.

## Contributing and security

Issues and pull requests are welcome; read [CONTRIBUTING.md](CONTRIBUTING.md) first and follow
the [code of conduct](CODE_OF_CONDUCT.md). Run `make test`, `uv run ruff check .` and
`uv run ruff format --check .` before you open a PR (the full list CI runs is in
[AGENTS.md](AGENTS.md)).

Report security issues privately as described in [SECURITY.md](SECURITY.md), not in public issues.
Anything else: [hello@esploro.group](mailto:hello@esploro.group).

Licensed under [Apache-2.0](LICENSE).

## Part of Esploro

closegate is built by [Esploro](https://www.esploro.group), which does evidence-first investment
research and open-sources the tools it builds to do it.

| Project | What it does |
|---|---|
| [sigc](https://github.com/esploro-group/sigc) | The quant's compiler: write an alpha idea in a small signal language, then backtest it and run it in production on the same Rust runtime. |
| [bondfoundry](https://bondfoundry.esploro.group) | An AI assistant for the buy-side fixed-income desk, and a working reference implementation of the FINOS AI Governance Framework v2.0. |
| eventindex | Enterprise event-risk hedging for treasury and risk teams: express timing, regulatory and macro exposures, and clear them through a regulated venue with audit trails. Not public yet. |
| autoxgb | AutoML for financial tabular data, built around XGBoost: walk-forward validation, credit and fraud templates, SHAP explanations and model cards. Not public yet. |

## Further reading

[*Governed by Design*](https://github.com/esploro-group/governed-by-design) is an open book series from Esploro Group Press on building compliant AI agents in financial services. These chapters discuss the problems this project addresses:

- *Implementation & Operations*, Chapter 5: [Policy Enforcement Implementation](https://esploro-group.github.io/governed-by-design/implementation/imp-5/)
- *Architecture & Strategy*, Chapter 5: [Policy Enforcement Architecture](https://esploro-group.github.io/governed-by-design/architecture/arc-5/)
- *Governance & Risk*, Chapter 9: [Control Framework for AI Agents](https://esploro-group.github.io/governed-by-design/governance/gov-9/)

The book's [tools page](https://esploro-group.github.io/governed-by-design/tools/) lists this project next to open-source alternatives.

<!-- contributors:start -->
## Contributors

Thank you to everyone who has contributed:

<a href="https://github.com/ayushdwivedi-stack" title="ayushdwivedi-stack"><img src="https://github.com/ayushdwivedi-stack.png?size=96" width="48" height="48" alt="ayushdwivedi-stack"></a> <a href="https://github.com/Anasshaikh111" title="Anasshaikh111"><img src="https://github.com/Anasshaikh111.png?size=96" width="48" height="48" alt="Anasshaikh111"></a> <a href="https://github.com/BernardoCarvajal" title="BernardoCarvajal"><img src="https://github.com/BernardoCarvajal.png?size=96" width="48" height="48" alt="BernardoCarvajal"></a> <a href="https://github.com/hunkyukang" title="hunkyukang"><img src="https://github.com/hunkyukang.png?size=96" width="48" height="48" alt="hunkyukang"></a> <a href="https://github.com/haseemajaz" title="haseemajaz"><img src="https://github.com/haseemajaz.png?size=96" width="48" height="48" alt="haseemajaz"></a> <a href="https://github.com/Yurii201811" title="Yurii201811"><img src="https://github.com/Yurii201811.png?size=96" width="48" height="48" alt="Yurii201811"></a> <a href="https://github.com/jarojarojaro-jaro" title="jarojarojaro-jaro"><img src="https://github.com/jarojarojaro-jaro.png?size=96" width="48" height="48" alt="jarojarojaro-jaro"></a><a href="https://github.com/neelmali182" title="neelmali182"><img src="https://github.com/neelmali182.png?size=96" width="48" height="48" alt="neelmali182"></a><a href="https://github.com/2k5shubham" title="2k5shubham"><img src="https://github.com/2k5shubham.png?size=96" width="48" height="48" alt="2k5shubham"></a><a href="https://github.com/dhyabi2" title="dhyabi2"><img src="https://github.com/dhyabi2.png?size=96" width="48" height="48" alt="dhyabi2"></a><a href="https://github.com/osamaPY" title="osamaPY"><img src="https://github.com/osamaPY.png?size=96" width="48" height="48" alt="osamaPY"></a><a href="https://github.com/gillimo" title="gillimo"><img src="https://github.com/gillimo.png?size=96" width="48" height="48" alt="gillimo"></a><a href="https://github.com/abdelrahmanwesamgad" title="abdelrahmanwesamgad"><img src="https://github.com/abdelrahmanwesamgad.png?size=96" width="48" height="48" alt="abdelrahmanwesamgad"></a> <a href="https://github.com/vidde7" title="vidde7"><img src="https://github.com/vidde7.png?size=96" width="48" height="48" alt="vidde7"></a> <a href="https://github.com/kindragos" title="kindragos"><img src="https://github.com/kindragos.png?size=96" width="48" height="48" alt="kindragos"></a> <a href="https://github.com/jishnu1202" title="jishnu1202"><img src="https://github.com/jishnu1202.png?size=96" width="48" height="48" alt="jishnu1202"></a><a href="https://github.com/sunny-chokshi" title="sunny-chokshi"><img src="https://github.com/sunny-chokshi.png?size=96" width="48" height="48" alt="sunny-chokshi"></a><a href="https://github.com/chronostrophe" title="chronostrophe"><img src="https://github.com/chronostrophe.png?size=96" width="48" height="48" alt="chronostrophe"></a><a href="https://github.com/athna" title="athna"><img src="https://github.com/athna.png?size=96" width="48" height="48" alt="athna"></a><a href="https://github.com/CerealNose" title="CerealNose"><img src="https://github.com/CerealNose.png?size=96" width="48" height="48" alt="CerealNose"></a><a href="https://github.com/JayadityaVetsa" title="JayadityaVetsa"><img src="https://github.com/JayadityaVetsa.png?size=96" width="48" height="48" alt="JayadityaVetsa"></a><a href="https://github.com/suirindo" title="suirindo"><img src="https://github.com/suirindo.png?size=96" width="48" height="48" alt="suirindo"></a><a href="https://github.com/ayishing" title="ayishing"><img src="https://github.com/ayishing.png?size=96" width="48" height="48" alt="ayishing"></a>

Want to join them? Pick a [good first issue](https://github.com/esploro-group/closegate/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22+no%3Aassignee), comment to claim it, and see [CONTRIBUTING.md](CONTRIBUTING.md).
Your merged work also counts toward **[Esploro talent](https://github.com/esploro-group/talent)**, the hub where organisations find and hire people who have shipped esploro-group projects.
<!-- contributors:end -->
