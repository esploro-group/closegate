# SOC 2 operating procedures

This runbook is the document an auditor expects to see when they ask
"who is notified on which alert, how do you escalate, what is the
retention?" It complements the static [`COMPLIANCE.md`](../COMPLIANCE.md)
mapping (which describes the controls) by describing **how the controls
operate** in steady state.

Pair this with the [Type 2 evidence package](../documentation/for-auditors/type-2-evidence-package.md)
guide and the [self-attestation template](../documentation/about/soc2-self-attestation.md).

---

## Alerting

### What is monitored

| Signal | Source | Cadence | Status threshold |
|---|---|---|---|
| Matching accuracy (macro-F1) | `make eval` → `evals/results/latest/summary.json` | Nightly UTC | macro-F1 ≥ 0.85 |
| Override-policy enforcement | Same | Nightly UTC | pass-rate = 1.0 |
| Latency p95 (recon pass) | Same | Nightly UTC | within target band |
| Outbox dead-letter count | `audit_events` (event_type=`OUTBOX_DEAD_LETTER`) | Continuous | any > 0 |
| Recovery sweeper run | `audit_events` (event_type=`SWEEPER_RUN_COMPLETED`) | Daily | non-zero invocations |
| Aged-exception sweeper escalations | `audit_events` (event_type=`AGED_EXCEPTION_ESCALATED`) | Daily | bounded growth |

### Who is notified

The default workflow ships:

1. **Slack webhook** — `closegate-engine soc2-monitor` posts on regression
   when `CLOSEGATE_SLACK_HOOK` is set. Adopters add the webhook secret
   to GitHub Actions (or their cron host).
2. **GitHub Actions failure email** — the nightly job
   (`.github/workflows/soc2-monitor-nightly.yml`) exits non-zero on
   regression; GitHub emails the repo's notification recipient list.

Adopters should map these to a real on-call rotation:

- **L1 (informational)** — Slack post visible to the controls channel.
  No paging. Read by the controller next business day.
- **L2 (regression)** — Slack post + PagerDuty / Opsgenie. Page the
  on-call engineer. Triage within 4 hours during business hours, 24
  hours otherwise.
- **L3 (control failure with material impact)** — Above + email to the
  audit committee chair. Required when a control breach affected a
  reportable financial period.

The escalation thresholds are deliberately not encoded in the OSS
codebase — they belong in the adopter's audit-committee charter, not
the source code.

### Escalation tree

```
Slack post on `#closegate-controls`
    │
    ├─ deterministic eval dimension FAIL
    │   └─ controller acks within 4 hrs → ticket → fix or document override
    │
    ├─ outbox DEAD_LETTER row appears
    │   └─ engineering pages → root-cause → backfill if customer-facing event
    │
    └─ audit_events triggers refusing UPDATE/DELETE (tamper attempt)
        └─ SOC 2 CC7.3 incident → audit committee notified + GRC ticket
```

---

## Retention

| Artifact | Minimum retention | Storage | Rationale |
|---|---|---|---|
| `audit_events` rows | 7 years | SQLite + Object Lock backup | SOX retention guidance + AICPA TSC CC4.1 |
| `data/recon.db` daily backup | 7 years | S3 Object Lock | Same |
| `evals/results/<run_id>/` | 1 year | Object storage | CC4.1: monitoring evidence |
| `soc2-monitor.json` (GH artifact) | 1 year | GitHub Actions artifact | Required by CC4.2 |
| `evidence.zip` (PBC bundles) | 7 years | Object storage | Auditor PBC list |

The audit-log trigger configuration in `schema.sql:79-85` enforces
append-only at the database level. Even an operator with full DB
credentials cannot edit historical rows. This is the core CC7.3 control.

---

## Day-in-the-life

### Daily (automated)

1. 06:00 UTC — GH Actions runs `make eval` + `soc2-monitor`. Artifact
   uploaded to GitHub.
2. 06:15 UTC — Slack post on `#closegate-controls` with the row summary.
3. Recovery sweeper invocation by `deploy/entrypoint.sh` on container
   restart — logs an `audit_events` row with `event_type =
   SWEEPER_RUN_COMPLETED`.
4. Aged-exception sweeper (separate, via cron) — escalates anything
   that has been open beyond the policy.yaml threshold.

### Weekly (controller)

- Review the rolling `soc2-monitor.json` history (last 7 days).
- Verify the audit-log row count is monotonic (no gaps; gaps mean
  tampering attempts).
- Skim the `audit_events` rows with `event_type` containing `REFUSED`
  or `SOD_VIOLATION` — these are the controls working in real time.

### Monthly (controls owner)

- Run `closegate-engine audit-evidence-export --since <last-close>
  --until <this-close>` and archive the zip to the controls drive.
- Re-confirm actor-to-employee mapping is still accurate (no
  ex-employee actor IDs still in use).
- Review the `policy.yaml` diff in git for the period; sign off if any
  changes are unattested.

### Quarterly (audit committee)

- Sample 25 audit rows from the past quarter. Verify each has a
  defensible rationale + a known actor.
- Review the `soc2-monitor.json` trend. Any regressions → root-cause
  documented + remediation tracked.
- Refresh the self-attestation template
  ([`documentation/about/soc2-self-attestation.md`](../documentation/about/soc2-self-attestation.md))
  with the latest period's evidence.

### Annually (CFO + GRC)

- Engage CPA for SOC 2 Type 1 (if first year) or Type 2 (if past first
  year). The full Type 2 evidence package is auto-bundled by
  `audit-evidence-export`.
- Refresh the [risk register entry](../documentation/for-cfos/risk-register-impact.md)
  for AI in financial systems.
- Walk through the [auditor one-pager](../documentation/for-auditors/one-pager.md)
  with the audit team during planning.

---

## Incident playbook

If a control fires:

1. **Document** — the `audit_events` row is already authoritative; copy
   the row + the surrounding context (preceding 10 rows, following 10
   rows) into the incident ticket.
2. **Notify** — Slack `#closegate-controls`. Page if material.
3. **Root-cause** — use the [audit-trail viewer](../documentation/for-engineers/where-things-live.md)
   in the workspace to walk the chain. The `rationale` field on every
   row usually points at the cause.
4. **Remediate** — if a policy bug: fix `policy.yaml`, raise a PR,
   require audit-committee sign-off before merging. If an actor abused
   their role: revoke + rotate per the
   [SECURITY.md procedure](../SECURITY.md#user-management).
5. **Test** — write a new test that would have caught the bug, link in
   the PR.

---

## Out-of-scope (deliberately)

- closegate does **not** ship a SIEM or an alerting service. Adopters
  bring their own (Datadog, Sumo Logic, Splunk). The artifacts above
  are designed to be ingested by any of them.
- closegate does **not** make the escalation decisions. The runbook
  above describes the framework; the adopter's controls owner decides
  who is on call.
