"""A tenant's policy facts: the numbers the rules engine applies.

The facts are data (tenant.json, then the tenant's META item in DynamoDB); the
rules that use them are code in rules.engine. A test checks that the same
numbers appear in the tenant's handbook.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final

LEAVE_TYPES: Final = ("VACATION", "SICK", "PERSONAL")
DEFAULT_PROTECTED: Final = ("SICK",)
_MONTH_DAY: Final = re.compile(r"(\d{2})-(\d{2})")


class PolicyError(ValueError):
    """Policy facts are missing or malformed."""


@dataclass(frozen=True)
class VacationTier:
    min_years: int
    days: int


@dataclass(frozen=True)
class Notice:
    long_leave_min_days: int
    long_leave_days: int
    short_leave_business_days: int


@dataclass(frozen=True)
class BlackoutWindow:
    department: str
    start: str  # MM-DD
    end: str  # MM-DD
    leave_types: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class Policy:
    hours_per_day: int
    vacation_tiers: tuple[VacationTier, ...]
    carryover_cap_days: int
    probation_days: int
    sick_days: int
    personal_days: int
    notice: Notice
    blackout_windows: tuple[BlackoutWindow, ...]
    holidays: tuple[date, ...] = ()
    # Leave types a manager only confirms per policy; a tenant is protected unless it says so.
    protected_leave_types: tuple[str, ...] = DEFAULT_PROTECTED
    # Direct reports off on one day that make the nightly coverage nudge; None = derived rule.
    coverage_conflict_peers: int | None = None

    def vacation_days(self, years: int) -> int:
        eligible = [t for t in self.vacation_tiers if years >= t.min_years]
        return max(eligible, key=lambda t: t.min_years).days


def policy_from_dict(raw: Mapping[str, Any]) -> Policy:
    """Policy facts from tenant.json or a DynamoDB item (numbers may be Decimal)."""
    try:
        notice = raw["notice"]
        policy = Policy(
            hours_per_day=_positive(raw, "hours_per_day"),
            vacation_tiers=tuple(
                VacationTier(_count(t, "min_years"), _count(t, "days"))
                for t in raw["vacation_tiers"]
            ),
            carryover_cap_days=_count(raw, "carryover_cap_days"),
            probation_days=_count(raw, "probation_days"),
            sick_days=_count(raw, "sick_days"),
            personal_days=_count(raw, "personal_days"),
            notice=Notice(
                long_leave_min_days=_positive(notice, "long_leave_min_days"),
                long_leave_days=_count(notice, "long_leave_days"),
                short_leave_business_days=_count(notice, "short_leave_business_days"),
            ),
            blackout_windows=tuple(_window(w) for w in raw["blackout_windows"]),
            holidays=tuple(_holiday(h) for h in raw.get("holidays", ())),
            protected_leave_types=_protected(raw.get("protected_leave_types")),
            coverage_conflict_peers=(
                None
                if raw.get("coverage_conflict_peers") is None
                else _positive(raw, "coverage_conflict_peers")
            ),
        )
    except KeyError as exc:
        raise PolicyError(f"policy fact {exc.args[0]} is missing") from exc
    if not any(t.min_years == 0 for t in policy.vacation_tiers):
        raise PolicyError("vacation_tiers must start at 0 years")
    return policy


def policy_to_dict(policy: Policy) -> dict[str, Any]:
    """The JSON / DynamoDB form of the policy facts."""
    out: dict[str, Any] = {
        "hours_per_day": policy.hours_per_day,
        "vacation_tiers": [
            {"min_years": t.min_years, "days": t.days} for t in policy.vacation_tiers
        ],
        "carryover_cap_days": policy.carryover_cap_days,
        "probation_days": policy.probation_days,
        "sick_days": policy.sick_days,
        "personal_days": policy.personal_days,
        "notice": {
            "long_leave_min_days": policy.notice.long_leave_min_days,
            "long_leave_days": policy.notice.long_leave_days,
            "short_leave_business_days": policy.notice.short_leave_business_days,
        },
        "blackout_windows": [
            {
                "department": w.department,
                "start": w.start,
                "end": w.end,
                "leave_types": list(w.leave_types),
                "reason": w.reason,
            }
            for w in policy.blackout_windows
        ],
        "holidays": [h.isoformat() for h in policy.holidays],
        "protected_leave_types": list(policy.protected_leave_types),
    }
    if policy.coverage_conflict_peers is not None:
        out["coverage_conflict_peers"] = policy.coverage_conflict_peers
    return out


def _whole(raw: Mapping[str, Any], name: str) -> int:
    value = raw[name]
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise PolicyError(f"{name} must be a whole number")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise PolicyError(f"{name} must be a whole number")
        return int(value)
    return value


def _count(raw: Mapping[str, Any], name: str) -> int:
    value = _whole(raw, name)
    if value < 0:
        raise PolicyError(f"{name} must not be negative")
    return value


def _positive(raw: Mapping[str, Any], name: str) -> int:
    value = _whole(raw, name)
    if value <= 0:
        raise PolicyError(f"{name} must be positive")
    return value


def _month_day(value: str) -> str:
    match = _MONTH_DAY.fullmatch(value)
    try:
        if match is None:
            raise ValueError
        # 2028 is a leap year, so Feb 29 is accepted.
        date(2028, int(match[1]), int(match[2]))
    except ValueError:
        raise PolicyError(f"blackout date {value} is not MM-DD") from None
    return value


def _window(raw: Mapping[str, Any]) -> BlackoutWindow:
    leave_types = tuple(raw["leave_types"])
    for leave_type in leave_types:
        if leave_type not in LEAVE_TYPES:
            raise PolicyError(f"blackout window has unknown leave type {leave_type}")
    return BlackoutWindow(
        department=raw["department"],
        start=_month_day(raw["start"]),
        end=_month_day(raw["end"]),
        leave_types=leave_types,
        reason=raw["reason"],
    )


def _holiday(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise PolicyError(f"holiday {value} is not a date") from None


def _protected(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_PROTECTED
    if isinstance(raw, str | bytes | Mapping) or not isinstance(raw, Sequence):
        raise PolicyError("protected_leave_types must be a list")
    for leave_type in raw:
        if leave_type not in LEAVE_TYPES:
            raise PolicyError(f"protected_leave_types has unknown leave type {leave_type}")
    return tuple(raw)
