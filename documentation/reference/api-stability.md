---
title: closegate API stability and semver commitment (v1.0)
description: closegate's v1.0 commitment is strict semver on a small public surface. This page enumerates every stable, experimental, and internal API.
---

# API stability (v1.0)

<div class="answer-box" markdown>
**closegate's v1.0 commitment is strict semver on a deliberately small public surface.** Patch releases never change behavior; minor releases add but never remove or rename; major releases may break only after a prior minor ships `DeprecationWarning`. Experimental surfaces may change in any minor release — pin a version if you depend on them. Anything not enumerated on this page is internal and fair game between minors.
</div>

This page enumerates every public API — what's stable, what's experimental, what's internal.

The v1.0 surface is intentionally **small** so the maintenance burden of "you can't break this" stays sustainable. Functionality outside this list is fair game to change between minor releases without a deprecation cycle.

## What stable means

For surfaces marked **Stable (v1.0)** in this page:

- **Patch releases (`v1.0.x`)** never change behavior or signatures.
- **Minor releases (`v1.x.0`)** add but do not remove or rename.
  New optional arguments are fine; removing arguments or changing
  defaults is not.
- **Major releases (`v2.0.0`)** may break — with at least one
  prior minor release shipping a `DeprecationWarning`.

For surfaces marked **Experimental**:

- May change in any minor release. Adopters who depend on these
  pin to a specific version and read CHANGELOG before upgrading.
- We try not to break experimental surfaces, but we don't
  promise.

For surfaces marked **Internal**:

- Underscored / private modules. Any change is fair game any
  time. If you find yourself importing one of these, file an
  issue — we'd rather promote the API than have you live on a
  private one.

## Stable v1.0 surface

### `closegate_policy` package

| Surface | Status | Notes |
|---|---|---|
| `closegate_policy.gate.evaluate(action, match, actor, ...)` | **Stable** | The chokepoint function. Signature frozen. |
| `closegate_policy.gate.Action` enum | **Stable** | New values may be added (minor); existing values never removed. |
| `closegate_policy.gate.{Allow,Deny,RequireHumanApproval}` | **Stable** | The Decision union. New decision types not anticipated. |
| `closegate_policy.gate.{MatchContext,ActorContext,PolicyConfig}` | **Stable** | Boundary dataclasses; new optional fields may be added. |
| `closegate_policy.money.Money` | **Stable** | Decimal-only arithmetic; `format_for_locale()` added in M5b. |
| `closegate_policy.money.{quantize,quantize_to_currency,to_minor,to_dict,from_dict}` | **Stable** | |
| `closegate_policy.currencies.{lookup,register_currency,CurrencySpec}` | **Stable** | New currencies added (minor); registry contract frozen. |
| `closegate_policy.calendar.{Calendar,for_calendar,register_calendar,next/previous_business_day,business_days_between}` | **Stable** | New calendars added (minor); contract frozen. M5b added JP_TSE / IN_NSE / IN_BSE / IN_RBI. |
| `closegate_policy.entity_overlap.{EntityCloseConfig,detect_overlap_windows,overlap_analysis_to_dict}` | **Stable** | M2.4 |
| `closegate_policy.anomalies.{AnomalySignal,AnomalySeverity,DetectorContext,EntrySnapshot,detect_all,register_detector}` | **Stable** | M2.5 |
| `closegate_policy.audit.{AuditEvent,emit,subscribe}` | **Stable** | Audit-event subscriber registry; persistence lives in `closegate_engine.store.repos.AuditRepo`. |
| `closegate_policy.identity.{Actor,ActorKind}` | **Stable** | Identity primitives. |
| `closegate_policy.clock.{gate_now_utc,fake_now}` | **Stable** | Single time source. |
| `closegate_policy.tiers.{Tier,register_tool}` | **Stable** | T0/T1/T2/T3 model. |
| `closegate_policy.fsm.*` | **Stable** | Per-FSM transition tables. New FSMs added (minor). |
| `closegate_policy.migrations.{Migration,migrate_dict,migrate_file,register}` | **Stable** | Codemod framework; each shipped migration treated as part of the stable surface. |

### `closegate_engine` package

| Surface | Status | Notes |
|---|---|---|
| `closegate-engine` CLI commands (top-level) | **Stable** | `init / seed / reset / validate / recon / state / audit / policy / policy-migrate / mcp / ap / sweeper` — argument signatures frozen. New commands added (minor). |
| `closegate_engine.config.{EngineSettings,load_settings,load_matching_spec,MatchingSpec}` | **Stable** | Settings + spec loaders. |
| MCP tool names + argument schemas (16 tools) | **Stable** | The tool list pinned via `tests/test_mcp_registry_manifest.py`. New tools added (minor); existing tool signatures frozen. |
| MCP resource URIs (e.g. `recon://status`, `ap://invoices`) | **Stable** | The resource list pinned via tests. New resources added (minor); existing URIs frozen. |
| `closegate_engine.store.backend.{StorageBackend,SQLiteBackend,register_backend,get_backend}` | **Stable** | v1.0 Phase 1 |
| `closegate_engine.notifiers.{ApprovalEnvelope,EscalationEnvelope,NotifierDispatcher,SlackNotifier,TeamsNotifier,...}` | **Stable** | M4.1/M4.2; including `format_for_locale` extension surface. |
| `closegate_engine.ingest.base.{IngestionAdapter,IngestedEntry,AdapterHealth,Period,SourceKind}` | **Stable** | M0.3 ingestion contract. |

### `closegate_agent` package

| Surface | Status | Notes |
|---|---|---|
| Agent service REST endpoints | **Stable** | URL paths + JSON shapes frozen. Documented in [`reference/mcp-tools.md`](mcp-tools.md) for the MCP-proxied paths. |
| `closegate_agent.auth_backend.{AuthBackend,HeaderTrustBackend,OIDCBackend,register_auth_backend,get_auth_backend}` | **Stable** | v1.0 Phase 2 |

### `policy.yaml` schema

| Field | Status | Notes |
|---|---|---|
| `version` | **Stable** | Must be present; codemod handles transitions. |
| `materiality_threshold_usd` | **Stable** | |
| `account_sensitivity` map | **Stable** | New per-account fields added (minor). |
| `entities[]` block (with `timezone, cutoff_time, calendar, base_currency`) | **Stable** | Per-entity overrides (Phase 4 follow-up) marked Experimental. |
| `aged_exception` block | **Stable** | |
| `approval_envelope` block | **Stable** | |
| `automation_tier_routes` block (T0-T3 mapping) | **Stable** | |
| `reconciliation` + `ap_three_way` tolerance blocks | **Stable** | |

### SQLite schema

| Table | Status | Notes |
|---|---|---|
| `audit_events` | **Stable** | Schema + triggers + hash chain frozen. New columns added (minor) only if backwards-compatible (nullable, default). |
| `actors` | **Stable** | |
| `entries` / `matches` | **Stable** | Recon tables. |
| `ap_records` (polymorphic) | **Stable** | New `record_kind` values added (minor). |
| `escalations` | **Stable** | M2.6 |
| `outbox` | **Stable** | M0.4 transactional outbox. |
| `idempotency_keys` / `advisory_locks` | **Stable** | M0.4 |

## Experimental surfaces (v1.0)

| Surface | Why experimental |
|---|---|
| `closegate_engine.store.backend.PostgresBackend` | Scaffold; SQL dialect translation not complete. Becomes Stable when an adopter has shipped a working subclass + the upstream tests run green against Postgres. |
| `closegate_agent.auth_backend.OIDCBackend` | Scaffold; token-validation path not implemented. |
| Per-entity `overrides` block in `policy.yaml` | Parsed but not enforced per-decision yet. Stable shape; enforcement is the experimental part. |
| ML-augmented fuzzy matching | Not shipped; mentioned on the roadmap as post-v1.0. |
| Multi-tenant deployment shape | Not shipped; single-tenant is the only supported topology. |

## Internal surfaces (v1.0)

Everything under a `_`-prefixed module or function is internal and
may change without notice:

- `closegate_engine.workflows.*._helpers` modules
- `closegate_policy._*` private modules (none today; placeholder)
- Anything imported in tests via the `from package._internal import X`
  pattern

If you find yourself depending on an internal API, please open a
GitHub issue — we'd rather promote the API to stable than have
you live on a private one.

## Deprecation policy

Once we mark a surface stable, removing it requires:

1. A `DeprecationWarning` in the release that announces the
   intent. Warning carries the planned removal version + the
   recommended replacement.
2. At least **one minor release** shipped with the warning.
3. The actual removal lands in the next major release (`v2.0.0`,
   `v3.0.0`, ...).

Example:

```
v1.5.0 ships:
  warnings.warn(
    "closegate_engine.foo.legacy_helper is deprecated; "
    "use closegate_engine.foo.new_helper instead. "
    "Will be removed in v2.0.0.",
    DeprecationWarning,
  )

v1.6.0, v1.7.0, ... continue to work + emit the warning

v2.0.0 removes legacy_helper
```

Patch (`v1.5.0` → `v1.5.1`) never adds or removes warnings; only
bug fixes.

## LTS commitment

closegate v1.0 carries an **18-month LTS commitment**:

- Security patches backported to v1.0.x for 18 months after
  v2.0.0 ships.
- Critical bug fixes backported on the same timeline.
- The maintainer organization (forming at v1.0; see
  [community](../about/community.md)) is responsible for triaging
  + landing the backports.

After 18 months, v1.0 enters "end-of-life security only" — the
team accepts security-only PRs but does not actively triage.

## See also

- [Versioning + deprecation](../about/versioning-and-deprecation.md)
  — the higher-level policy doc
- [v1.0 launch checklist](../about/v1-launch-checklist.md) — the
  go/no-go for cutting v1.0
- [Roadmap](../about/roadmap.md) — the broader release schedule
- [RFC 0001](https://github.com/esploro-group/closegate/blob/main/docs/rfcs/0001-policy-yaml-schema.md)
  — schema versioning + migration contract (cross-references this page)
