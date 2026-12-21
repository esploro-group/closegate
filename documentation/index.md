---
title: closegate — the policy chokepoint for finance AI agents
description: Open-source reference architecture for finance teams putting AI agents in front of close, reconciliation, and AP — with SoD, HITL, materiality, and an append-only audit log preserved.
schema_type: FAQPage
faq:
  - question: What is closegate?
    answer: closegate is an open-source policy gate, audit log, HITL approval envelope, and four-dimension eval harness shipped as an MCP server. It sits between any LLM-driven finance agent (reconciliation, AP three-way match, journal entries) and the systems of record, enforcing segregation-of-duties, materiality thresholds, and an append-only audit log that an external auditor can replay.
  - question: Who is closegate for?
    answer: Three primary audiences. Finance teams (controllers, FP&A, AP) piloting an AI agent against a real close cycle. AI architects wiring closegate as the policy chokepoint for agentic workflows built on MCP, LangGraph, Mastra, or the Claude Agent SDK. CTOs and engineering leads evaluating the architecture, MCP design, audit log internals, and threat model.
  - question: Why open-source?
    answer: Every funded vendor in finance automation (BlackLine, FloQast, Numeric, Ramp, Brex, Vic.ai, AppZen) shipped agentic products in 2025–2026, but all of them keep the policy gate — the chokepoint that enforces SoD, materiality, HITL, and audit — closed-source. closegate ships that gate openly so finance teams can pilot agents safely against real policies and auditors can read the rules.
  - question: How is it different from BlackLine or FloQast?
    answer: closegate is the open-source reference architecture; BlackLine and FloQast are commercial reconciliation suites. closegate is MCP-native (any LLM, any framework), Decimal-safe end-to-end, ships a four-dimension eval harness, and exposes the policy gate as inspectable Python rather than a closed control matrix. Pricing is Apache-2.0 (free) versus six-figure ACVs.
  - question: What does the MCP server expose?
    answer: The server exposes 19 tools across tiers T0–T3 for reconciliation, AP three-way matching, escalations and audit queries. Run the CLI command `closegate-engine policy-migrate` to migrate policies. See `mcp/server.json` for the manifest. Registry publication is pending.
---

# closegate — the policy chokepoint for finance AI agents

<div class="answer-box" markdown>
**closegate** is open-source software that lets you put an AI agent in front
of close, reconciliation, and AP three-way match — without losing the controls
SOX, your external auditor, and your own conscience require. It ships the
policy gate, audit log, HITL approval envelope, and four-dimension eval harness
as an [MCP server](reference/mcp-tools.md) you install in one line. Built for
finance teams, AI architects, and CTOs evaluating LLM agents in production
finance workflows.
</div>

![closegate — GL and subledger flows route through a tier-gated policy chokepoint before settling downstream](assets/hero-policy-gate.svg){ width="720" }

<!-- DEMO VIDEO PLACEHOLDER
     Target: assets/demos/recon-close.mp4 — 30-90s Loom of one close.
     Embed once recorded:
       <p align="center">
         <video controls width="720" poster="assets/demos/recon-close-thumbnail.png">
           <source src="assets/demos/recon-close.mp4" type="video/mp4">
         </video>
       </p>
-->

## Pick your path

<div class="cg-personas" markdown>

<a href="for-finance-teams/what-is-closegate/" class="cg-persona-card finance" markdown>
### 📊 Finance teams
Controllers, FP&A, AP managers piloting an AI agent against a real close
cycle. Plain-English what-it-is, what-changes, and a 30/60/90 pilot plan.
**[For finance teams →](for-finance-teams/what-is-closegate.md)**
</a>

<a href="for-ai-architects/" class="cg-persona-card ai" markdown>
### 🧠 AI architects
LLM engineers wiring closegate as the policy chokepoint for agentic
workflows. MCP-as-contract, gate pattern, model-agnostic design, eval harness.
**[For AI architects →](for-ai-architects/index.md)**
</a>

<a href="for-engineers/architecture-at-a-glance/" class="cg-persona-card cto" markdown>
### ⚙️ CTOs &amp; engineers
Architecture overview, MCP design rationale, audit log internals,
concurrency model, threat model, and extension points.
**[For engineers →](for-engineers/architecture-at-a-glance.md)**
</a>

<a href="for-auditors/one-pager/" class="cg-persona-card auditor" markdown>
### 🛡️ Auditors
Control mapping to SOC 2 / NIST AI RMF / PCAOB / SOX 404, sample PBC list,
60-minute walkthrough script. Built to be read in one sitting.
**[For auditors →](for-auditors/one-pager.md)**
</a>

</div>

## At a glance

| | |
|---|---|
| **License** | Apache-2.0 ([LICENSE](https://github.com/esploro-group/closegate/blob/main/LICENSE)) |
| **Language** | Python 3.12+ engine and policy; TypeScript / Vue for the workspace UI |
| **Install path** | `claude mcp add` or a JSON config block for Claude Desktop, Cursor and VS Code; see [MCP server](reference/mcp-server.md) |
| **MCP tools shipped** | 18, tier-routed T0–T3 |
| **State machines** | 7 (match, approval, workflow run, agent session, ingestion job, exception, period close) |
| **Vendor adapters** | 7 (Stripe, Plaid, Mercury, QuickBooks, NetSuite, Codat, Merge) + CSV + BYO |
| **Calendars** | US Federal / NYSE / SIFMA, EU TARGET2, UK BACS, JP TSE / BoJ, IN NSE / BSE, **AU ASX, CA TSX** (M7) |
| **FX adapters** | `fixed` (policy.yaml table), `ecb_daily` (ECB free feed), `open_exchange_rates` scaffold — pluggable via `CLOSEGATE_FX_ADAPTER` (M7) |
| **Intercompany matcher** | `none`, `account_code_pair`, `json_rules` — pluggable via `CLOSEGATE_IC_MATCHER` (M7) |
| **Seed packs** | 6 — `saas`, `acme`, `holdco`, `fintech`, `jp-multi`, `apac-holdco` (M7) |
| **Eval harness** | 4 dimensions — matching accuracy, policy enforcement, adversarial robustness, latency |
| **Test suite** | **986** tests passing |
| **Status** | Alpha — pre-1.0; M7 (SOC 2 Type 2 monitoring, jurisdictions, FX/IC matcher, ROI widget) shipped 2026-05. See [versioning + deprecation policy](about/versioning-and-deprecation.md) |

## Why this exists

Finance teams in 2026 face a contradiction. The pressure to put AI agents in
front of close, reconciliation, and AP cycles is real — Gartner names AI talent
acquisition the top 2026 CFO priority. But the agents that actually *act* on
financial systems need governance that the audit profession recognises:
per-agent identity, segregation of duties, materiality thresholds, mandatory
human-in-the-loop on irreversible actions, and an append-only audit log that
an external auditor can replay.

Commercial vendors solve this privately and won't share the architecture —
it's their compliance moat. There's no neutral OSS reference for "how to put
an AI agent in your finance stack and survive the audit." closegate is that
reference. Read more in [why open source](about/why-open-source.md).

## The four pillars

| Pillar | What it is | Where it lives |
|---|---|---|
| **[Policy gate](concepts/the-policy-gate.md)** | Single chokepoint every state-changing tool call passes through. Tier-routes by reversibility (T0 read-only, T1 reversible, T2 reversible + above-materiality requires HITL, T3 irreversible requires dual-HITL). | `packages/closegate_policy/` |
| **[Audit log](concepts/audit-trail.md)** | Append-only SQLite table with `BEFORE UPDATE` / `BEFORE DELETE` triggers. Every gate decision records the verbatim policy rule + JSON-pointer source for [reasoning replay](concepts/reasoning-replay.md). | `packages/closegate_engine/` |
| **[HITL approval envelopes](concepts/hitl-approvals.md)** | LLM proposes, human confirms via a different actor identity. SoD enforced server-side. | `packages/closegate_agent/` |
| **[Eval harness](about/eval-leaderboard.md)** | Four dimensions: matching accuracy, policy enforcement, adversarial robustness, latency. Continuous evaluation as a SOC 2 monitoring control. | `eval/` |

## High-intent answers

The five most-asked questions, answered in 60 seconds each:

- [How do I add human-in-the-loop approval to an AI agent doing journal entries?](questions/how-to-add-human-in-the-loop-to-ai-agents.md)
- [Is there an open-source reconciliation MCP server?](questions/open-source-reconciliation-mcp-server.md)
- [What SOC 2 controls cover LLM tool use in finance close?](questions/soc-2-controls-for-llm-tool-use.md)
- [How do I reconcile bank statements with an AI agent?](questions/reconcile-bank-statements-with-ai-agent.md)
- [What's a self-hosted alternative to BlackLine / FloQast with AI?](questions/self-hosted-alternative-to-blackline-floqast.md)

→ [See all 15 high-intent question pages](questions/index.md)

## Built for

<!-- LOGO STRIP PLACEHOLDER
     Target: assets/adopters/{name}-logo.svg for each pilot/adopter that
     consents to be listed. Until then, this section stays in narrative
     form. Replace with:
       <p align="center">
         <img src="assets/adopters/acme.svg" height="40" alt="Acme">
         <img src="assets/adopters/foo.svg"  height="40" alt="Foo Co">
       </p>
-->

Pre-IPO SaaS startups bringing AI into a SOX-readiness path. Multi-entity
holdcos with US + EU + APAC close-window overlaps. Mid-market controllers
moving off spreadsheets. Solo finance leads who can't justify a six-figure
suite. AI architects evaluating MCP-native frameworks for finance workflows.

## Continue from here

- [Install + quickstart](https://github.com/esploro-group/closegate#quick-start)
- [3-minute demo script](about/demo-script.md)
- [Roadmap](about/roadmap.md) — pre-1.0 milestones
- [Glossary](glossary.md) and [FAQ](faq.md)
- [GitHub repository](https://github.com/esploro-group/closegate)
