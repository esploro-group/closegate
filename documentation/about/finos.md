---
title: closegate and FINOS — positioning, alignment, and Project Hub listing
description: How closegate relates to FINOS (Fintech Open Source Foundation) projects — CDM, Legend, FDC3, Common Cloud Controls — and the Project Hub listing path.
---

# closegate and FINOS

<div class="answer-box" markdown>
**closegate is listed in the FINOS Project Hub as a community project.**
We are not (yet) a FINOS hosted project — that's a future milestone gated
on a tier-1 design partner. The two relationships have very different
governance, IP, and contributor implications; this page documents the
distinction and the alignment story.
</div>

## What is FINOS

[FINOS](https://www.finos.org) — the Fintech Open Source Foundation — is the
Linux Foundation member organization for open-source software in financial
services. It hosts curated, vendor-neutral projects with formal governance
(charters, technical steering committees, contributor licence agreements,
IP review) and runs the regulated-finance OSS audience: banks, asset
managers, exchanges, regulators, and the vendors that sell into them.

## How closegate is positioned today

closegate is in the [**FINOS Project Hub**](https://www.finos.org/hosted-projects)
as a community-listed project (directory-only). This is the lightest-weight
form of FINOS engagement:

- **Discovery surface** — closegate is findable inside FINOS's audience
- **No governance change** — closegate stays under Apache-2.0 with the
  current maintainership model
- **No CCLA** — contributors continue to sign the closegate-side
  contribution terms in [`CONTRIBUTING.md`](https://github.com/esploro-group/closegate/blob/main/CONTRIBUTING.md), not a FINOS-side CCLA
- **No IP review** — the maintainer attests on a self-certification form

It is the same listing tier as projects like Waltz and Datahub when they
joined FINOS as community projects before later progressing to hosted
status.

## Why FINOS hosted-project incubation is deferred

The next tier — applying for **FINOS Sandbox → Incubating → Active**
status — requires significant governance overhead:

- Project charter + technical steering committee
- Contributor licence agreement (CCLA) on the FINOS template
- IP review of every accepted contribution
- A vendor-neutrality demonstration (no single-vendor control)
- Quarterly project health reporting to the FINOS staff

This is the right cost to absorb **after** a tier-1 bank or asset manager
signs as a design partner — the governance overhead is justified by the
procurement / audit credibility FINOS hosting confers in that audience.
Pre-traction, it would consume maintainer cycles without proportional
adoption return. Show HN first; FINOS incubation later.

## Adjacent FINOS projects — alignment without dependency

closegate does not depend on any FINOS project at runtime, but several
share a philosophy or solve adjacent problems. The brief map:

| FINOS project | Closegate relationship | Notes |
|---|---|---|
| [Common Domain Model (CDM)](https://www.finos.org/common-domain-model) | Tangential | CDM models derivatives trade lifecycle. Closegate works at the GL/SL/recon layer — different surface. We share the philosophy that "the data model is the contract." |
| [Legend](https://github.com/finos/legend) (Goldman) | Inspirational | Legend's data-governance-as-code approach parallels closegate's `policy.yaml`. We cite Legend in the [policy.yaml RFC](https://github.com/esploro-group/closegate/blob/main/docs/rfcs/0001-policy-yaml-schema.md) as a precedent. |
| [Common Cloud Controls (CCC)](https://www.finos.org/common-cloud-controls) | Closest fit | CCC formalises cloud security control mappings. Closegate's `COMPLIANCE.md` cross-references CCC where they overlap (SOC 2 CC6.x, ISO 27001 A.14.x). Plan to deepen this mapping at v1.x. |
| [FDC3](https://fdc3.finos.org) (desktop interop) | Irrelevant | FDC3 is for trader-desktop component messaging. Closegate runs in the backend close-cycle context. |
| [Regulation Innovation Lab](https://www.finos.org/regulation-innovation) | Aligned | The "AI agents in regulated workflows" framing is the same problem closegate is solving for finance close. Watch for cross-pollination here over the next year. |

## FINOS AI Governance Framework (MI-24) mapping

Payment-run approvals align with [FINOS AI Governance Framework](https://github.com/finos/ai-governance-framework)
mitigation **MI-24** (*Human-in-the-Loop Action Approval Gate*):

- **§4 (non-transferable approvals):** `ap_approve_payment_run` binds the approval to
  `payment_run_digest(run, invoices)` (`digest_form: "closegate-payment-run/1"`),
  covering `payment_run_id`, `currency`, `total_amount`, and the ordered invoice list
  (`invoice_id`, `amount`, `currency`, `vendor_id`) with string amounts. When
  `ap_submit_payment_run` detects a mismatch — or finds a legacy run with no
  `approved_digest` — it refuses with `reason="approval_does_not_match_run"`, voids
  the approval back to `DRAFT`, and requires fresh approval.
- **§6 (verifiable decision records):** `PAYMENT_RUN_APPROVED`,
  `PAYMENT_RUN_SUBMIT_REFUSED`, and `PAYMENT_RUN_SUBMITTED` rows in `audit_events`
  record the approved digest, current digest (on submit), and `resolved_action`
  payload so a verifier can recompute the SHA-256 digest from the audit record alone
  using canonical JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=False`,
  matching RFC 8785 for this restricted string-only shape).

**Not covered yet:** per-item release lifecycle tracking from
[finos/ai-governance-framework#481](https://github.com/finos/ai-governance-framework/issues/481)
and post-submit reconciliation against the external banking system of record.

## How this changes your relationship with closegate

- **As a contributor**: nothing. Continue to use the closegate Issue /
  Discussion / RFC channels described in [`community.md`](community.md).
- **As a procurement / vendor-risk owner**: the FINOS listing is a
  third-party signal of seriousness, not a certification. Read
  [`SECURITY.md`](https://github.com/esploro-group/closegate/blob/main/SECURITY.md)
  and [`COMPLIANCE.md`](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md)
  for the substantive technical / audit posture.
- **As a regulated-finance design partner thinking about adoption**:
  the FINOS Project Hub listing is your discovery path. The hosted-
  project upgrade follows your signed pilot, not the other way around.
  See the [30/60/90 pilot plan](../adoption/30-60-90-pilot-plan.md).

## References

- [FINOS Project Hub](https://www.finos.org/hosted-projects)
- [FINOS hosted-project lifecycle](https://community.finos.org/docs/governance/Software-Projects/stages)
- [`COMPLIANCE.md`](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md) — the closegate control mapping
- [`docs/rfcs/0001-policy-yaml-schema.md`](https://github.com/esploro-group/closegate/blob/main/docs/rfcs/0001-policy-yaml-schema.md) — the policy.yaml RFC (Legend / CDM comparisons in the prior art section)
