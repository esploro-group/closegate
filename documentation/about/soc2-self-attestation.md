---
title: closegate SOC 2 self-attestation template
description: Board / audit-committee-ready self-attestation template that bridges adopter operational controls to closegate code controls before formal CPA engagement.
---

# SOC 2 self-attestation template

<div class="answer-box" markdown>
**A fillable self-attestation that an adopter's CISO + CFO can sign for
their board before engaging a CPA firm.** Not a SOC 2 report; it does
not substitute for one. It is the artifact your audit committee asks
for in the year *before* a formal Type 1, mapping the organizational
controls only you can enforce to the closegate code controls already
enforced at `file:line` and grep-verifiable. Refresh quarterly; hand it
to the auditor on day one.
</div>

## 1. Purpose

This template lets a closegate adopter produce a signed, board-ready
self-attestation that summarises the deployment's posture against the
SOC 2 Trust Services Criteria.

**What this is:**

- A quarterly internal control statement, suitable for an audit
  committee read-out.
- A bridge document between organizational controls (your work) and
  the code controls closegate already enforces (citable to
  `file:line` in this repository).
- The standing artifact you hand a CPA firm on day one of a formal
  engagement.

**What this is not:**

- A CPA-attested SOC 2 Type 1 or Type 2 report.
- A substitute for an external audit.
- A statement about closegate-the-library; closegate is OSS and
  unattested. This document is about *your deployment* of closegate.

The full readiness path from this template through Type 1 to Type 2
attestation lives in
[soc2-readiness.md](soc2-readiness.md).

## 2. How to use

1. Copy this file into your internal compliance repo (the OSS license
   permits this).
2. Replace every `[BRACKETED VALUE]` with your own.
3. Walk each TSC row with the responsible owner and update the status
   (`Operating` / `Partial` / `Gap`) plus any remediation note.
4. Have the CISO and CFO sign the cover page.
5. File quarterly. Re-sign at the start of each quarter; archive the
   prior version with the audit committee minutes.

The closegate-side citations (`packages/.../file.py:NN`) are pinned to
the current `main`. If you fork or pin a release, update the line
numbers when you refresh.

## 3. Cover page

| Field | Value |
|---|---|
| Company | `[YOUR COMPANY NAME]` |
| Period | `[QUARTER ENDING YYYY-MM-DD]` |
| Scope | The production closegate deployment serving `[BUSINESS UNIT / LEGAL ENTITY]` |
| closegate version | `[GIT SHA OR RELEASE TAG]` |
| Signing officer (CISO) | `[NAME, TITLE]` |
| Signing officer (CFO) | `[NAME, TITLE]` |
| Audit committee chair | `[NAME]` |
| External auditor (if engaged) | `[FIRM NAME]` or "Not yet engaged" |

## 4. Trust Services Criteria checklist

Mark each row **Operating** (control is in place and tested),
**Partial** (in flight; named remediation), or **Gap** (acknowledged
absence with target date).

### CC1 — Control environment

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Tool authority matrix | `@register_tool` decorator with explicit tier on every callable: `packages/closegate_policy/src/closegate_policy/tiers.py:99-132`. | Org chart + delegation-of-authority policy; named owner for each actor pool. | `[Operating / Partial / Gap]` |
| Code of conduct & ethics | — | Signed annually by all engineers + finance staff. | `[...]` |

### CC2 — Communication and information

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Verbatim rule text on every decision | Gate writes the policy rule text + JSON-pointer source into `audit_events.payload_json`: `packages/closegate_engine/src/closegate_engine/store/schema.sql:61-76`. | Internal training so reviewers know how to read the rule text; incident-communication runbook. | `[...]` |

### CC3 — Risk assessment

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Threat-model surface (LLM, gate bypass, replay) | Documented in `SECURITY.md`; eval harness has an adversarial-robustness dimension at `eval/dimensions/adversarial_robustness.py`. | Annual enterprise risk assessment that explicitly enumerates the AI-agent risk register entry. | `[...]` |

### CC4 — Monitoring activities

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Continuous monitoring (4 eval dimensions) | `eval/runner.py` + `eval/dimensions/*.py` run matching accuracy, policy enforcement, adversarial robustness, latency. | Schedule the eval nightly; alert on regression; archive `evals/results/<timestamp>/` for the full period. | `[...]` |
| Deficiency follow-up | Outbox dead-letter rows write a permanent `OUTBOX_DEAD_LETTER` audit row at `packages/closegate_engine/src/closegate_engine/workers/outbox.py:51`. Drift detection: `eval/regenerate.py`. | Triage queue for dead-letter alerts; weekly review meeting; ticket tracker. | `[...]` |

### CC5 — Control activities

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Tier model + FSM-codified workflows | `packages/closegate_policy/src/closegate_policy/tiers.py:43-72`, `packages/closegate_policy/src/closegate_policy/fsm/*.py` (7 workflow FSMs). | Periodic `policy.yaml` review; approve per-entity overrides via `_effective_materiality` at `packages/closegate_policy/src/closegate_policy/gate.py:157`. | `[...]` |

### CC6 — Logical and physical access

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Per-actor identity, transport-bound | `packages/closegate_agent/src/closegate_agent/auth/middleware.py`; OIDC backend stub at `packages/closegate_agent/src/closegate_agent/auth/oidc.py`; header-trust backend with env override at `packages/closegate_agent/src/closegate_agent/auth_backend.py:98-186`. | Operate the IdP (Okta / Azure AD / Google Workspace); enforce MFA; quarterly access review; firewall the engine off the public internet. | `[...]` |
| Credential revocation | Actor records support suspension (`status` and `suspended_*` columns at `packages/closegate_engine/src/closegate_engine/store/schema.sql:11-25`). The engine refuses every state change by a suspended actor in the same transaction as the gate and audits each refusal (`packages/closegate_engine/src/closegate_engine/engine/actor_control.py:63-165`). `closegate-engine actor suspend` / `actor resume` writes `ACTOR_SUSPENDED` / `ACTOR_RESUMED` audit rows; a resume needs a different human (`packages/closegate_engine/src/closegate_engine/engine/actor_control.py:190-266`). See [Suspending an agent](../concepts/agent-kill-switch.md). | Joiner/mover/leaver process tied to your HRIS that runs `actor suspend` for leavers; named SLA for de-provisioning; review `actor list --suspended`. | `[...]` |

### CC7 — System operations

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Detection of policy violations | Every blocked event writes a `POLICY_VIOLATION` audit row with verbatim rule text. | Page on-call on `POLICY_VIOLATION` spike; incident playbook tested quarterly. | `[...]` |
| Append-only audit log | `audit_no_update` + `audit_no_delete` triggers at `packages/closegate_engine/src/closegate_engine/store/schema.sql:79-85`. | Backup the DB to immutable cold storage with 7-year retention; document the restore drill. | `[...]` |
| Availability — stalled FSM recovery | Recovery sweeper at `packages/closegate_engine/src/closegate_engine/workers/recovery_sweeper.py`. | Monitor sweeper liveness; alert on lag. | `[...]` |

### CC8 — Change management

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Documented deprecation policy | `docs/DEPRECATION.md`. | Subscribe to closegate releases; schedule a quarterly deprecation review. | `[...]` |
| `policy.yaml` migration codemod | `packages/closegate_policy/src/closegate_policy/migrations.py`. | PR-review every `policy.yaml` change; require sign-off from a named control owner. | `[...]` |

### CC9 — Risk mitigation

| Aspect | closegate's contribution | Your responsibility | Status |
|---|---|---|---|
| Dual-human enforcement on irreversible actions | `packages/closegate_policy/src/closegate_policy/tiers.py:68-72` (`Tier.T3.requires_dual_approval`); `fsm/period_close.py`, `fsm/payment_run.py`. | Maintain a sufficient approver pool that distinct-human can be satisfied without a single point of failure. | `[...]` |

## 5. Sample exception log (past quarter)

A fillable summary of the gate refusals + escalations from the period.
Pull the counts from your `audit_events` table; the example queries
live in [for-auditors/audit-evidence-package.md](../for-auditors/audit-evidence-package.md).

| Event type | Count | Notes / themes | Owner |
|---|---|---|---|
| `POLICY_VIOLATION` | `[N]` | `[e.g. "3 attempts to confirm above-materiality without rationale, all from one engineer's session"]` | `[NAME]` |
| `MATCH_REJECTED` (by human) | `[N]` | `[themes]` | `[NAME]` |
| `EXCEPTION_ESCALATED` | `[N]` | `[themes]` | `[NAME]` |
| `OUTBOX_DEAD_LETTER` | `[N]` | `[downstream system / vendor]` | `[NAME]` |
| `APPROVAL_DENIED` | `[N]` | `[themes]` | `[NAME]` |

Each row should link to a ticket or incident write-up.

## 6. Roadmap to formal attestation

The sequence is **self-attestation (this document) → Type 1 → Type 2**.
The full path lives in [soc2-readiness.md](soc2-readiness.md); the
abridged version:

| Phase | Window | What ships |
|---|---|---|
| Self-attestation (this document) | Quarter-by-quarter, ongoing | Signed by CISO + CFO; filed with audit-committee minutes. |
| Type 1 readiness | Months 1–3 | Identity provisioning, secrets manager, policy-committee meetings; close the **Partial** and **Gap** rows above. |
| Type 1 attestation | Month 4–6 | Point-in-time CPA opinion; ~6 weeks of fieldwork; ~$15–30k. |
| Type 2 observation | Months 4–9 | The "operate as documented" window; daily eval, weekly review, monthly attestation refresh. |
| Type 2 attestation | Months 10–12 | CPA samples your `audit_events`, eval reports, escalation logs. ~$30–60k for a small company. |

When you cross into Type 2 observation, swap this template for the
auditor-facing [Type 2 evidence package](../for-auditors/type-2-evidence-package.md).

## 7. Sign-off

By signing below, the named officers attest that to the best of their
knowledge:

- The status markers in section 4 reflect the actual operating state
  of the deployment for the period above.
- Each **Partial** or **Gap** row has a named owner and a target
  remediation date in the internal control-improvement plan.
- The exception log in section 5 is complete for the period.

| Role | Name | Signature | Date |
|---|---|---|---|
| Chief Information Security Officer | `[NAME]` | ______________________________ | `[YYYY-MM-DD]` |
| Chief Financial Officer | `[NAME]` | ______________________________ | `[YYYY-MM-DD]` |
| (Optional) Audit Committee Chair acknowledgement | `[NAME]` | ______________________________ | `[YYYY-MM-DD]` |

Archive the signed copy with the quarter's audit-committee minutes.
The next refresh is due by `[NEXT QUARTER ENDING + 30 DAYS]`.
