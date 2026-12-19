"""Nightly nudges: three checks over one tenant's data, decided in code.

Pure functions, no AWS calls and no model. The text is a fixed template and the facts
hold counts, dates and hours text only; a nudge never holds a person's name or id
other than its recipient, because it travels over SNS.

Inputs (plain dataclasses; the caller builds them from the table items):
- Employee(employee_id, manager_id): manager_id is None for the top approver.
- LeaveRequest(employee_id, approver_id, start, end, status, created_at, hours):
  created_at is the ISO UTC timestamp string as stored; hours is hours x 100.
- Balance(employee_id, leave_type, available, pending): hours x 100. available is already
  net of pending (submitting a request moves hours from available to pending), so pending
  is never subtracted again.

Checks (output sorted by topic, then recipient):
- COVERAGE, to a manager: on any business day (tenant holidays skipped) from tomorrow
  through the next 14 calendar days, at least the threshold of the manager's direct
  reports have APPROVED or PENDING leave. The threshold is policy.coverage_conflict_peers,
  else max(2, half the reports rounded up) as in the briefing. One nudge lists up to 3 dates.
- PTO_EXPIRING, to an employee: within 30 days of 31 December, vacation hours that will
  not carry over = available - carryover_cap_days x hours_per_day, when positive.
- APPROVAL_WAITING, to an approver: PENDING requests created more than 24 hours before
  `now`; the nudge gives the count and the oldest wait in whole days. A naive created_at is
  read as UTC; an unreadable one is skipped.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

from rules.calendar import business_days
from rules.policy import Policy
from tools.shared.hours import hours as hours_text
from tools.shared.requests import APPROVED, PENDING

COVERAGE: Final = "COVERAGE"
PTO_EXPIRING: Final = "PTO_EXPIRING"
APPROVAL_WAITING: Final = "APPROVAL_WAITING"
TOPICS: Final = (APPROVAL_WAITING, COVERAGE, PTO_EXPIRING)

COVERAGE_WINDOW_DAYS: Final = 14
MAX_DATES: Final = 3
EXPIRY_WINDOW_DAYS: Final = 30
WAIT_LIMIT: Final = timedelta(hours=24)
_COUNTED: Final = frozenset({APPROVED, PENDING})
_VACATION: Final = "VACATION"


@dataclass(frozen=True)
class Employee:
    employee_id: str
    manager_id: str | None


@dataclass(frozen=True)
class LeaveRequest:
    employee_id: str
    approver_id: str
    start: date
    end: date
    status: str
    created_at: str
    hours: int  # hours x 100


@dataclass(frozen=True)
class Balance:
    employee_id: str
    leave_type: str
    available: int  # hours x 100
    pending: int  # hours x 100


@dataclass(frozen=True)
class Nudge:
    recipient_id: str
    topic: str
    text: str
    facts: Mapping[str, str | int]


def coverage_threshold(policy: Policy, team_size: int) -> int:
    if policy.coverage_conflict_peers is not None:
        return policy.coverage_conflict_peers
    return max(2, -(-team_size // 2))


def find_nudges(
    now: datetime,
    policy: Policy,
    employees: Iterable[Employee],
    requests: Sequence[LeaveRequest],
    balances: Iterable[Balance],
) -> list[Nudge]:
    """All nudges for one tenant. `now` must be timezone aware; today is its UTC date."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    now = now.astimezone(UTC)
    today = now.date()
    nudges = [
        *_coverage(today, policy, list(employees), requests),
        *_expiring(today, policy, balances),
        *_waiting(now, requests),
    ]
    return sorted(nudges, key=lambda n: (n.topic, n.recipient_id))


def _coverage(
    today: date, policy: Policy, employees: list[Employee], requests: Sequence[LeaveRequest]
) -> list[Nudge]:
    reports: dict[str, set[str]] = defaultdict(set)
    for e in employees:
        if e.manager_id is not None:
            reports[e.manager_id].add(e.employee_id)
    first, last = today + timedelta(days=1), today + timedelta(days=COVERAGE_WINDOW_DAYS)
    days = business_days(first, last, policy.holidays)
    out: list[Nudge] = []
    for manager, team in reports.items():
        threshold = coverage_threshold(policy, len(team))
        off: dict[date, set[str]] = defaultdict(set)
        for r in requests:
            if r.status not in _COUNTED or r.employee_id not in team:
                continue
            for day in days:
                if r.start <= day <= r.end:
                    off[day].add(r.employee_id)
        hot = [(day, len(off[day])) for day in days if len(off.get(day, ())) >= threshold]
        if not hot:
            continue
        shown = hot[:MAX_DATES]
        listing = ", ".join(f"{d.isoformat()} ({n} off)" for d, n in shown)
        more = len(hot) - len(shown)
        text = (
            f"HR agent: {len(hot)} upcoming business day{'' if len(hot) == 1 else 's'} "
            f"in the next {COVERAGE_WINDOW_DAYS} days "
            f"{'has' if len(hot) == 1 else 'have'} {threshold} or more of your direct reports "
            f"on leave: {listing}"
            + (f", and {more} more." if more else ".")
            + " Check cover before approving more leave."
        )
        facts: dict[str, str | int] = {
            "conflict_days": len(hot),
            "threshold": threshold,
            "dates": ", ".join(d.isoformat() for d, _ in shown),
            "peak_off": max(n for _, n in hot),
        }
        out.append(Nudge(manager, COVERAGE, text, facts))
    return out


def _expiring(today: date, policy: Policy, balances: Iterable[Balance]) -> list[Nudge]:
    year_end = date(today.year, 12, 31)
    left = (year_end - today).days
    if left > EXPIRY_WINDOW_DAYS:
        return []
    cap = policy.carryover_cap_days * policy.hours_per_day * 100
    out: list[Nudge] = []
    for b in balances:
        if b.leave_type != _VACATION:
            continue
        lost = b.available - cap
        if lost <= 0:
            continue
        shown = hours_text(lost)
        text = (
            f"HR agent: {shown} hours of your vacation will not carry over and will be lost "
            f"after {year_end.isoformat()} ({left} day{'' if left == 1 else 's'} left). "
            f"Carryover is capped at {policy.carryover_cap_days} days. "
            "Consider booking time off."
        )
        facts: dict[str, str | int] = {
            "hours_lost": shown,
            "year_end": year_end.isoformat(),
            "days_left": left,
        }
        out.append(Nudge(b.employee_id, PTO_EXPIRING, text, facts))
    return out


def _created(value: str) -> datetime | None:
    """The stored timestamp as UTC; a naive one is taken as UTC, an unreadable one is None."""
    try:
        created = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return created.replace(tzinfo=UTC) if created.tzinfo is None else created


def _waiting(now: datetime, requests: Sequence[LeaveRequest]) -> list[Nudge]:
    waits: dict[str, list[timedelta]] = defaultdict(list)
    for r in requests:
        if r.status != PENDING:
            continue
        created = _created(r.created_at)
        if created is None:
            continue  # cannot be judged as waiting; one bad item must not stop the run
        wait = now - created
        if wait > WAIT_LIMIT:
            waits[r.approver_id].append(wait)
    out: list[Nudge] = []
    for approver, found in waits.items():
        count = len(found)
        oldest = max(found).days
        text = (
            f"HR agent: {count} leave request{'' if count == 1 else 's'} "
            f"{'has' if count == 1 else 'have'} been waiting for your decision for more than "
            f"24 hours. The oldest has waited {oldest} day{'' if oldest == 1 else 's'}."
        )
        out.append(
            Nudge(approver, APPROVAL_WAITING, text, {"waiting": count, "oldest_days": oldest})
        )
    return out
