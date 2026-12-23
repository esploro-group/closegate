---
title: closegate stakeholder briefing template
description: A 30-minute briefing template for the CFO, CIO, audit committee chair, and CISO before kicking off a closegate pilot — slide-by-slide speaker notes and framing.
---

# Stakeholder briefing

<div class="answer-box" markdown>
**This is a template for the 30-minute briefing** you give to your CFO, CIO, audit committee chair, and CISO before kicking off a closegate pilot. Treat the bulleted sections as speaker notes and use the headings as slides if you are presenting in a deck format. The briefing frames closegate as an open-source policy gate plus audit log — not SaaS, not a vendor, not a replacement ERP — and lands the 90-day go/no-go decision up front.
</div>

A template for the 30-minute briefing you give to your CFO, CIO,
audit committee chair, and CISO before kicking off a closegate pilot.

Treat the bulleted sections as speaker notes. Use the headings as
slides if you're presenting in a deck format.

## Slide 1 — what we're piloting

closegate is an open-source policy gate + audit log for finance AI
agents. It is **not** a SaaS product, not a vendor we're paying, and
not a replacement for our ERP. It sits between AI agents (Claude,
Cursor, custom) and our existing ledger, enforcing the same
controls we'd enforce on a human — segregation of duties,
materiality thresholds, audit logging, HITL approvals.

We're piloting it for **reconciliation** (and optionally AP 3-way
match) for 90 days. At day 90 we have a documented go/no-go
decision.

## Slide 2 — what changes for the team

| Today | With closegate |
|---|---|
| Reconciliation lives in Excel + email | Lives in the closegate workspace + Slack/Teams notifications |
| Approvals happen ad-hoc | Every approval goes through the policy gate; audit trail captures actor + rationale + clause |
| AI tools sit outside the audit boundary | AI tools talk to our data through MCP, fully audit-logged per session |
| "Did this match get reviewed?" requires asking the team | The audit log answers in seconds |

The team learns one new workspace. The auditor gets a richer audit
trail. Everything else stays the same — same ledger, same
counterparties, same close cadence.

## Slide 3 — what changes for the auditor

The auditor's question changes from *"how did this match get
reviewed?"* to *"show me the audit row."* That row carries:

- The actor identity (per-user IdP, not shared logins)
- The verbatim policy clause that authorized the transition
- The before/after state
- The rationale
- The hash chain back to the prior event

This is a stronger posture than the manual Excel + email status quo.
The [auditor one-pager](../for-auditors/one-pager.md) is the
artefact to share before the pilot starts.

## Slide 4 — what changes for the CFO

| Lever | Pre-closegate | Post-closegate (steady state) |
|---|---|---|
| Hours per close | $X | ~$0.7X (target) |
| Audit-prep hours | $Y | ~$0.5Y (target) |
| Time-to-flag an anomaly | days | minutes |
| Compliance posture | "we have controls" | "here is the audit log" |

See [for-cfos / roi-calculator.md](../for-cfos/roi-calculator.md)
for the parameterised ROI tool — plug in your team size and close
days to get your own dollar number.

## Slide 5 — what changes for the CIO / IT

- closegate runs on our own infrastructure. SQLite for the
  reference workflow; Postgres-compatible for production scale.
- No new vendor relationship. Open source under
  [Apache-2.0](https://github.com/esploro-group/closegate/blob/main/LICENSE);
  the framework is pip-installable.
- Engineering touch: one engineer week of setup, then ~1 hour/week
  of ongoing for upgrades + on-call.
- Identity flows through our IdP — no new account proliferation.

## Slide 6 — what changes for the CISO

- Audit log is append-only at the SQLite trigger level; tamper-
  evident via hash chain.
- All AI-agent decisions are audit-logged per-session with the LLM
  identity tagged. We can answer "which agent made this decision"
  for any historical event.
- SoD is enforced by the gate, not by team discipline. A compromised
  single account can't approve + payment-submit in the AP flow —
  the gate rejects.
- Threat model in
  [`SECURITY.md`](https://github.com/esploro-group/closegate/blob/main/SECURITY.md).
  Pre-pilot review by the security team is on the
  [30/60/90 pilot plan](30-60-90-pilot-plan.md) at week 1.

## Slide 7 — what we need from each stakeholder

| Stakeholder | What we need |
|---|---|
| CFO | sign-off on the pilot budget (engineering hour + audit-team hours); attendance at the day-90 readout |
| CIO | greenlight to deploy on our infra; IdP integration if not already present |
| Audit committee | sign-off on the pilot's `policy.yaml` before day 1 |
| CISO | security review during week 1; sign-off on `SECURITY.md` threat-model coverage for our environment |
| Controller | name + train 3 distinct human approvers; commit 1 close cycle to running on closegate |

## Slide 8 — risks we've already considered

| Risk | Mitigation |
|---|---|
| Pilot succeeds but framework is open-source — what about support? | The framework's PyPI publish + MCP-registry presence + active GitHub Discussions are the support model. For enterprise SLAs the maintainer organization forms at v1.0. |
| AI agent makes a wrong call | The policy gate refuses anything material without human confirmation. The agent cannot reach T3 actions structurally. |
| Audit trail tampering | Append-only SQLite triggers plus a SHA-256 hash chain; `audit verify` checks both. The chain does not catch rows cut from the end, so record the head hash it prints and back up the database to immutable storage. |
| Data drift between pilot start and production | The eval harness runs nightly and re-checks the same numbers; drift surfaces within a day. |
| Team rejects the new workflow | The pilot success criteria include a 1–5 team satisfaction score; we walk away if ≤ 3 average. See [pilot-success-criteria](pilot-success-criteria.md). |

## Slide 9 — what happens if we go ahead

- **Week 1:** Engineering deploys; security reviews; auditor briefed
  with the [one-pager](../for-auditors/one-pager.md).
- **Weeks 2–4:** Shadow run — closegate ingests production data but
  the team works the queue without auto-confirm.
- **Weeks 5–8:** HITL run — closegate is the system of record; team
  approves everything by hand.
- **Weeks 9–12:** Selective auto-confirm — exact matches below
  materiality on non-sensitive accounts begin auto-confirming. The
  [automation comfort ladder](automation-comfort-ladder.md)
  governs.
- **Day 90:** Readout against
  [pilot success criteria](pilot-success-criteria.md). Go/no-go.

## Slide 10 — what happens if we don't

We're not the first organisation to face the "AI agents in finance"
question. The two non-pilot options:

1. **Buy a closed-source vendor's agentic product.** Ramp / Brex /
   Numeric / BlackLine all ship this in 2025-2026. The control
   layer is opaque; the audit story is "trust the vendor's SOC 2."
   Lock-in is real.
2. **Ignore the trend.** Your peers in the industry adopt; your
   audit team eventually asks why your controls don't keep up. Six
   months from now this conversation happens with more pressure
   and less time.

The third option — closegate's pilot — costs us 90 days of
controlled experiment to learn what's true.

## Q&A

The most-asked questions and their answers live in
[`faq.md`](../faq.md). Hand it out alongside this deck.

## Companion artifacts

- [Pitch deck](../for-cfos/pitch-deck.md) — the CFO's deeper read
- [ROI calculator](../for-cfos/roi-calculator.md) — parameterised
- [Auditor one-pager](../for-auditors/one-pager.md) — for the
  audit committee
- [30/60/90 pilot plan](30-60-90-pilot-plan.md) — what week 1
  actually looks like
- [Risk register impact](../for-cfos/risk-register-impact.md) —
  pre-empts the CISO's first question
