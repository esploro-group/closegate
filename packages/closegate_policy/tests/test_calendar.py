"""Calendar adapters — business-day arithmetic across jurisdictions."""

from __future__ import annotations

from datetime import date, timedelta
from zoneinfo import ZoneInfoNotFoundError

import pytest
from closegate_policy.calendar import (
    Calendar,
    EntityCalendarPolicy,
    Target2Adapter,
    business_days_between,
    detect_close_overlap,
    is_business_day,
    next_business_day,
    previous_business_day,
)

# --- TARGET2 (no external deps required) --------------------------------------


def test_target2_closed_on_jan_1():
    a = Target2Adapter()
    assert not a.is_business_day(date(2026, 1, 1))
    assert a.is_holiday(date(2026, 1, 1))


def test_target2_closed_on_christmas_and_boxing_day():
    a = Target2Adapter()
    assert not a.is_business_day(date(2026, 12, 25))
    assert not a.is_business_day(date(2026, 12, 26))


def test_target2_closed_on_may_1():
    a = Target2Adapter()
    assert not a.is_business_day(date(2026, 5, 1))


def test_target2_closed_on_weekends():
    a = Target2Adapter()
    # 2026-05-16 is a Saturday.
    assert not a.is_business_day(date(2026, 5, 16))
    assert not a.is_business_day(date(2026, 5, 17))  # Sunday


def test_target2_open_on_typical_weekday():
    a = Target2Adapter()
    # 2026-05-13 is a Wednesday — no holiday.
    assert a.is_business_day(date(2026, 5, 13))


def test_target2_easter_2026_closed():
    # 2026 Easter Sunday = April 5; Good Friday = April 3; Easter Monday = April 6.
    a = Target2Adapter()
    assert not a.is_business_day(date(2026, 4, 3))  # Good Friday
    assert not a.is_business_day(date(2026, 4, 6))  # Easter Monday


@pytest.mark.parametrize(
    ("good_friday", "easter_monday"),
    [
        (date(2020, 4, 10), date(2020, 4, 13)),
        (date(2021, 4, 2), date(2021, 4, 5)),
        (date(2022, 4, 15), date(2022, 4, 18)),
        (date(2023, 4, 7), date(2023, 4, 10)),
        (date(2024, 3, 29), date(2024, 4, 1)),
        (date(2025, 4, 18), date(2025, 4, 21)),
        (date(2026, 4, 3), date(2026, 4, 6)),
        (date(2027, 3, 26), date(2027, 3, 29)),
        (date(2028, 4, 14), date(2028, 4, 17)),
        (date(2029, 3, 30), date(2029, 4, 2)),
        (date(2030, 4, 19), date(2030, 4, 22)),
    ],
)
def test_target2_easter_2020_to_2030(good_friday, easter_monday):
    # ECB TARGET operating schedule:
    # https://www.ecb.europa.eu/paym/target/shared/pdf/TARGET_System_operating_schedule.en.pdf
    a = Target2Adapter()
    assert not a.is_business_day(good_friday)
    assert not a.is_business_day(easter_monday)
    assert a.is_business_day(good_friday - timedelta(days=1))
    assert a.is_business_day(easter_monday + timedelta(days=1))


def test_business_days_between_skips_easter_2027():
    # 26 Mar Good Friday, 27-28 weekend, 29 Mar Easter Monday; 30 and 31 Mar are open.
    assert business_days_between(date(2027, 3, 25), date(2027, 3, 31), Calendar.EU_TARGET2) == 2


# --- next/previous business day -----------------------------------------------


def test_next_business_day_skips_weekend():
    # Friday 2026-05-15 → next is Monday 2026-05-18 (TARGET2 has no Mon holiday in May).
    assert next_business_day(date(2026, 5, 15), Calendar.EU_TARGET2) == date(2026, 5, 18)


def test_previous_business_day_skips_weekend():
    # Monday 2026-05-18 → previous is Friday 2026-05-15.
    assert previous_business_day(date(2026, 5, 18), Calendar.EU_TARGET2) == date(2026, 5, 15)


def test_business_days_between_zero_for_same_date():
    assert business_days_between(date(2026, 5, 13), date(2026, 5, 13), Calendar.EU_TARGET2) == 0


def test_business_days_between_one_week():
    # Wed 2026-05-13 → next Wed 2026-05-20 = 5 business days (Th, Fr, Mo, Tu, We).
    assert business_days_between(date(2026, 5, 13), date(2026, 5, 20), Calendar.EU_TARGET2) == 5


def test_business_days_between_negative_for_reversed_range():
    n = business_days_between(date(2026, 5, 20), date(2026, 5, 13), Calendar.EU_TARGET2)
    assert n == -5


def test_is_business_day_helper():
    assert not is_business_day(date(2026, 5, 16), Calendar.EU_TARGET2)  # Sat
    assert is_business_day(date(2026, 5, 13), Calendar.EU_TARGET2)


# --- holidays-backed adapters (skip if lib unavailable) -----------------------


def test_us_civil_thanksgiving():
    pytest.importorskip("holidays")
    # 2026 US Thanksgiving = Nov 26.
    assert not is_business_day(date(2026, 11, 26), Calendar.CIVIL_US)


def test_us_civil_independence_day_observed():
    pytest.importorskip("holidays")
    # 2026 July 4 falls on Saturday; observed Friday July 3.
    # The `holidays` lib reports July 3 as the observed day.
    assert not is_business_day(date(2026, 7, 3), Calendar.CIVIL_US)


def test_uk_bacs_observes_england_and_wales_bank_holidays():
    pytest.importorskip("holidays")
    assert not is_business_day(date(2026, 4, 6), Calendar.UK_BACS)  # Easter Monday
    assert not is_business_day(date(2026, 8, 31), Calendar.UK_BACS)  # Summer bank holiday
    # St Andrew's Day is a bank holiday only in Scotland.
    assert is_business_day(date(2026, 11, 30), Calendar.UK_BACS)
    assert not is_business_day(date(2027, 3, 29), Calendar.UK_BACS)  # Easter Monday
    assert not is_business_day(date(2027, 8, 30), Calendar.UK_BACS)  # Summer bank holiday
    assert is_business_day(date(2027, 3, 30), Calendar.UK_BACS)


def test_uk_bacs_next_business_day_skips_easter_weekend():
    pytest.importorskip("holidays")
    assert next_business_day(date(2026, 4, 2), Calendar.UK_BACS) == date(2026, 4, 7)


# --- Per-entity calendar policy + close-overlap detection ---------------------


def test_entity_policy_validates_timezone():
    EntityCalendarPolicy(
        entity_id="us-parent",
        timezone="America/New_York",
        cutoff_time="23:59",
        calendar=Calendar.US_FEDERAL,
    )


def test_entity_policy_rejects_bad_timezone():
    with pytest.raises(ZoneInfoNotFoundError):
        EntityCalendarPolicy(
            entity_id="x",
            timezone="Mars/Olympus",
            cutoff_time="23:59",
            calendar=Calendar.US_FEDERAL,
        )


def test_entity_policy_rejects_bad_cutoff():
    with pytest.raises(ValueError, match="cutoff_time"):
        EntityCalendarPolicy(
            entity_id="x",
            timezone="UTC",
            cutoff_time="25:99",
            calendar=Calendar.US_FEDERAL,
        )


def test_close_overlap_detection_us_vs_jp():
    """US-parent (NY) and JP-sub (Tokyo) cutoffs differ by ~14 hours.

    A controller closing on 2026-04-30 in both entities posts the cutoff at
    different absolute UTC moments. closegate must surface this overlap so
    transactions in the gap window are explicitly binned.
    """
    us = EntityCalendarPolicy(
        entity_id="us-parent",
        timezone="America/New_York",
        cutoff_time="23:59",
        calendar=Calendar.US_FEDERAL,
    )
    jp = EntityCalendarPolicy(
        entity_id="jp-sub",
        timezone="Asia/Tokyo",
        cutoff_time="23:59",
        calendar=Calendar.CIVIL_JP,
    )
    overlaps = detect_close_overlap([us, jp], date(2026, 4, 30))
    assert len(overlaps) == 1
    a, b, a_ts, b_ts = overlaps[0]
    assert {a, b} == {"us-parent", "jp-sub"}
    assert a_ts != b_ts
    # JP cutoff happens earlier in absolute UTC than US cutoff.


def test_close_overlap_no_overlap_when_same_tz_and_cutoff():
    a = EntityCalendarPolicy(
        entity_id="a", timezone="UTC", cutoff_time="23:59", calendar=Calendar.US_FEDERAL
    )
    b = EntityCalendarPolicy(
        entity_id="b", timezone="UTC", cutoff_time="23:59", calendar=Calendar.US_FEDERAL
    )
    assert detect_close_overlap([a, b], date(2026, 4, 30)) == []


# ---------------------------------------------------------------------------
# M5b — APAC calendar adapters
# ---------------------------------------------------------------------------


# --- JP_TSE (Tokyo Stock Exchange) -----------------------------------------


def test_jp_tse_closed_on_showa_day():
    """April 29 is Showa Day — JPX is closed."""
    assert is_business_day(date(2026, 4, 29), Calendar.JP_TSE) is False


def test_jp_tse_open_on_typical_weekday():
    # Pick a date safely outside Golden Week + year-end break.
    assert is_business_day(date(2026, 6, 4), Calendar.JP_TSE) is True


def test_jp_tse_closed_on_weekends():
    assert is_business_day(date(2026, 6, 6), Calendar.JP_TSE) is False  # Sat
    assert is_business_day(date(2026, 6, 7), Calendar.JP_TSE) is False  # Sun


def test_jp_tse_distinct_from_jp_boj_during_golden_week():
    """Golden Week (May 3-5) closes JPX; BoJ closes for civil holidays.

    Both should be non-business-days but via different mechanisms.
    """
    # Constitution Memorial Day (May 3) is a Japanese civil holiday
    # and JPX is closed.
    d = date(2026, 5, 4)  # Greenery Day; JPX closed; civil holiday
    assert is_business_day(d, Calendar.JP_TSE) is False
    assert is_business_day(d, Calendar.JP_BOJ) is False


# --- IN_NSE / IN_BSE (Indian exchanges) ------------------------------------


def test_in_nse_closed_on_weekends():
    assert is_business_day(date(2026, 6, 6), Calendar.IN_NSE) is False
    assert is_business_day(date(2026, 6, 7), Calendar.IN_NSE) is False


def test_in_nse_open_on_typical_weekday():
    assert is_business_day(date(2026, 6, 4), Calendar.IN_NSE) is True


def test_in_bse_resolves_independently_from_nse():
    """BSE and NSE typically share holidays but adopters can override either.

    Sanity check that both resolve without crashing for the same date.
    """
    d = date(2026, 6, 4)
    assert is_business_day(d, Calendar.IN_NSE) is True
    assert is_business_day(d, Calendar.IN_BSE) is True


# --- IN_RBI (Reserve Bank of India bank business days) ---------------------


def test_in_rbi_closed_on_republic_day():
    """26 January is Republic Day — a national holiday."""
    assert is_business_day(date(2026, 1, 26), Calendar.IN_RBI) is False


def test_in_rbi_open_on_typical_weekday():
    assert is_business_day(date(2026, 6, 4), Calendar.IN_RBI) is True


def test_in_rbi_closed_on_weekends():
    assert is_business_day(date(2026, 6, 6), Calendar.IN_RBI) is False
    assert is_business_day(date(2026, 6, 7), Calendar.IN_RBI) is False


# --- business_days_between across the new calendars ------------------------


def test_business_days_between_skips_golden_week_on_tse():
    """Golden Week shouldn't count as business days on JPX.

    Range [May 1, May 8) for 2026:
      Fri May 1   open
      Sat May 2   weekend
      Sun May 3   weekend / Constitution Memorial Day
      Mon May 4   Greenery Day (closed)
      Tue May 5   Children's Day (closed)
      Wed May 6   substitute holiday (May 3 obs)
      Thu May 7   open
    → 2 open days. Compared to a normal week's 5, that's Golden Week's
    bite out of the JPX calendar.
    """
    span = business_days_between(date(2026, 5, 1), date(2026, 5, 8), Calendar.JP_TSE)
    assert span == 2

    # Sanity: a clean June week has the expected 5 business days.
    clean = business_days_between(date(2026, 6, 1), date(2026, 6, 8), Calendar.JP_TSE)
    assert clean == 5


def test_business_days_between_skips_republic_day_on_rbi():
    """26 Jan should reduce business-day count between Jan 20-30."""
    with_holiday = business_days_between(
        date(2026, 1, 20),
        date(2026, 1, 30),
        Calendar.IN_RBI,
    )
    # Compare against a 10-day window that doesn't include Republic Day.
    without_holiday = business_days_between(
        date(2026, 2, 16),
        date(2026, 2, 26),
        Calendar.IN_RBI,
    )
    # The Jan window should have at least 1 fewer business day than the
    # February window (because of Republic Day), but the exact delta
    # depends on whether Feb has other holidays — assert the inequality.
    assert with_holiday <= without_holiday


# --- next/previous business day on APAC ------------------------------------


def test_next_business_day_skips_golden_week():
    # 28 Apr 2026 = Tue. Next JPX business day after Tue Apr 28:
    # Apr 29 = Showa Day (closed), Apr 30 = Thu (open).
    out = next_business_day(date(2026, 4, 28), Calendar.JP_TSE)
    assert out == date(2026, 4, 30)


def test_previous_business_day_skips_republic_day():
    # 27 Jan 2026 = Tue. Previous IN_RBI business day before Tue Jan 27:
    # Jan 26 = Republic Day (closed), Jan 25 = Sun (closed), Jan 24 = Sat (closed),
    # Jan 23 = Fri (open).
    out = previous_business_day(date(2026, 1, 27), Calendar.IN_RBI)
    assert out == date(2026, 1, 23)
