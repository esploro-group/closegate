---
title: closegate policy.yaml reference
description: Configure reconciliation materiality, per-entity thresholds and human review for sensitive accounts.
---

# policy.yaml reference

The reconciliation engine reads `policy/policy.yaml` from its working directory
at startup. Set `CLOSEGATE_POLICY_PATH` in the environment or project `.env` to
select a different file. Relative paths use the working directory, even when
`CLOSEGATE_SEED_DIR` points elsewhere or the engine uses its packaged demo seed.

The operator controls `CLOSEGATE_POLICY_PATH` and may use an absolute path.
Anyone who can edit the project `.env` can select the active policy. Protect
that file, the working directory and the selected policy as policy controls.
Files over 1 MiB, YAML aliases and nesting beyond 32 levels stop startup.

**Explicit YAML settings take precedence. Omitted settings retain their
matching spec values.** Sensitive accounts are additive. The matching spec still
supplies matching strategies, tolerances and mandatory account reviews.
Only when the default file is absent and no path is configured does the engine
use the legacy matching spec alone. A missing explicit file or invalid policy
stops startup.

## Full annotated example

```yaml
# policy.yaml — closegate policy contract
version: "1.0"

# Free-text description for reviewers.
description: |
  Northwind Software, Inc. — close-week reconciliation policy.
  Reviewed by Finance + External Audit on 2026-03-15.

# Proposal override text. Keep this in plain English.
override_policy: |
  Any LLM-proposed match requires human confirmation regardless of
  amount. Engine-proposed matches above the materiality threshold
  require human approval. Matches involving forced_human accounts
  always require human review.

# Materiality threshold for auto-confirm. Above this, an engine actor's
# confirm routes to RequireHumanApproval.
materiality_threshold_usd: "10000"

# These flags govern auto-confirm eligibility. Tolerances here are illustrative.
# (See concepts/the-policy-gate.md for the runtime semantics.)
strategies:
  - name: exact_match
    description: |
      Same account_code, same currency, same amount, same reference.
      Tolerance: $0.00.
    auto_confirm: true

  - name: fuzzy_match
    description: |
      Same account_code, same currency, same reference, amount within
      tolerance. Tolerance: $5.00 or 0.1%, whichever is greater.
    auto_confirm: false

  - name: multi_to_one
    description: |
      Multiple SL entries sum to one GL entry (or vice versa) with
      matching account and reference prefix. Tolerance on sum: $1.00.
    auto_confirm: false

# Rule descriptions for reviewers. Structured fields control enforcement.
constraint_hard_rules:
  - "Matches involving the Customer Funds account (1030) always require human review due to regulatory segregation requirements."
  - "All exceptions older than 5 business days must be flagged for escalation to the finance controller."

# Account sensitivity — both of these accounts require human confirmation.
account_sensitivity:
  "1030":
    reason: "Customer funds — regulatory segregation"
    tier_override: T2
  "5030":
    reason: "Contractor fees — 1099 reporting + bank-change attack surface"
    tier_override: T2

# Optional tier metadata for other workflows.
tier_routes:
  T2:
    require_actor_kinds: [human]
    require_distinct_proposer_confirmer: true
    max_age_business_days: 5
  T3:
    require_distinct_humans: 2
    require_audit_evidence: true

# Illustrative rates. Reconciliation uses its configured FX adapter.
fx_rates:
  EUR_USD: "1.10"
  GBP_USD: "1.28"

# Entity IDs for override validation.
entities:
  - entity_id: us-parent
    name: "Northwind Software, Inc."
    timezone: "America/New_York"
    cutoff_time: "23:59"
    calendar: "US_FEDERAL"
    base_currency: "USD"
  - entity_id: uk-sub
    name: "Northwind UK"

entity_materiality_overrides:
  uk-sub: "2500"

# Aged-exception escalation policy.
aged_exception:
  threshold_business_days: 5
  calendar: "US_FEDERAL"
  on_aged: "escalate_to_manager"

# Approval envelope timeout — how long a PENDING envelope sits before
# the sweeper transitions it to EXPIRED.
approval_envelope:
  default_timeout_business_days: 5
  on_expire: "audit_and_close"
```

## Gate settings

- `materiality_threshold_usd` is required. Use a finite, nonnegative decimal
  amount up to 1,000,000,000,000,000 USD with at most two decimal places.
  This allows large corporate balances while keeping thresholds in USD cents.
  An engine confirm **above** the applicable threshold needs
  human review. Equality passes the materiality check.
- `entity_materiality_overrides` maps entity IDs to amounts with the same
  validation. IDs must exist in the seed's `entities.json` and in YAML
  `entities` when both lists are present. With only one list the engine uses
  that list. With neither it checks the entity IDs in `gl_entries.json`.
  Overrides with no verifiable owner are rejected.
- The gate uses the match's entity ID or looks up its GL entry ID in the
  configured seed's `gl_entries.json`. Keep this seed aligned with the database.
  A known entity without an override uses the global threshold. With overrides
  configured, missing, unknown or conflicting ownership requires human review,
  even if only one entity is listed. The lowest configured threshold applies
  to the human rationale check and audit record. Duplicate GL IDs stop startup.
- `account_sensitivity` maps quoted account codes to a required `tier_override`
  of `T2` or `T3` and an optional `reason`. Both require human confirmation
  in reconciliation. This check does not implement dual approval. The engine
  also includes every `code` tagged `"sensitivity": "forced_human"` in the
  seed's optional `chart_of_accounts.json` and every always-human account from
  `matching_spec.json`. YAML can add accounts but cannot remove either protection.
  For example, a threshold-only file keeps Customer Funds (1030) protected
  with the shipped matching spec.
- `strategies[].auto_confirm` overrides the matching spec for the named strategy.
  An explicit `true` can re-enable a disabled strategy. A threshold-only file
  preserves every strategy flag. If both files omit `exact_match`, the YAML
  gate requires human review for exact matches. The global or entity threshold
  governs materiality. The legacy `auto_confirm_limit_usd` field is metadata
  and follows the same USD validation as thresholds. Strategy descriptions
  and the `reconciliation` block in YAML do not change matching tolerances.
- `override_policy` supplies proposal text. `description` and
  `constraint_hard_rules` document policy. Editing prose does not change the
  structured controls. If YAML omits `aged_exception.threshold_business_days`,
  the engine reads the matching spec's aging rule (5 days in the shipped spec).
- The loader accepts the template and migration metadata including
  `reporting_framework`, `automation_tier_routes`, `tier_routes`, `fx_rates`,
  `approval_envelope` and `ap_three_way`. These sections do not configure
  reconciliation gate decisions.

## Validation and audit

The loader treats an omitted version as 1.0 and upgrades 1.0 to 1.1 in memory.
It rejects unsupported versions, malformed YAML, duplicate or unknown keys,
invalid control values and unknown override IDs. No startup migration writes
to your policy file.

After seeding, run `closegate-engine validate` to check the configuration and
database and see the source, global materiality and overrides. Review changes
through your normal approval process and restart the engine to apply them.

For each confirm or reject decision, `audit_events.payload_json` records
`policy_source` and `policy_sha256` for the exact loaded YAML bytes (or the
legacy matching spec bytes), plus `entity_id` and `materiality_threshold_usd`.
The hash covers that file alone. Retain the associated seed and chart of
accounts to interpret historical decisions.

## Where to go next

- [The policy gate](../concepts/the-policy-gate.md) — how the gate uses these fields
- [Currency and rounding](currency-and-rounding.md) — what units the gate works in
- [Timezone and calendar](timezone-and-calendar.md) — what the entity fields mean
- [Policy library](../policy-library/overview.md) — starter `policy.yaml`s for common company shapes
