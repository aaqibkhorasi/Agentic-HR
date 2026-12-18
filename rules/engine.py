"""PTO rules engine: is a request allowed by the tenant's policy, and how many hours does it use?

Pure functions, no AWS calls. Every rule broken is reported, in a fixed order,
so the agent can explain them all at once. Messages state facts and numbers,
not handbook section ids: those belong to each tenant's handbook, and the agent
finds them with search_policy.

Rules (Acme handbook sections in brackets):
- hours: business days x hours per day; company holidays use no balance [1.2, 5.2]
- the time off starts after today; sick leave may start today [6.2, 3.3]
- notice for vacation and personal days [6.2]
- no vacation during probation [2.4]
- blackout windows by department and leave type [7.1]
- no overlap with the employee's own pending or approved requests [6.5]
- the available balance covers the hours [6.6]
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from rules.calendar import business_days, business_days_between
from rules.policy import LEAVE_TYPES, BlackoutWindow, Policy

_MONTHS: Final = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip
_NEEDS_NOTICE: Final = frozenset({"VACATION", "PERSONAL"})


@dataclass(frozen=True)
class Requester:
    start_date: date
    department: str


@dataclass(frozen=True)
class LeaveRequest:
    start: date
    end: date
    leave_type: str


@dataclass(frozen=True)
class Violation:
    code: str
    message: str


@dataclass(frozen=True)
class Decision:
    hours: int  # hours x 100
    violations: tuple[Violation, ...]

    @property
    def allowed(self) -> bool:
        return not self.violations


def check_request(
    policy: Policy,
    requester: Requester,
    request: LeaveRequest,
    available_hours: int,
    today: date,
    existing: Sequence[tuple[date, date]] = (),
) -> Decision:
    """Check a request against the policy.

    available_hours is hours x 100, not counting hours already held by pending
    requests. existing holds the start and end of the employee's own pending and
    approved requests.
    """
    if request.leave_type not in LEAVE_TYPES:
        return _refuse(
            "UNKNOWN_LEAVE_TYPE",
            f"{request.leave_type} is not a leave type; use one of {', '.join(LEAVE_TYPES)}",
        )
    if request.start > request.end:
        return _refuse("INVALID_DATES", "the start date is after the end date")

    days = business_days(request.start, request.end, policy.holidays)
    if not days:
        return _refuse(
            "NO_WORKING_DAYS", "every day in the request is a weekend day or company holiday"
        )
    hours = len(days) * policy.hours_per_day * 100

    violations = [
        v
        for v in (
            _starts_in_past(request, today) or _notice(policy, request, days, today),
            _probation(policy, requester, request, days),
            _blackout(policy, requester, request, days),
            _overlap(request, existing),
            _balance(hours, available_hours),
        )
        if v is not None
    ]
    return Decision(hours=hours, violations=tuple(violations))


def _refuse(code: str, message: str) -> Decision:
    return Decision(hours=0, violations=(Violation(code, message),))


def _starts_in_past(request: LeaveRequest, today: date) -> Violation | None:
    if request.leave_type == "SICK":
        if request.start < today:
            return Violation(
                "STARTS_IN_PAST", "sick leave cannot start before today; ask HR to record it"
            )
        return None
    if request.start <= today:
        return Violation(
            "STARTS_IN_PAST", "time off must be requested before it starts, so start after today"
        )
    return None


@dataclass(frozen=True)
class NoticeRequirement:
    """Notice a request gives and the policy's minimum for it, in one unit."""

    given: int
    minimum: int
    business_days: bool  # False: calendar days (long vacation); True: business days


def notice_requirement(
    policy: Policy, leave_type: str, start: date, request_days: int, today: date
) -> NoticeRequirement | None:
    """The notice given and required, or None when the leave type needs no notice.

    request_days is the number of business days in the request. Shared with the
    manager briefing so both state the same minimum.
    """
    if leave_type not in _NEEDS_NOTICE:
        return None
    notice = policy.notice
    if leave_type == "VACATION" and request_days >= notice.long_leave_min_days:
        return NoticeRequirement((start - today).days, notice.long_leave_days, False)
    return NoticeRequirement(
        business_days_between(today, start, policy.holidays),
        notice.short_leave_business_days,
        True,
    )


def _notice(
    policy: Policy, request: LeaveRequest, days: list[date], today: date
) -> Violation | None:
    need = notice_requirement(policy, request.leave_type, request.start, len(days), today)
    if need is None or need.given >= need.minimum:
        return None
    if need.business_days:
        return Violation(
            "NOTICE_TOO_SHORT",
            f"this request needs {need.minimum} business days' notice; it gives {need.given}",
        )
    return Violation(
        "NOTICE_TOO_SHORT",
        f"vacation of {policy.notice.long_leave_min_days} or more days needs "
        f"{need.minimum} days' notice; this request gives {need.given} days",
    )


def _probation(
    policy: Policy, requester: Requester, request: LeaveRequest, days: list[date]
) -> Violation | None:
    if request.leave_type != "VACATION":
        return None
    first_allowed = requester.start_date + timedelta(days=policy.probation_days)
    if days[0] < first_allowed:
        return Violation(
            "IN_PROBATION",
            f"vacation cannot be taken in the first {policy.probation_days} days of "
            f"employment; it can start from {first_allowed.isoformat()}",
        )
    return None


def _blackout(
    policy: Policy, requester: Requester, request: LeaveRequest, days: list[date]
) -> Violation | None:
    for window in policy.blackout_windows:
        if window.department != requester.department:
            continue
        if request.leave_type not in window.leave_types:
            continue
        if any(_in_window(day, window) for day in days):
            return Violation(
                "BLACKOUT",
                f"{window.department} cannot take {request.leave_type.lower()} leave from "
                f"{_month_day(window.start)} to {_month_day(window.end)} ({window.reason})",
            )
    return None


def _in_window(day: date, window: BlackoutWindow) -> bool:
    start, end, today = _md(window.start), _md(window.end), (day.month, day.day)
    if start <= end:
        return start <= today <= end
    return today >= start or today <= end  # the window crosses the new year


def _md(value: str) -> tuple[int, int]:
    month, day = value.split("-")
    return int(month), int(day)


def _month_day(value: str) -> str:
    month, day = _md(value)
    return f"{_MONTHS[month - 1]} {day}"


def _overlap(request: LeaveRequest, existing: Sequence[tuple[date, date]]) -> Violation | None:
    for start, end in sorted(existing):
        if request.start <= end and start <= request.end:
            return Violation(
                "OVERLAPS_REQUEST",
                f"these dates overlap your request for {start.isoformat()} to "
                f"{end.isoformat()}; cancel that one first to change dates",
            )
    return None


def _balance(hours: int, available_hours: int) -> Violation | None:
    if hours > available_hours:
        return Violation(
            "INSUFFICIENT_BALANCE",
            f"this request needs {_hours(hours)} hours; {_hours(available_hours)} hours "
            "are available",
        )
    return None


def _hours(value: int) -> str:
    whole, part = divmod(value, 100)
    return str(whole) if not part else f"{whole}.{part:02d}".rstrip("0")
