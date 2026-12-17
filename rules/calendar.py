"""Business days: Monday to Friday, not one of the tenant's company holidays."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, timedelta

_ONE_DAY = timedelta(days=1)


def is_business_day(day: date, holidays: Collection[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


def business_days(start: date, end: date, holidays: Collection[date]) -> list[date]:
    """Business days from start to end, both included. Empty when start is after end."""
    days = []
    day = start
    while day <= end:
        if is_business_day(day, holidays):
            days.append(day)
        day += _ONE_DAY
    return days


def business_days_between(after: date, before: date, holidays: Collection[date]) -> int:
    """Business days strictly after `after` and strictly before `before`."""
    return len(business_days(after + _ONE_DAY, before - _ONE_DAY, holidays))
