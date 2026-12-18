"""Rank the windows of time off in a month by team load and team events.

Pure functions, no AWS calls. Every window is checked with the rules engine, so
a window is offered only when check_request allows it; this module only scores
the windows that pass. Lower score is better, and all numbers are integers.

Score = team_load_total * 10 + event_business_days * 25; ties go to the earlier start.
When the team load is None (a team too small to compare) it adds nothing.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from rules.calendar import business_days, is_business_day
from rules.engine import LeaveRequest, Requester, check_request
from rules.events import TeamEvent
from rules.policy import Policy

MIN_DAYS: Final = 1
MAX_DAYS: Final = 10
DEFAULT_TOP: Final = 2
LOAD_WEIGHT: Final = 10
EVENT_WEIGHT: Final = 25


@dataclass(frozen=True)
class Candidate:
    start: date
    end: date
    business_days: int
    hours: int  # hours x 100
    team_load_total: int | None  # None: the team is too small to compare
    team_load_max: int | None
    events: tuple[str, ...]
    holidays: tuple[date, ...]
    score: int
    reason: str


@dataclass(frozen=True)
class CandidateSearch:
    candidates: tuple[Candidate, ...]
    considered: int
    allowed: int
    refusals: tuple[tuple[str, int], ...]  # (violation code, count), only when none allowed
    # Hours x 100 of the cheapest window refused for balance; only when none is allowed.
    needed_hours: int | None = None


def find_candidates(
    policy: Policy,
    requester: Requester,
    available_hours: int,
    existing: Sequence[tuple[date, date]],
    team_load: Mapping[date, int] | None,
    team_events: Sequence[TeamEvent],
    month: tuple[int, int],
    days: int,
    leave_type: str,
    today: date,
    top: int = DEFAULT_TOP,
) -> CandidateSearch:
    """Rank the windows of `days` business days that start in `month` (year, month)."""
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(f"days must be from {MIN_DAYS} to {MAX_DAYS}")
    year, number = month
    first = date(year, number, 1)  # ValueError for a bad month
    after = date(year + (number == 12), number % 12 + 1, 1)
    # Enough calendar days after the month to finish the last window (weekends, holidays).
    run = business_days(first, after + timedelta(days=days * 2 + 14), policy.holidays)
    events = tuple(e for e in team_events if e.applies_to(requester.department))

    allowed: list[Candidate] = []
    refusals: Counter[str] = Counter()
    considered = 0
    short_hours: list[int] = []
    for index, start in enumerate(run):
        if start >= after:
            break
        window = run[index : index + days]
        if len(window) < days:
            break
        considered += 1
        end = window[-1]
        decision = check_request(
            policy,
            requester,
            LeaveRequest(start, end, leave_type),
            available_hours,
            today,
            existing,
        )
        if not decision.allowed:
            refusals.update(v.code for v in decision.violations)
            if [v.code for v in decision.violations] == ["INSUFFICIENT_BALANCE"]:
                # Short on balance only: a window that is also refused for another reason
                # would not be bookable with more hours, so its cost says nothing useful.
                short_hours.append(decision.hours)
            continue
        allowed.append(_candidate(policy, window, start, end, decision.hours, team_load, events))

    allowed.sort(key=lambda c: (c.score, c.start))
    summary = (
        () if allowed else tuple(sorted(refusals.items(), key=lambda item: (-item[1], item[0])))
    )
    needed = min(short_hours) if short_hours and not allowed else None
    return CandidateSearch(tuple(allowed[: max(top, 0)]), considered, len(allowed), summary, needed)


def _candidate(
    policy: Policy,
    window: list[date],
    start: date,
    end: date,
    hours: int,
    team_load: Mapping[date, int] | None,
    events: Sequence[TeamEvent],
) -> Candidate:
    if team_load is None:
        total: int | None = None
        peak: int | None = None
    else:
        loads = [team_load.get(day, 0) for day in window]
        total, peak = sum(loads), max(loads)
    event_days = sum(1 for day in window if any(e.covers(day) for e in events))
    names = tuple(sorted({e.name for e in events if any(e.covers(day) for day in window)}))
    holidays = tuple(
        h
        for h in sorted(policy.holidays)
        if start <= h <= end and h.weekday() < 5 and not is_business_day(h, policy.holidays)
    )
    return Candidate(
        start=start,
        end=end,
        business_days=len(window),
        hours=hours,
        team_load_total=total,
        team_load_max=peak,
        events=names,
        holidays=holidays,
        score=(total or 0) * LOAD_WEIGHT + event_days * EVENT_WEIGHT,
        reason=_reason(len(window), total, peak, names, len(holidays)),
    )


def _reason(
    days: int, total: int | None, peak: int | None, events: tuple[str, ...], holidays: int
) -> str:
    if total is None or peak is None:
        load = "the team is too small to compare time off"
    elif total == 0:
        load = "no teammates are off"
    else:
        load = f"{total} teammate-days off in total, at most {peak} on one day"
    parts = [f"{days} business days: {load}"]
    parts.append(f"overlaps {', '.join(events)}" if events else "no team events")
    if holidays:
        parts.append(f"{holidays} company holiday{'s' if holidays > 1 else ''} not charged")
    return "; ".join(parts) + "."
