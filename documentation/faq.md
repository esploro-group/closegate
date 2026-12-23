---
title: closegate FAQ — answers to the 30 questions adopters actually ask
description: Plain answers to the questions finance teams, AI architects, auditors, and CFOs actually ask about closegate. Organized by audience; cross-linked into the deep docs.
schema_type: FAQPage
---

# Frequently asked questions

<div class="answer-box" markdown>
The 30-ish questions adopters actually ask about closegate, organized by
audience. Pulled from real pilots, sales conversations, and GitHub Issues.
If your question isn't here, [open a Discussion](https://github.com/esploro-group/closegate/discussions)
or check the [high-intent questions](questions/index.md) collection.
</div>

## For finance teams

### Will this replace my analysts?

No. closegate handles the easy 60% of long-tail matches automatically and
surfaces the 40% that need judgment to a human. Your senior analysts spend
more time on judgment work and less on eyeballing.

### Will my external auditor accept this?

Yes, if you brief them early. Walk them through
[COMPLIANCE.md](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md)
and the [auditor one-pager](for-auditors/one-pager.md) before they're
testing your controls. Most auditors are positively impressed by the
verbatim-rule-text discipline — it's better evidence than spreadsheet-
based reconciliation produces.

### What if the LLM hallucinates?

The policy gate doesn't care what the LLM says. Every state change goes
through `policy.gate(...)` which enforces SoD, materiality, and account-
sensitivity rules server-side. The LLM has no path to bypass these. See
[Segregation of duties](concepts/segregation-of-duties.md).

### What if I disagree with the agent?

Reject the proposal. The audit log records your rejection + your rationale.
The agent doesn't argue; it moves on. If a category of disagreement is
recurring, that's a `policy.yaml` tuning conversation, not a fight with
the AI.

### How long does the pilot take?

30 days for shadow run, 30 days for parallel run, 30 days for audit-
walkthrough package + go-live decision. See the
[30/60/90 pilot plan](adoption/30-60-90-pilot-plan.md).

### What data does closegate need?

At minimum, three months of GL exported as JSON or CSV plus a matching
subledger or bank feed for the same period. See the
[data readiness checklist](concepts/where-data-comes-from.md#the-data-readiness-checklist).

### Can my team use closegate without engineering help?

Operationally yes, but installation needs an engineer for the first 90
days. After that, ongoing changes (policy edits, threshold tuning) are
self-service for the controller via PR-style review.

### What happens during close-week?

Same workflow as today: pull data, reconcile, review exceptions, sign
off. closegate changes who does the easy 60% (the agent) and surfaces the
40% to your team in an inbox. Wall-clock time goes down; cognitive load
shifts from eyeballing to judgment.

### How do I tune the materiality threshold?

Edit `policy.yaml`. PR-review per your team's normal process. See
[Materiality](concepts/materiality.md) for the calibration framing.

### What if I don't trust the agent's reasoning?

Read the audit row. Every match has the agent's reasoning attached, plus
the gate decision, plus the human approver's rationale. If you disagree
with the reasoning, reject the match — no harm done.

---

## For CFOs

### What's the ROI?

For a Series A B2B SaaS: roughly 20–30 controller-hours/month saved in
year one, climbing to 40–50 hours/month in year two as the policy
matures. Audit-prep effort drops 25–50%. See the
[ROI calculator](for-cfos/roi-calculator.md) for your specific numbers.

### What's the year-one cost?

~$32–67k for teams with internal engineering: implementation +
hosting + Anthropic API + minor compliance overhead. Commercial vendors
in the same category cost $50–200k/year. See
[Total cost of ownership](for-cfos/total-cost-of-ownership.md).

### How does this change my AI risk register?

Materially — the standard "AI is a black box" risk gets reclassified
from medium-high to low because the policy gate enforces controls
server-side regardless of LLM output. See
[Risk register impact](for-cfos/risk-register-impact.md).

### Can my CISO approve this?

Yes if you walk them through the threat model. Each of T1–T6 in
[SECURITY.md](https://github.com/esploro-group/closegate/blob/main/SECURITY.md)
has a specific mitigation. Most CISOs are more comfortable with closegate
than with their existing closed-source SaaS reconciliation vendor because
they can audit the source.

### What about lock-in?

None. Your data lives in your SQLite (or PostgreSQL via M5). The framework
is OSS. You can fork, extend, replace closegate at any point. Compare to
commercial vendors where your data lives in their proprietary schema.

### Should I buy commercial instead?

If you have no internal engineering team, yes — pay the license and get
24/7 support. If you have engineering, closegate's TCO is materially
better and you preserve optionality. See
[TCO](for-cfos/total-cost-of-ownership.md).

---

## For auditors

### Where do I find the verbatim rule text?

Every blocked event in `audit_events.payload_json` has a `rule_text` and
`rule_source` field. The text is byte-for-byte from the policy file in
effect at decision-time. See
[Audit trail](concepts/audit-trail.md) for sample queries.

### How do I test segregation of duties?

Sample 25 random above-materiality `MATCH_CONFIRMED` events; for each,
verify `actor_id != m.proposed_by` (where `m` is the joined `matches`
row) and `actor_id` starts with `human:`. See
[For auditors: control mapping](for-auditors/control-mapping-detailed.md).

### How do I verify tamper-evidence?

`closegate-engine audit verify` checks, without writing anything, that the
BEFORE UPDATE / BEFORE DELETE triggers are in place and that the hash chain
over `audit_events` is unbroken; it names the first edited, removed or
reordered row. It cannot see rows cut from the end, so keep the head hash it
prints (see [Audit trail](concepts/audit-trail.md#hash-chain)). Or interactively try
`UPDATE audit_events SET rationale = 'tampered' WHERE id = 1;` — it
should raise SQLITE_CONSTRAINT.

### What's the retention policy?

closegate imposes none. The financial-services norm is **7 years** per
SEC 17 CFR 240.17a-4. Configure your backup pipeline accordingly. See
[Audit trail](concepts/audit-trail.md#retention).

### Has this been SOC 2 attested?

The library hasn't (it's open-source). Your *deployment* of closegate
becomes part of your SOC 2 scope, but you do that work yourself.
See the COMPLIANCE.md preamble.

### What's the worst case?

A determined attacker with database access could copy `recon.db`,
modify it offline, and replace it. The in-process triggers don't help
against offline tampering. The mitigation is operational — daily
snapshots to immutable cold storage; CI-driven SHA-256 comparison.
Hash-chained audit (M5) is the cross-process answer.

---

## For engineers

### What's the runtime architecture?

Three packages: `closegate_policy` (the headline; no engine deps),
`closegate_engine` (matchers + MCP server + SQLite), `closegate_agent`
(FastAPI + Claude Agent SDK). The agent talks to the engine over MCP
HTTP, never via Python imports. See
[Architecture at a glance](for-engineers/architecture-at-a-glance.md).

### How do I add a new ingestion adapter?

Implement the `IngestionAdapter` Protocol. See
[Bring your own](integrations/bring-your-own.md) for the worked example.

### How do I add a new MCP tool?

Decorate with `@register_tool(tier=Tier.T1, ...)` and `@app.tool()`. See
[Extending closegate](for-engineers/extending-closegate.md).

### How do I run my own gate without the engine?

Use `closegate_policy.gate.evaluate()`. Build `MatchContext`, `ActorContext`,
`PolicyConfig` from your own record shapes. See
[Concurrency model](for-engineers/concurrency-model.md) for the txn pattern.

### Do I need PostgreSQL?

No, SQLite handles up to ~1M rows comfortably with WAL mode. PostgreSQL
adapter is M5 roadmap. For multi-region deployments you'd want it
sooner; for typical Series-A scale, SQLite is genuinely fine.

### How does the LLM not impersonate the human?

Identity is bound to the HTTP transport (`X-Actor-Id` header set by the
FastAPI session middleware), not to a tool parameter. Tools never accept
`actor_id`. The LLM has no tool that touches the transport headers. See
[Segregation of duties](concepts/segregation-of-duties.md).

### What happens if a tool call retries?

If the tool was called with an `idempotency_key`, the second call returns
the prior response from the `idempotency_keys` table without re-running
the work. See [Concurrency model](for-engineers/concurrency-model.md).

### How do I test FSM behavior?

Hypothesis property tests for all 7 FSMs ship in
`packages/closegate_policy/tests/test_fsm_properties.py`. Pattern:
generate random transitions, assert invariants. See
[Adding a state machine](for-engineers/extending-closegate.md#7-add-a-new-state-machine).

### Can I run multiple closegate instances against the same DB?

Yes, with care. SQLite WAL mode handles concurrent readers + a single
writer; for multi-writer setups use the
[advisory lock](for-engineers/concurrency-model.md#usage-advisory) per
logical key (workflow, period, entity).

### What's the upgrade path?

Pre-1.0: pin minor versions (`closegate-policy==0.X.Y`); minor releases
may contain breaking changes. v1.0 stabilizes API; LTS branch promised
at 1.0. See [ROADMAP.md](https://github.com/esploro-group/closegate/blob/main/ROADMAP.md#versioning-policy-pre-10).

---

## For everyone

### Is closegate production-ready?

It's **alpha**. The reconciliation reference workflow is end-to-end
functional with 413 passing tests; the policy primitives are stable.
Use in production at your own risk; the v1.0 release stabilizes the
API + adds a SOC 2 readiness mapping.

### Why "closegate"?

Two reasons: (a) "close" as in financial close, (b) "gate" as in policy
chokepoint. Together: the gate that controls finance close. Tagline: "the
policy chokepoint for finance AI agents."

### Why open source?

Because every commercial competitor's policy gate is closed-source — and
that's their compliance moat. closegate gives you the moat openly so
your due diligence and your auditor walkthrough are reviewable. See
[Why open source](about/why-open-source.md).

### Who maintains this?

Currently solo-maintained. A formal maintainer organization forms at
v1.0. RFC process bootstraps once external integrators arrive. See
[ROADMAP.md](https://github.com/esploro-group/closegate/blob/main/ROADMAP.md).

### How do I contribute?

Issue first, PR second. Small fixes (typos, docs, lint) are always
welcome via direct PR; larger changes need an issue discussion. See
[CONTRIBUTING.md](https://github.com/esploro-group/closegate/blob/main/CONTRIBUTING.md).

### How do I report a security issue?

Email the maintainer privately (contact in `SECURITY.md`); do not open a
public GitHub issue. See
[SECURITY.md disclosure timeline](https://github.com/esploro-group/closegate/blob/main/SECURITY.md#disclosure-timeline-policy).

---

## Where to go next

- [Glossary](glossary.md) — the tech ↔ finance vocabulary
- [What is closegate?](for-finance-teams/what-is-closegate.md) — the overview
- [30/60/90 pilot plan](adoption/30-60-90-pilot-plan.md) — when you're ready to try
