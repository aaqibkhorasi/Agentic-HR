"""Seed holiday lists cover 2026, 2027 and 2028, and nothing assumes a single year."""

from __future__ import annotations

from datetime import date

import pytest

from rules.calendar import business_days, is_business_day
from rules.candidates import find_candidates
from rules.engine import Requester
from seed.model import load_seed

YEARS = (2026, 2027, 2028)


@pytest.mark.parametrize("tenant", ["acme", "globex"])
def test_every_year_has_weekday_holidays(tenant: str) -> None:
    holidays = load_seed(tenant).tenant.policy.holidays
    assert list(holidays) == sorted(set(holidays))
    for year in YEARS:
        in_year = [
            h for h in holidays if h.year == year or (year == 2028 and h == date(2027, 12, 31))
        ]
        assert len(in_year) >= 8, year
    assert all(h.weekday() < 5 for h in holidays)


def test_acme_observed_days_in_each_year() -> None:
    holidays = set(load_seed("acme").tenant.policy.holidays)
    assert date(2026, 7, 3) in holidays and date(2026, 7, 4) not in holidays  # Saturday
    assert date(2027, 7, 5) in holidays  # Sunday
    assert date(2028, 7, 4) in holidays  # Tuesday
    assert date(2027, 12, 31) in holidays  # New Year's Day 2028 falls on a Saturday


def test_globex_observed_days_in_each_year() -> None:
    holidays = set(load_seed("globex").tenant.policy.holidays)
    assert {date(2026, 4, 3), date(2026, 4, 6), date(2028, 4, 14), date(2028, 4, 17)} <= holidays
    assert date(2026, 12, 28) in holidays  # Boxing Day 2026 falls on a Saturday
    assert date(2028, 1, 3) in holidays  # New Year's Day 2028 falls on a Saturday


@pytest.mark.parametrize("year", YEARS)
def test_holidays_are_skipped_in_every_year(year: int) -> None:
    holidays = load_seed("acme").tenant.policy.holidays
    christmas = [h for h in holidays if h.year == year and (h.month, h.day) == (12, 25)]
    if year == 2027:
        christmas = [date(2027, 12, 24)]  # Saturday the 25th is observed on Friday
    assert christmas
    assert not is_business_day(christmas[0], holidays)
    week = business_days(date(year, 11, 20), date(year, 11, 30), holidays)
    assert all(d not in holidays for d in week)


@pytest.mark.parametrize("year", [2026, 2028])
def test_candidate_search_charges_nothing_for_holidays_in_other_years(year: int) -> None:
    policy = load_seed("acme").tenant.policy
    result = find_candidates(
        policy,
        Requester(start_date=date(2020, 1, 6), department="Engineering"),
        100_000,
        (),
        {},
        (),
        (year, 11),
        4,
        "VACATION",
        date(2026, 1, 5),
        100,
    )
    with_holiday = [c for c in result.candidates if c.holidays]
    assert with_holiday
    for c in with_holiday:
        assert c.hours == 800 * c.business_days
        assert all(h.year == year for h in c.holidays)
