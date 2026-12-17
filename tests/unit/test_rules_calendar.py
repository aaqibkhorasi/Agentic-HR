"""Business days: Monday to Friday, not a company holiday."""

from __future__ import annotations

from datetime import date

from rules.calendar import business_days, business_days_between, is_business_day

THANKSGIVING = (date(2027, 11, 25), date(2027, 11, 26))  # Thursday, Friday
NEW_YEAR = (date(2027, 12, 31), date(2028, 1, 3))  # Friday 2027, Monday 2028 (made up)


def test_weekdays_are_business_days() -> None:
    assert is_business_day(date(2027, 3, 1), ())  # Monday
    assert is_business_day(date(2027, 3, 5), ())  # Friday


def test_weekends_are_not() -> None:
    assert not is_business_day(date(2027, 3, 6), ())  # Saturday
    assert not is_business_day(date(2027, 3, 7), ())  # Sunday


def test_holidays_are_not() -> None:
    assert not is_business_day(date(2027, 11, 25), THANKSGIVING)
    assert is_business_day(date(2027, 11, 24), THANKSGIVING)


def test_business_days_of_a_week() -> None:
    week = business_days(date(2027, 3, 1), date(2027, 3, 7), ())
    assert week == [date(2027, 3, d) for d in range(1, 6)]


def test_business_days_skip_holidays() -> None:
    days = business_days(date(2027, 11, 22), date(2027, 11, 26), THANKSGIVING)
    assert days == [date(2027, 11, 22), date(2027, 11, 23), date(2027, 11, 24)]


def test_business_days_across_the_new_year() -> None:
    days = business_days(date(2027, 12, 30), date(2028, 1, 4), NEW_YEAR)
    assert days == [date(2027, 12, 30), date(2028, 1, 4)]


def test_business_days_of_one_day_and_of_none() -> None:
    assert business_days(date(2027, 3, 3), date(2027, 3, 3), ()) == [date(2027, 3, 3)]
    assert business_days(date(2027, 3, 6), date(2027, 3, 7), ()) == []
    assert business_days(date(2027, 3, 5), date(2027, 3, 1), ()) == []


def test_business_days_between_counts_strictly_inside() -> None:
    monday, wednesday, thursday = date(2027, 3, 1), date(2027, 3, 3), date(2027, 3, 4)
    assert business_days_between(monday, thursday, ()) == 2  # Tuesday, Wednesday
    assert business_days_between(monday, wednesday, ()) == 1
    assert business_days_between(monday, monday, ()) == 0
    assert business_days_between(thursday, monday, ()) == 0


def test_business_days_between_skips_weekends_and_holidays() -> None:
    friday, next_tuesday = date(2027, 3, 5), date(2027, 3, 9)
    assert business_days_between(friday, next_tuesday, ()) == 1  # Monday only
    wednesday, next_monday = date(2027, 11, 24), date(2027, 11, 29)
    assert business_days_between(wednesday, next_monday, THANKSGIVING) == 0
