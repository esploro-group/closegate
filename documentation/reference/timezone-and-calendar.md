---
title: closegate timezone and business calendar contract
description: How closegate handles per-entity timezones, business-day calendars, and UTC-at-rest invariants so multi-region closes never drop transactions across cutoffs.
---

# Timezone and calendar

<div class="answer-box" markdown>
**Per-entity timezone and business calendar are first-class in closegate policy.** Every timestamp is stored as UTC, rendered in the viewer's IANA zone, and read through a single clock module (`closegate_policy.clock.gate_now_utc()`). Each legal entity owns its own `(timezone, cutoff_time, calendar)`, and close-window overlaps surface as alerts so controllers can bin edge transactions deliberately.
</div>

Most close-cycle bugs come from sloppy time-handling: a transaction posted at 23:30 ET on April 30 in the US parent landing in the wrong period in the Tokyo subsidiary because someone used `datetime.now()` without an offset.

This page is the contract.

## The core rules

1. **UTC at rest.** Every timestamp in `recon.db`, `agent.db`, and the
   audit log is stored as ISO 8601 UTC.
2. **IANA tz for display.** The web UI renders local-time-with-offset
   per the viewing user's preference; raw timestamps in the audit log
   are always UTC.
3. **Single clock module.** All time reads go through
   `closegate_policy.clock.gate_now_utc()`. Tests override via
   `fake_now()`. Lint forbids `datetime.now()`/`datetime.utcnow()`
   outside this module in finance code.
4. **Per-entity policy.** Each legal entity has its own
   `(timezone, cutoff_time, calendar)`. No global cutoff is assumed.
5. **Close-window overlaps surface as alerts.** When two entities have
   different cutoffs in absolute UTC, the dashboard shows the overlap
   window so the controller can decide how to bin transactions in it.

## The Calendar enum

```python
from closegate_policy.calendar import Calendar
```

Built-in calendars:

| Calendar | Purpose | Library |
|---|---|---|
| `US_FEDERAL` | Federal Reserve / ACH business days | `holidays` |
| `US_NYSE` | NYSE trading days | `pandas_market_calendars` |
| `US_SIFMA` | SIFMA fixed-income recommendations | `pandas_market_calendars` |
| `EU_TARGET2` | ECB TARGET2 — Sat/Sun, Jan 1, Good Friday, Easter Monday, May 1, Dec 25/26 | custom (computes Easter) |
| `UK_BACS` | Bacs processing days follow England and Wales bank holidays | `holidays` (country=GB, subdiv=ENG) |
| `JP_BOJ` | Bank of Japan / JP civil closures | `holidays` (country=JP) |
| `JP_TSE` | Tokyo Stock Exchange trading days (XTKS) | `pandas_market_calendars` |
| `IN_NSE` | National Stock Exchange of India trading days | `pandas_market_calendars` |
| `IN_BSE` | Bombay Stock Exchange trading days | `pandas_market_calendars` |
| `IN_RBI` | Reserve Bank of India bank-business days | `holidays` (country=IN) |
| `CIVIL_<ISO_2>` | Civil/national holidays per ISO 3166-1 alpha-2 country code | `holidays` |

### Picking a calendar per entity

| Entity type | Recommended calendar | Why |
|---|---|---|
| US parent w/ Fedwire + ACH | `US_FEDERAL` | Tracks Federal Reserve closures; matches ACH/Fedwire ops |
| US trading desk | `US_NYSE` | T+1 settlement math depends on exchange days, not federal days |
| EU subsidiary (any country) | `EU_TARGET2` | Cash-settlement standard across the eurozone |
| UK subsidiary | `UK_BACS` | UK bank-clearing days; closes on bank holidays |
| Japanese subsidiary (banking ops) | `JP_BOJ` | Civil holidays including Golden Week, year-end |
| Japanese trading desk | `JP_TSE` | XTKS trading days; closes for Golden Week + JPX year-end break |
| Indian subsidiary (banking ops) | `IN_RBI` | RBI bank-business days; closes on national holidays |
| Indian trading desk | `IN_NSE` or `IN_BSE` | Exchange-specific closures including Diwali Muhurat trading session |

State-level Indian or German-Land-level closures are not in the
built-in adapters — register a custom adapter via
`register_calendar(name, HolidaysAdapter(name, country=..., subdiv=...))`
when state-level fidelity matters (e.g. Maharashtra Day for a Mumbai
back office).

Register custom calendars via `register_calendar(name, adapter)`. The
adapter just needs `is_business_day(date) -> bool` and `is_holiday(date)
-> bool`.

## Per-entity policy

```python
from closegate_policy.calendar import (
    EntityCalendarPolicy, Calendar, detect_close_overlap,
)
from datetime import date

us_parent = EntityCalendarPolicy(
    entity_id="us-parent",
    timezone="America/New_York",
    cutoff_time="23:59",
    calendar=Calendar.US_FEDERAL,
)
uk_sub = EntityCalendarPolicy(
    entity_id="uk-sub",
    timezone="Europe/London",
    cutoff_time="23:59",
    calendar=Calendar.UK_BACS,
)
de_sub = EntityCalendarPolicy(
    entity_id="de-sub",
    timezone="Europe/Berlin",
    cutoff_time="23:59",
    calendar=Calendar.EU_TARGET2,
)

overlaps = detect_close_overlap([us_parent, uk_sub, de_sub], date(2026, 4, 30))
# Returns 3 pairs of (entity, entity, cutoff_utc, cutoff_utc) — the dashboard
# turns these into red "multi-tz close overlap" banners so the controller
# knows which transactions land in the gap windows.
```

The `holdco` synthetic seed pack demonstrates this end-to-end —
generating it and running the overlap detector produces 3 real pairwise
overlap windows for 2026-04-30.

## Business-day arithmetic

```python
from closegate_policy.calendar import (
    next_business_day, previous_business_day, business_days_between,
)

next_business_day(date(2026, 5, 15), Calendar.EU_TARGET2)    # 2026-05-18 (skips Sat+Sun)
previous_business_day(date(2026, 5, 18), Calendar.EU_TARGET2) # 2026-05-15
business_days_between(date(2026, 5, 13), date(2026, 5, 20), Calendar.EU_TARGET2)  # 5
```

Used by the aged-exception sweeper: an exception sitting in `DETECTED`
or `ASSIGNED` for more than `aged_exception_business_days` (default 5)
is system-escalated to a manager.

## ACH cutoffs (NACHA same-day windows)

Same-day ACH has three submission windows: 10:30am, 2:45pm, and 4:45pm
Eastern Time. closegate's M3 AP 3-way match workflow encodes these:

```yaml
# policy.yaml (M3 expansion)
ach:
  cutoffs_et:
    - "10:30"
    - "14:45"
    - "16:45"
  refuse_outside_windows: true
```

The gate refuses payment-run submissions outside cutoff windows in
production deployments.

## Settlement cycles

| Asset | Settlement | Calendar |
|---|---|---|
| US equity | T+1 (since May 28, 2024) | `US_NYSE` |
| FX spot (USD/CAD) | T+1 | per-pair |
| FX spot (other) | T+2 | per-pair |
| ACH | Same-day or T+1, T+2 | `US_FEDERAL` (Federal Reserve) |
| Fedwire | Same-day | `US_FEDERAL` |
| Card networks | T+1 (typical) | `US_NYSE` |

The M3 AP workflow uses these to forecast cash availability per close
period.

## The single clock module

```python
from closegate_policy.clock import gate_now_utc, fake_now
from datetime import UTC, datetime

# Production: real time
now = gate_now_utc()
assert now.tzinfo is not None       # always tz-aware

# Tests: override
with fake_now(datetime(2026, 5, 14, 12, 30, tzinfo=UTC)):
    assert gate_now_utc().day == 14
```

Lint forbids `datetime.now()`, `datetime.utcnow()`, and `time.time()`
outside this module in finance code. Why: a "now" comparison inside a
transactional gate decision needs a single snapshot, not a clock-time
read that drifts between rule evaluations.

## What an auditor will ask

| Question | Answer |
|---|---|
| "Are timestamps stored in UTC?" | Yes. `audit_events.ts`, `matches.created_at`, `entries.ts` — all UTC ISO 8601. |
| "What timezone is used to determine close-cutoff?" | Per-entity. Each `entities.json` row carries timezone + cutoff. |
| "How do you handle transactions that straddle the cutoff?" | The dashboard surfaces the overlap window via `detect_close_overlap()`. A controller decides; the decision is audit-logged. |
| "What about business-day arithmetic for aged exceptions?" | `business_days_between()` uses the calendar declared on the entity. SOX-relevant. |
| "Do you handle DST transitions?" | Yes — IANA timezone database via stdlib `zoneinfo` (PEP 615). On Windows, the `tzdata` PyPI package is a dep. |

## Where to go next

- [Currency and rounding](currency-and-rounding.md) — the other half of the correctness story
- [policy.yaml reference](policy-yaml-reference.md) — where you declare per-entity policy
- [State machines](../concepts/state-machines.md) — how cutoffs interact with the period_close FSM
