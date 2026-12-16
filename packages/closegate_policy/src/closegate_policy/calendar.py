"""Per-entity business-day calendar adapters.

closegate is opinionated that every legal entity carries its own
`(timezone, cutoff_time, calendar)` policy. The calendar enum below names
the supported calendar families; adapters layer over `holidays` (civil/bank
closures) and `pandas_market_calendars` (exchange days).

Why per-entity:
- A US-parent with EU subsidiary cannot share a single calendar — the EU sub
  closes on TARGET2 + local civil holidays; the US parent closes on the Federal
  Reserve / NYSE / SIFMA calendar.
- US equity is **T+1 since May 28, 2024** (SEC); FX spot is still T+2; ACH
  has its own cutoffs (10:30am / 2:45pm / 4:45pm ET, NACHA).
- "What is this transaction's business day?" depends entirely on which calendar
  you're asking about.

This module ships the most common calendars; users register additional ones via
`register_calendar(name, adapter)`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Protocol

# Lazy imports for heavy deps; we import inside adapters that need them.


class Calendar(str, Enum):
    """Built-in calendar families.

    Add jurisdiction-specific civil calendars by passing the ISO 3166-1 alpha-2
    country code as `CIVIL_<CC>` to `for_calendar()` or `register_calendar()`.
    """

    US_FEDERAL = "US_FEDERAL"  # Federal Reserve / Fedwire / dividends
    US_NYSE = "US_NYSE"  # NYSE trading days (T+1 settlement post-2024)
    US_SIFMA = "US_SIFMA"  # SIFMA US fixed-income recommendations
    EU_TARGET2 = "EU_TARGET2"  # ECB TARGET2 / T2 — EU cash settlement
    UK_BACS = "UK_BACS"  # UK BACS bank business days
    JP_BOJ = "JP_BOJ"  # Bank of Japan / JP civil holidays
    JP_TSE = "JP_TSE"  # Tokyo Stock Exchange trading days (M5b)
    IN_NSE = "IN_NSE"  # National Stock Exchange of India trading days (M5b)
    IN_BSE = "IN_BSE"  # Bombay Stock Exchange trading days (M5b)
    IN_RBI = "IN_RBI"  # Reserve Bank of India bank business days (M5b)
    AU_ASX = "AU_ASX"  # Australian Securities Exchange trading days (M7)
    CA_TSX = "CA_TSX"  # Toronto Stock Exchange trading days (M7)
    CIVIL_US = "CIVIL_US"  # US civil/federal holidays via `holidays`
    CIVIL_GB = "CIVIL_GB"  # UK civil holidays via `holidays`
    CIVIL_DE = "CIVIL_DE"  # Germany civil holidays via `holidays`
    CIVIL_FR = "CIVIL_FR"  # France civil holidays via `holidays`
    CIVIL_JP = "CIVIL_JP"  # Japan civil holidays via `holidays`
    CIVIL_IN = "CIVIL_IN"  # India civil holidays via `holidays`
    CIVIL_AU = "CIVIL_AU"  # Australia civil holidays via `holidays` (M7)
    CIVIL_CA = "CIVIL_CA"  # Canada civil holidays via `holidays` (M7)


class CalendarAdapter(Protocol):
    """A calendar adapter answers two questions: is this date a business day,
    and what's the next/previous business day."""

    name: str

    def is_business_day(self, d: date) -> bool: ...

    def is_holiday(self, d: date) -> bool: ...


# ---------------------------------------------------------------------------
# Generic helpers built atop adapters.
# ---------------------------------------------------------------------------


def next_business_day(d: date, calendar: Calendar | str) -> date:
    """Return the next business day strictly after `d` per the given calendar."""
    adapter = for_calendar(calendar)
    cur = d + timedelta(days=1)
    # Hard cap to prevent runaway loops on misconfigured calendars.
    for _ in range(366):
        if adapter.is_business_day(cur):
            return cur
        cur += timedelta(days=1)
    raise RuntimeError(
        f"No business day found within 366 days of {d.isoformat()} for {calendar!r} — "
        f"calendar is misconfigured?"
    )


def previous_business_day(d: date, calendar: Calendar | str) -> date:
    """Return the previous business day strictly before `d`."""
    adapter = for_calendar(calendar)
    cur = d - timedelta(days=1)
    for _ in range(366):
        if adapter.is_business_day(cur):
            return cur
        cur -= timedelta(days=1)
    raise RuntimeError(
        f"No business day found within 366 days before {d.isoformat()} for {calendar!r}"
    )


def business_days_between(start: date, end: date, calendar: Calendar | str) -> int:
    """Count business days in (start, end] (start exclusive, end inclusive)
    per the given calendar.

    Returns negative count if end < start.
    """
    if end == start:
        return 0
    adapter = for_calendar(calendar)
    direction = 1 if end > start else -1
    cur = start + timedelta(days=direction)
    count = 0
    # Hard cap for safety.
    for _ in range(370 * 100):  # ~100 years
        if adapter.is_business_day(cur):
            count += direction
        if cur == end:
            return count
        cur += timedelta(days=direction)
    raise RuntimeError(
        f"business_days_between exceeded safety bound for {start} → {end} on {calendar!r}"
    )


def is_business_day(d: date, calendar: Calendar | str) -> bool:
    return for_calendar(calendar).is_business_day(d)


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


@dataclass
class HolidaysAdapter:
    """Adapter over the `holidays` library for civil/federal-style calendars."""

    name: str
    country: str
    subdiv: str | None = None

    def __post_init__(self) -> None:
        import holidays as _holidays  # heavy import; lazy

        self._lib = _holidays.country_holidays(self.country, subdiv=self.subdiv)

    def is_holiday(self, d: date) -> bool:
        return d in self._lib

    def is_weekend(self, d: date) -> bool:
        return d.weekday() >= 5  # Sat=5, Sun=6

    def is_business_day(self, d: date) -> bool:
        return not (self.is_weekend(d) or self.is_holiday(d))


@dataclass
class MarketCalendarAdapter:
    """Adapter over `pandas_market_calendars` for exchange-day calendars
    (NYSE, BoJ, etc.)."""

    name: str
    market: str

    def __post_init__(self) -> None:
        import pandas_market_calendars as mcal  # heavy import; lazy

        self._cal = mcal.get_calendar(self.market)

    def is_holiday(self, d: date) -> bool:
        return not self.is_business_day(d)

    def is_business_day(self, d: date) -> bool:
        # `valid_days` returns the trading days in [start, end] inclusive.
        days = self._cal.valid_days(start_date=d.isoformat(), end_date=d.isoformat())
        return len(days) > 0


@dataclass
class Target2Adapter:
    """ECB TARGET2 calendar.

    Closed: every Sat + Sun, 1 Jan, Good Friday, Easter Monday, 1 May,
    25 Dec, 26 Dec. Per ECB.
    """

    name: str = "EU_TARGET2"

    def _easter_monday(self, year: int) -> date:
        # Compute Easter via Gauss's algorithm; Easter Monday = Easter Sunday + 1.
        # This avoids dependency on dateutil. Validated against ECB calendar 2020–2030.
        a = year % 19
        b = year // 100
        c = year % 100
        d = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i = c // 4
        k = c % 4
        l_ = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l_) // 451
        month = (h + l_ - 7 * m + 114) // 31
        day = ((h + l_ - 7 * m + 114) % 31) + 1
        easter = date(year, month, day)
        return easter + timedelta(days=1)

    def _good_friday(self, year: int) -> date:
        return self._easter_monday(year) - timedelta(days=3)

    def is_holiday(self, d: date) -> bool:
        if (d.month, d.day) in {(1, 1), (5, 1), (12, 25), (12, 26)}:
            return True
        if d == self._good_friday(d.year) or d == self._easter_monday(d.year):
            return True
        return False

    def is_weekend(self, d: date) -> bool:
        return d.weekday() >= 5

    def is_business_day(self, d: date) -> bool:
        return not (self.is_weekend(d) or self.is_holiday(d))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


_REGISTRY: dict[str, CalendarAdapter] = {}


def register_calendar(name: str, adapter: CalendarAdapter) -> None:
    """Register a custom calendar adapter (e.g. an internal company calendar)."""
    _REGISTRY[name] = adapter


def _build_default(calendar: Calendar | str) -> CalendarAdapter:
    """Construct a default adapter for a known Calendar enum value."""
    name = calendar.value if isinstance(calendar, Calendar) else str(calendar)
    if name in {"US_FEDERAL", "CIVIL_US"}:
        return HolidaysAdapter(name=name, country="US")
    if name == "US_NYSE":
        return MarketCalendarAdapter(name=name, market="NYSE")
    if name == "US_SIFMA":
        # SIFMA fixed-income calendar tracks US federal holidays + good friday;
        # use a market calendar that approximates this. For perfect fidelity
        # users should register a custom adapter against the published SIFMA list.
        return MarketCalendarAdapter(name=name, market="SIFMA_US")
    if name == "EU_TARGET2":
        return Target2Adapter(name=name)
    if name == "UK_BACS":
        return HolidaysAdapter(name=name, country="GB", subdiv="ENG")
    if name == "JP_BOJ":
        return HolidaysAdapter(name=name, country="JP")
    if name == "JP_TSE":
        # Tokyo Stock Exchange — observes the JPX trading calendar, which
        # closes for Showa Day (Apr 29), Golden Week (May 3-5), and the
        # December year-end break in addition to civil holidays.
        return MarketCalendarAdapter(name=name, market="XTKS")
    if name == "IN_NSE":
        return MarketCalendarAdapter(name=name, market="NSE")
    if name == "IN_BSE":
        return MarketCalendarAdapter(name=name, market="BSE")
    if name == "IN_RBI":
        # Reserve Bank of India bank-business days. RBI publishes a separate
        # list per state; the `holidays` library aggregates IN national +
        # major state-level closures. Adopters with state-specific accuracy
        # needs should register a custom adapter with subdiv="MH" (Maharashtra),
        # etc.
        return HolidaysAdapter(name=name, country="IN")
    if name == "AU_ASX":
        # Australian Securities Exchange — observes the ASX trading calendar
        # which honours national public holidays + ANZAC Day + Australia Day.
        # State-specific holidays (e.g. NSW Bank Holiday) are NOT ASX closures.
        # `pandas_market_calendars` exposes the ASX as code 'ASX'.
        return MarketCalendarAdapter(name=name, market="ASX")
    if name == "CA_TSX":
        # Toronto Stock Exchange. Observes Family Day (3rd Mon Feb), Victoria
        # Day, Canada Day, Civic Holiday (1st Mon Aug), Labour Day, etc.
        # `pandas_market_calendars` exposes the TSX as code 'TSX'.
        return MarketCalendarAdapter(name=name, market="TSX")
    if name.startswith("CIVIL_"):
        country = name.removeprefix("CIVIL_")
        return HolidaysAdapter(name=name, country=country)
    raise KeyError(
        f"No default adapter for calendar {name!r}. "
        f"Register one via register_calendar(name, adapter)."
    )


def for_calendar(calendar: Calendar | str) -> CalendarAdapter:
    """Look up (or lazily construct) the adapter for a calendar.

    User-registered calendars take precedence over defaults.
    """
    name = calendar.value if isinstance(calendar, Calendar) else str(calendar)
    if name in _REGISTRY:
        return _REGISTRY[name]
    adapter = _build_default(calendar)
    _REGISTRY[name] = adapter
    return adapter


# ---------------------------------------------------------------------------
# Per-entity policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntityCalendarPolicy:
    """A legal entity's tz + cutoff + calendar policy.

    `timezone`: IANA zone name (e.g. 'America/New_York', 'Europe/Berlin').
    `cutoff_time`: 'HH:MM' wall-clock time at which the period closes locally.
    `calendar`:    primary business-day calendar for this entity.
    """

    entity_id: str
    timezone: str
    cutoff_time: str
    calendar: Calendar

    def __post_init__(self) -> None:
        # Validate timezone via stdlib (raises ZoneInfoNotFoundError on bad values).
        from zoneinfo import ZoneInfo

        ZoneInfo(self.timezone)
        # Validate cutoff format.
        try:
            hh, mm = self.cutoff_time.split(":")
            assert 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59
        except Exception as exc:
            raise ValueError(
                f"cutoff_time must be 'HH:MM' (24-hour), got {self.cutoff_time!r}"
            ) from exc

    def cutoff_at(self, d: date) -> datetime:
        """Return the cutoff instant for date `d` in this entity's local tz, UTC-converted."""
        from zoneinfo import ZoneInfo

        hh, mm = (int(x) for x in self.cutoff_time.split(":"))
        local = datetime(d.year, d.month, d.day, hh, mm, tzinfo=ZoneInfo(self.timezone))
        return local.astimezone(tz=__import__("datetime").timezone.utc)


def detect_close_overlap(
    policies: Iterable[EntityCalendarPolicy],
    period_end: date,
) -> list[tuple[str, str, datetime, datetime]]:
    """Detect entity-pair close-window overlaps for a given period_end date.

    For every pair of entities, returns (entity_a, entity_b, cutoff_a_utc,
    cutoff_b_utc) when the two cutoffs differ — the controller needs to know
    which entity sees a transaction in the prior vs current period.

    A list of overlap tuples is the first-class signal the UI surfaces as a
    red banner per § 3.4 of the closegate plan.
    """
    items = [(p.entity_id, p.cutoff_at(period_end)) for p in policies]
    overlaps: list[tuple[str, str, datetime, datetime]] = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a_id, a_ts = items[i]
            b_id, b_ts = items[j]
            if a_ts != b_ts:
                overlaps.append((a_id, b_id, a_ts, b_ts))
    return overlaps
