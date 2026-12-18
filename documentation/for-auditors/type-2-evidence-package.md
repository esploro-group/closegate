---
title: closegate Type 2 evidence package — continuous monitoring narrative
description: Continuous-monitoring evidence streams for a SOC 2 Type 2 observation period on closegate — eval, audit log, sweeper, and dead-letter outputs mapped to TSC.
---

# Type 2 evidence package

<div class="answer-box" markdown>
**The auditor-facing narrative for a SOC 2 Type 2 observation period
running on closegate.** Four automated streams — eval results, audit
log, sweeper logs, outbox dead-letter audits — together demonstrate
that the controls operated continuously through the period. This page
maps each stream to the TSC monitoring criteria (CC4.1, CC4.2, CC7.2,
CC7.3) and describes the two evidence-export commands that produce
auditor-ready bundles.
</div>

## 1. Audience

This document is written for the **Type 2 auditor at month 6+ of the
observation period**, sampling the population to test that controls
operated continuously (not just at a point in time).

If you are at month 0–3 — designing controls, not yet operating them —
read [audit-evidence-package.md](audit-evidence-package.md) first.
That document is the Type 1 starter (controls *design*); this one is
the Type 2 narrative (controls *operating effectiveness*).

For the adopter-side board attestation that precedes formal Type 1,
see [soc2-self-attestation.md](../about/soc2-self-attestation.md).

## 2. The four monitoring streams

Type 2 attestation hinges on continuous evidence — the auditor needs
to verify that the controls ran on the documented cadence throughout
the period, not just on the day fieldwork started. closegate emits
four streams that together discharge CC4 (Monitoring), CC7.2
(Detection), and CC7.3 (Response):

| Stream | Source | Default cadence | TSC it serves |
|---|---|---|---|
| **Eval results** | `eval/runner.py` + `eval/dimensions/*.py` writing to `evals/results/<timestamp>/` | Nightly | CC4.1 (control monitoring) |
| **Audit log** | `audit_events` table in `recon.db`, populated by every gate decision | Per-event (real-time) | CC7.2 (detection), CC7.3 (response) |
| **Sweeper logs** | `packages/closegate_engine/src/closegate_engine/workers/recovery_sweeper.py` | Continuous (default: every 60 s) | A1.1 (availability), CC7.3 |
| **Outbox dead-letter audits** | `packages/closegate_engine/src/closegate_engine/workers/outbox.py:51` — writes a permanent `OUTBOX_DEAD_LETTER` audit row | Per-failure | CC4.2 (deficiency follow-up), CC7.3 |

Each stream operates **independently and continuously**. None requires
human action to produce evidence. That property — automatic
emission — is what makes the Type 2 cost-of-evidence manageable.

## 3. The `closegate-engine audit-evidence-export` bundle

The `audit-evidence-export` command (to be implemented next milestone)
produces a single zipped bundle for an auditor's sampling window.

The bundle is a directory of seven files; the file-to-criterion
mapping is:

| File | Content | Primary TSC mapping |
|---|---|---|
| `01_audit_events.csv` | Full `audit_events` rows for the requested window | CC7.2, CC7.3 (detection + response narrative) |
| `02_policy_violations.csv` | Filtered view: `event_type = 'POLICY_VIOLATION'` with rule text + actor | CC7.2 (every block is captured) |
| `03_above_materiality_confirms.csv` | Filtered view: confirms over the materiality threshold, with proposer / confirmer / rationale | CC5.1 (control activities), CC6.1 (privileged actions are attributable) |
| `04_dead_letter_audits.csv` | `event_type = 'OUTBOX_DEAD_LETTER'` rows with last_error context | CC4.2 (deficiency identification) |
| `05_escalations.csv` | `escalations` table joined to resolution audit rows | CC7.3 (response lifecycle) |
| `06_policy_diff.txt` | `git log -p policy.yaml` over the window | CC8.1 (change management) |
| `07_actor_inventory.csv` | `actors` table snapshot with kind + display name + first-seen | CC6.1, CC6.2 (identity inventory) |

Files are CSV (one header row per file) plus the `06_policy_diff.txt`
narrative diff. Each row carries an `audit_events.id` (or equivalent
primary key) so a sampling spreadsheet can reference back to the
source row.

The append-only triggers at
`packages/closegate_engine/src/closegate_engine/store/schema.sql:79-85`
guarantee that the rows the export samples cannot have been silently
edited after the fact.

## 4. The `closegate-engine soc2-monitor` nightly artifact

The `soc2-monitor` command (also implementation-pending) is the
**nightly attestation artifact**. One JSON file per night, written to
a configured artifact bucket (S3, GCS, MinIO).

Expected format:

```json
{
  "monitor_date_utc": "YYYY-MM-DD",
  "closegate_version": "<git-sha>",
  "eval": {
    "ran_at_utc": "...",
    "result_path": "evals/results/<timestamp>/",
    "dimensions": {
      "matching_accuracy": "PASS",
      "policy_enforcement": "PASS",
      "adversarial_robustness": "PASS",
      "latency": "PASS"
    }
  },
  "audit_log": {
    "rows_appended_last_24h": 1234,
    "policy_violations_last_24h": 3,
    "dead_letters_last_24h": 0
  },
  "sweeper": {
    "last_run_utc": "...",
    "stalled_runs_resumed_last_24h": 0
  },
  "alerts_dispatched": []
}
```

Format expectations the auditor will check:

- One file per UTC day, named `soc2-monitor-YYYY-MM-DD.json`.
- Missing files for any UTC day in the window indicate a monitoring
  gap (a CC4.1 finding).
- Non-zero `dead_letters_last_24h` without a corresponding entry in
  the alert-escalation log (section 6) is a CC4.2 finding.

The auditor samples ~12 nights across the 6-month observation period
and checks each one. The `eval.dimensions` block is the most direct
evidence of CC4.1 operating effectiveness.

## 5. Eval regression timeline

To demonstrate CC4.1 over the period, an auditor will ask: *"Show me
that the four-dimensional eval ran on a known cadence throughout the
six months — not just the week before fieldwork."*

The narrative the adopter walks the auditor through:

1. **Cadence proof.** `evals/results/` contains one timestamped
   subdirectory per nightly run. Counting subdirectories ≈ counting
   nights covered. A complete 6-month period is ~180 directories.
2. **Schedule proof.** The CI / cron config that runs `make eval` is
   git-tracked. `git log` on that file shows the cadence was
   established before the observation period began.
3. **Quality proof.** Each `evals/results/<timestamp>/report.md`
   carries the 4 dimensions plus pass/fail. The auditor samples
   ~26 reports (one per week) and verifies dimensions show `PASS` or
   that a `FAIL` mapped to a documented remediation ticket.
4. **Drift-detection proof.** `eval/regenerate.py` recomputes fixtures
   against the baseline manifest and reports drift. CC4.2 is
   satisfied when drift is visible and triaged, not when it never
   appears.

The auditor's working paper will record the per-week sample IDs and
the linked review. Save the auditor's selection list — Type 2 +1 next
year will sample again from the same population.

## 6. Alert escalation logs

When `soc2-monitor` raises an alert (e.g. a regressing eval
dimension, or a non-zero `dead_letters_last_24h`), the configured
Slack webhook fires.

The auditor will ask to see the retained record of those alerts,
because an alert that fires but goes unread is not detection — it is
*missed* detection.

Retention pattern:

- Slack message in the `#closegate-soc2-monitor` channel (or
  equivalent) — Slack's own retention covers this, but adopters
  should mirror to a long-term store.
- A corresponding incident or ticket in the adopter's tracker (Jira,
  Linear, GitHub Issues) — this is the evidence of *response*
  (CC7.3), not just detection.
- For dead-letter alerts specifically, the underlying
  `OUTBOX_DEAD_LETTER` audit row is the durable record at
  `packages/closegate_engine/src/closegate_engine/workers/outbox.py:277`
  (`_write_dead_letter_audit`). It cannot be deleted (audit-log
  triggers) so it survives even if the Slack history rotates.

For each alert sampled, the auditor traces: Slack message → ticket →
audit row → resolution. A break in this chain is a CC7.3 finding.

## 7. Cross-reference to Type 1

This Type 2 narrative pairs with
[audit-evidence-package.md](audit-evidence-package.md), which covers
**controls design** — the queries, sampling pattern, and PBC
checklist for a Type 1 point-in-time engagement.

Use them in sequence:

- **Type 1 fieldwork (month 4–6):** `audit-evidence-package.md`
  drives walkthroughs and design tests.
- **Type 2 observation (month 4–9):** the four streams in this
  document accumulate continuously.
- **Type 2 fieldwork (month 10–12):** auditor samples from the
  `audit-evidence-export` bundle and the `soc2-monitor` nightly
  artifacts described above.

For the underlying control mapping (TSC → code path), the canonical
reference is [COMPLIANCE.md](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md);
every claim there is cited to a `file:line` an auditor can grep.
