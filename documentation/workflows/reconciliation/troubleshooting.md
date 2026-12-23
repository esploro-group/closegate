---
title: Reconciliation troubleshooting guide
description: closegate reconciliation troubleshooting — symptom-cause-fix-confirm playbooks for zero matches, missing entries, policy-gate denials, and audit-verify failures.
---

# Reconciliation — troubleshooting

<div class="answer-box" markdown>
**When the closegate numbers don't add up, work through this troubleshooting guide.** Each section follows the same shape — **symptom → likely cause → fix → how to confirm** — covering zero-match recon passes, account-code and currency mismatches, period-filter misses, policy-gate denials, and audit-verify failures. Most issues collapse to mismatched account codes, trimmed currency strings, or a `--period` filter that excluded one side entirely.
</div>

When the numbers don't add up. Each section: **symptom → likely cause →
fix → how to confirm**.

## Recon pass produces zero matches

**Symptom.** `closegate-engine recon` prints `proposed: 0, auto-
confirmed: 0`. The state shows entries on both sides but nothing
paired.

**Likely causes** (in order of frequency):

1. **Account codes mismatch.** GL uses `1110`, SL uses `1110-OP`. The
   matcher does exact account-code equality, not prefix.
2. **Currency mismatch.** GL is `USD`, SL is `US$` or `USD ` (trailing
   space). The matcher does exact currency-code equality, uppercase.
3. **Timestamp out of period.** Your `--period` filter excluded one
   side's entries entirely.

**Fix.**

```sh
# Confirm what's actually in the DB:
closegate-engine state
sqlite3 data/recon.db "SELECT side, account_code, currency, COUNT(*) FROM entries GROUP BY side, account_code, currency;"
```

If the codes / currencies don't line up across sides, fix the column
mapping in your [ingestion adapter](../../integrations/overview.md) and
re-seed. Don't try to fix it in the matcher — the matcher should
remain strict; the adapter normalises.

## Same match keeps surfacing after I reject it

**Symptom.** You reject match `01HX...XYZ`; the next recon pass
proposes the same GL ↔ SL pair again with a new match id.

**Why.** Rejections free both sides back to `UNMATCHED`. The matcher
re-evaluates from scratch each pass — if the entries still look like a
match by the strategy rules, they get re-proposed.

**Fix.** If the pair is truly wrong, flag the GL side as `EXCEPTION`
with a rationale ("not the right counterparty; vendor renamed at
source"). EXCEPTION-state entries are not eligible for matching, so
they won't surface again until you investigate the underlying
mismatch.

## "Above materiality" filter is empty but I see big amounts

**Symptom.** The header shows `87 awaiting · 12 above materiality`, but
the *Above materiality* filter list is empty.

**Why.** The filter pulls `materiality_threshold_usd` from
`recon://policy`. If your policy reload failed or the spec was
mutated after the workspace mounted, the threshold in memory may be
stale.

**Fix.** Refresh the workspace (the policy resource is fetched on
mount). If the issue persists, reload the spec on the engine:

```sh
closegate-engine policy   # prints the live parsed spec
```

If the printed `materiality_threshold_usd` doesn't match `policy.yaml`,
restart the engine MCP server — `MatchingSpec` is loaded at startup.

## Approval modal returns "policy_violation" with no rule_text

**Symptom.** Clicking *Approve* surfaces an envelope card with a
reason but blank `rule_text`.

**Why.** The clause source file referenced by `rule_source` is missing
or has changed shape. The gate refuses to fabricate text; if the
clause file can't be read it returns the reason without a quote.

**Fix.** Confirm `policy.yaml` is present at
`$CLOSEGATE_POLICY_PATH` (default `./policy/policy.yaml`) and parses
clean:

```sh
closegate-engine validate
```

If validate fails, restore the last known-good policy from your
version-control history and re-run `closegate-engine policy-migrate`
if the schema bumped.

## Audit verify fails

**Symptom.** `closegate-engine audit verify` exits non-zero with
`audit_no_update trigger missing: UPDATE on audit_events is not blocked`
or a corresponding `audit_no_delete` error.

**Why.** Someone removed or modified the SQLite trigger that enforces
append-only on `audit_events`. This is a **stop-the-line** failure —
do not run another close until investigated.

**Fix.**

1. Take a forensic backup of `data/recon.db` (timestamped, read-only).
2. Inspect the schema: `sqlite3 data/recon.db ".schema audit_events"`.
3. The triggers `audit_no_update` and `audit_no_delete` should match
   the definitions in `packages/closegate_engine/src/closegate_engine/store/schema.sql`
   for your installed release. Restore them through your reviewed database
   change process. There is no `audit repair-triggers` CLI command.
4. Run `closegate-engine audit verify` again. Must exit 0.
5. **Notify your audit team.** The fact of the trigger being missing
   is itself reportable, even if no audit row was actually mutated.

## Outbox not draining (Slack / Teams cards never arrive)

**Symptom.** Approvals + escalations happen but no notifier card
appears in chat. The audit log shows the gate decision; the outbox
table has rows in `PENDING`.

**Why.** The outbox drain worker isn't running, or it crashed.

**Fix.**

```sh
# Check pending count
sqlite3 data/recon.db "SELECT status, COUNT(*) FROM outbox GROUP BY status;"

# Start (or restart) the worker
closegate-engine sweeper outbox
# Should print "drained N events" repeatedly
```

If rows are stuck in `DEAD_LETTER`, the per-row `last_error` column
explains why. Common: `SLACK_BOT_TOKEN` not set, or the configured
Slack channel was archived.

## Matcher is slow (>1s for a recon pass)

**Symptom.** `closegate-engine recon` takes seconds to complete on a
seed-sized dataset (~150 entries).

**Why.** Either SQLite write-ahead log (WAL) is disabled, or you're
running on a non-SSD volume, or the recon pass is competing with
another writer.

**Fix.**

```sh
sqlite3 data/recon.db "PRAGMA journal_mode;"
# should print: wal
```

If not wal, set it:

```sh
sqlite3 data/recon.db "PRAGMA journal_mode=wal;"
```

closegate sets WAL by default on connection init; if your DB shows
`delete` or `truncate`, someone forced rollback mode at the SQLite
CLI. Re-set + retest.

The eval headline number is **p95 engine latency 13.7 ms · ~5,135
matches/sec** on a 2024-vintage M-series Mac. Anything more than 100x
slower than that is configuration, not capability.

## I see entries with `state = PROPOSED_MATCH` but no matches reference them

**Symptom.** A GL or SL entry sits in `PROPOSED_MATCH` state but
`SELECT * FROM matches WHERE gl_entry_id = ? OR sl_entry_ids LIKE
'%?%'` returns empty.

**Why.** A rejected match transitioned the entry back to `UNMATCHED`
but a stale row stayed at `PROPOSED_MATCH`. This is rare and indicates
a crash mid-transaction.

**Fix.** Run the recovery sweeper:

```sh
closegate-engine sweeper recovery
```

It scans for orphaned `PROPOSED_MATCH` entries (no live match
referencing them) and transitions them back to `UNMATCHED` with an
audit row noting the recovery action.

## Anything else

Open a GitHub Discussion: <https://github.com/esploro-group/closegate/discussions>.
Include:

- The exact CLI command + output (with `--verbose` if available)
- The relevant `policy.yaml` excerpt
- The schema fingerprint of any ingestion adapter involved
- The output of `closegate-engine validate`

For confirmed security issues see
[`SECURITY.md`](https://github.com/esploro-group/closegate/blob/main/SECURITY.md)
— do not post these to GitHub Issues.
