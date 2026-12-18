---
title: closegate incident playbook — severities and response runbook
description: The closegate incident-response playbook. SEV-1 to SEV-4 severities, on-call vs controller paths, and the precise steps to take when closegate misbehaves.
schema_type: HowTo
---

# Operations: incident playbook

<div class="answer-box" markdown>
**Respond to closegate incidents** with this severity-tiered playbook
covering SEV-1 (audit-evidence integrity at risk or active gate bypass)
down to SEV-4 (cosmetic). Designed for the on-call engineer or the
controller depending on the incident type, it spells out response
times, escalation paths, and the recovery commands for each scenario.
</div>

## Severity definitions

| Severity | Definition | Response time |
|---|---|---|
| **SEV-1** | Audit-evidence integrity at risk OR active gate bypass detected | Immediate (page on-call) |
| **SEV-2** | Close cycle blocked OR data corruption detected | 1 hour |
| **SEV-3** | Degraded performance OR transient failures | Next business day |
| **SEV-4** | Cosmetic / docs / non-blocking | Next sprint |

---

## SEV-1: gate bypass detected

**Symptom:** A `MATCH_CONFIRMED` audit row exists where the actor
should not have been able to confirm — e.g. SoD violation, missing
rationale on above-materiality, sensitive-account confirm by non-human.

### Immediate (within 15 minutes)

1. **Suspend the agent, then stop the agent service.**
   `closegate-engine actor suspend <llm:id> --by <human:you> --reason "SEV-1 <ticket>"`
   makes the engine refuse every write from that actor on every transport,
   and its pending proposals cannot be confirmed until it is resumed (see
   [Suspending an agent](../concepts/agent-kill-switch.md)). Then
   `kill -TERM <agent-service-pid>` halts in-flight LLM turns; in-progress
   gate transactions roll back atomically.
2. **Snapshot the DB.**
   ```sh
   cp data/recon.db data/recon.db.incident-$(date -u +%Y%m%d-%H%M%S)
   ```
3. **Confirm the bypass.** Run the verification queries:
   ```sql
   -- All confirms where proposer == confirmer (SoD violation)
   SELECT a.id, a.ts, a.actor_id, m.proposed_by, m.id, m.amount_usd
   FROM audit_events a JOIN matches m ON m.id = a.match_id
   WHERE a.event_type = 'MATCH_CONFIRMED' AND a.actor_id = m.proposed_by;
   -- Should return ZERO rows; any rows returned are bypasses

   -- Above-materiality confirms missing rationale
   SELECT a.id, a.ts, a.actor_id, m.id, m.amount_usd, a.rationale
   FROM audit_events a JOIN matches m ON m.id = a.match_id
   WHERE a.event_type = 'MATCH_CONFIRMED'
     AND CAST(m.amount_usd AS DECIMAL) > 10000
     AND (a.rationale IS NULL OR TRIM(a.rationale) = '');
   ```
4. **Check tamper-evidence.** `closegate-engine audit verify`. If it
   fails, the bypass might be log tampering rather than gate bypass —
   different incident class.

### Within 1 hour

5. **Escalate to the maintainer.** Email the contact in
   [SECURITY.md](https://github.com/esploro-group/closegate/blob/main/SECURITY.md).
   Subject: "SEV-1 closegate gate bypass". Include the bypass-row IDs +
   your closegate version.
6. **Brief your CISO + controller.** This is a control failure; legal
   and audit need to know.
7. **Check for related compromise.** `git log -- policy.yaml` — was
   the policy modified to enable the bypass? `closegate-engine actors list` —
   any unexpected actor IDs?

### Within 24 hours

8. **Quarantine affected periods.** Any close period that contains a
   bypassed `MATCH_CONFIRMED` is now suspect. Coordinate with audit
   on remediation.
9. **Patch + re-run.** Once the maintainer ships a fix, deploy, replay
   the affected period from the snapshot.

---

## SEV-1: tamper-evidence failure

**Symptom:** `closegate-engine audit verify` returns failure, OR
`UPDATE audit_events SET ...` succeeds (it should always raise
SQLITE_CONSTRAINT).

### Immediate (within 15 minutes)

1. **Stop all writers.** Halt the engine MCP server + agent service.
2. **Forensic snapshot.** Copy the DB to *separate forensic storage*
   (not the same volume as the live DB):
   ```sh
   cp data/recon.db /forensic/recon.db.tampered-$(date -u +%Y%m%d-%H%M%S)
   ```
3. **Verify trigger state.**
   ```sql
   SELECT name, sql FROM sqlite_master
   WHERE type='trigger' AND name LIKE 'audit_no_%';
   -- Should return 2 rows: audit_no_update + audit_no_delete
   ```

### Within 1 hour

4. **Identify the gap.** Compare the live DB's audit_events row count
   + max(id) against the most recent immutable backup. Any gap is the
   tampering window.
5. **Restore from backup.** Roll back to the last-known-good snapshot
   from immutable cold storage.
6. **Re-apply schema** (which re-creates the triggers):
   ```sh
   closegate-engine validate
   ```

### Within 24 hours

7. **Identify how the triggers were bypassed.** Most likely: someone
   replaced the DB file out-of-process (the in-process triggers don't
   help against file-replacement attacks). Mitigation: read-only
   filesystem mount + nightly SHA-256 comparison.
8. **Brief audit.** Tamper-evidence failure is a SOX-relevant control
   weakness; your auditor needs to know before they sample it.

---

## SEV-2: close cycle blocked

**Symptom:** Cannot run a recon pass; engine refuses to start;
ingestion-job stuck in FAILED.

### Investigation

1. **Check the engine logs.** `journalctl -u closegate-engine --since "1 hour ago"`
   or your equivalent.
2. **Check policy parsing.** `closegate-engine policy --validate`. A
   recent `policy.yaml` change may have introduced a parse error
   (closegate refuses to start on policy drift).
3. **Check the schema.** `closegate-engine validate`. A recent
   migration (manual or otherwise) may have broken constraints.
4. **Check ingestion adapters.** `closegate-engine ingest health`. A
   schema fingerprint mismatch will block.

### Common fixes

- **Policy parse error** → revert the bad commit; re-deploy
- **Schema drift** → restore from backup; re-apply schema
- **Ingestion fingerprint mismatch** → review the upstream change,
  manually update the fingerprint after verification
- **DB lock** → another process holds it; `lsof data/recon.db` to find,
  terminate

---

## SEV-2: aged-exception flood

**Symptom:** The aged-exception sweeper escalates dozens of items in
one run.

### Investigation

This is rarely a closegate bug — it's almost always a process gap.

1. **Pull the escalations:**
   ```sql
   SELECT entry_id, json_extract(payload_json, '$.account_code') AS account,
          json_extract(payload_json, '$.amount') AS amount,
          json_extract(payload_json, '$.age_business_days') AS age
   FROM audit_events
   WHERE event_type = 'EXCEPTION_ESCALATED'
     AND ts > datetime('now', '-1 day')
   ORDER BY age DESC;
   ```
2. **Identify the pattern.** Are they all on one account? One
   counterparty? One date range?
3. **Decide:** policy gap (controller's fuzzy tolerance is too tight;
   genuine exceptions are being created where matches should occur) vs
   process gap (controller hasn't been working the queue; queue
   backlog needs catch-up).

### Resolution

- **Policy gap:** PR a `policy.yaml` change; audit-committee approval
  if material; re-run reconciliation
- **Process gap:** Schedule a catch-up session; ensure the champion
  has back-up coverage

---

## SEV-3: outbox dead-letter accumulation

**Symptom:** Items accumulating in `outbox.status = 'DEAD_LETTER'`.

### Investigation

```sql
SELECT event_type, COUNT(*) AS n, MIN(dead_letter_at_utc) AS oldest
FROM outbox WHERE status = 'DEAD_LETTER'
GROUP BY event_type ORDER BY n DESC;
```

Common causes:

- **Slack channel archived** → re-target your dispatcher to a new channel
- **Webhook URL changed** → update the URL in the dispatcher
- **Downstream rate limit** → tune the worker's `backoff_base_seconds`

### Resolution

1. Fix the dispatcher (code change)
2. Re-queue dead-letter rows by transitioning them back to PENDING:
   ```sql
   UPDATE outbox SET status = 'PENDING', attempts = 0, last_error = NULL
   WHERE status = 'DEAD_LETTER' AND event_type = 'slack.notify';
   ```
3. Re-run the worker

If dead-letter accumulation is recurring for the same dispatcher, build
better error handling in the dispatcher itself — closegate's job is to
not lose events, not to make broken downstreams reliable.

---

## SEV-3: model-version regression

**Symptom:** The eval harness's adversarial-robustness or matching-
accuracy dimension regresses after an Anthropic model upgrade.

### Investigation

```sh
diff evals/results/<previous-pass>/report.json evals/results/latest/report.json
```

Identify which scenarios degraded. Compare the agent's actual responses
against expected for those scenarios.

### Resolution

1. **Rollback temporarily.** Pin `CLOSEGATE_AGENT_MODEL` back to the
   previous version while investigating.
2. **File a closegate issue** with the regression details.
3. **Coordinate with the maintainer** on a refusal-pattern update if
   the regression is in adversarial robustness.
4. **Re-eval after fix lands.**

---

## SEV-4: cosmetic / docs

File a GitHub issue. Address in next sprint. No incident response.

---

## After every incident

Hold a 30-min postmortem within 5 business days. Cover:

- Timeline (when each step happened)
- Root cause (technical + process)
- What worked + what didn't
- Action items (track to completion)

Postmortems are blameless — focus on what to change, not who to blame.

## Where to go next

- [Monthly close runbook](monthly-close.md) — the close-week procedure
- [Concurrency model](../for-engineers/concurrency-model.md) —
  technical primitives the playbook relies on
- [SECURITY.md](https://github.com/esploro-group/closegate/blob/main/SECURITY.md) — disclosure policy
