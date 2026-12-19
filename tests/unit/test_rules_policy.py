"""Policy facts: reading them from tenant.json or a DynamoDB item, and writing them back."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from rules.policy import (
    BlackoutWindow,
    Notice,
    Policy,
    PolicyError,
    VacationTier,
    policy_from_dict,
    policy_to_dict,
)

RAW: dict[str, Any] = {
    "hours_per_day": 8,
    "vacation_tiers": [
        {"min_years": 0, "days": 15},
        {"min_years": 3, "days": 20},
    ],
    "carryover_cap_days": 5,
    "probation_days": 90,
    "sick_days": 10,
    "personal_days": 2,
    "notice": {"long_leave_min_days": 3, "long_leave_days": 14, "short_leave_business_days": 2},
    "blackout_windows": [
        {
            "department": "Sales",
            "start": "12-15",
            "end": "12-31",
            "leave_types": ["VACATION", "PERSONAL"],
            "reason": "year-end close",
        }
    ],
    "holidays": ["2027-01-01", "2027-11-25"],
    "protected_leave_types": ["SICK", "PERSONAL"],
}


def test_reads_policy_facts() -> None:
    assert policy_from_dict(RAW) == Policy(
        hours_per_day=8,
        vacation_tiers=(VacationTier(0, 15), VacationTier(3, 20)),
        carryover_cap_days=5,
        probation_days=90,
        sick_days=10,
        personal_days=2,
        notice=Notice(3, 14, 2),
        blackout_windows=(
            BlackoutWindow("Sales", "12-15", "12-31", ("VACATION", "PERSONAL"), "year-end close"),
        ),
        holidays=(date(2027, 1, 1), date(2027, 11, 25)),
        protected_leave_types=("SICK", "PERSONAL"),
    )


def test_round_trips() -> None:
    assert policy_to_dict(policy_from_dict(RAW)) == RAW


def test_reads_dynamodb_numbers_as_integers() -> None:
    item = {
        **RAW,
        "hours_per_day": Decimal(8),
        "probation_days": Decimal(90),
        "vacation_tiers": [{"min_years": Decimal(0), "days": Decimal(15)}],
        "notice": {k: Decimal(v) for k, v in RAW["notice"].items()},
    }
    policy = policy_from_dict(item)
    assert type(policy.hours_per_day) is int
    assert type(policy.probation_days) is int
    assert type(policy.vacation_tiers[0].days) is int
    assert type(policy.notice.long_leave_days) is int


def test_holidays_are_optional() -> None:
    raw = {k: v for k, v in RAW.items() if k != "holidays"}
    assert policy_from_dict(raw).holidays == ()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"hours_per_day": Decimal("7.5")}, "hours_per_day must be a whole number"),
        ({"hours_per_day": 0}, "hours_per_day must be positive"),
        ({"probation_days": -1}, "probation_days must not be negative"),
        ({"vacation_tiers": []}, "vacation_tiers must start at 0 years"),
        ({"holidays": ["2027-13-01"]}, "holiday 2027-13-01 is not a date"),
        ({"blackout_windows": [{**RAW["blackout_windows"][0], "start": "13-01"}]}, "13-01"),
        (
            {"blackout_windows": [{**RAW["blackout_windows"][0], "leave_types": ["NAP"]}]},
            "unknown leave type NAP",
        ),
    ],
)
def test_rejects_bad_facts(change: dict[str, Any], message: str) -> None:
    with pytest.raises(PolicyError, match=message):
        policy_from_dict({**RAW, **change})


def test_rejects_missing_fact() -> None:
    raw = {k: v for k, v in RAW.items() if k != "notice"}
    with pytest.raises(PolicyError, match="notice"):
        policy_from_dict(raw)


def test_vacation_days_by_tenure() -> None:
    policy = policy_from_dict(RAW)
    assert policy.vacation_days(0) == 15
    assert policy.vacation_days(2) == 15
    assert policy.vacation_days(3) == 20
    assert policy.vacation_days(30) == 20


def test_protected_leave_types_default_to_sick() -> None:
    raw = {k: v for k, v in RAW.items() if k != "protected_leave_types"}
    policy = policy_from_dict(raw)
    assert policy.protected_leave_types == ("SICK",)
    assert policy_to_dict(policy)["protected_leave_types"] == ["SICK"]


def test_protected_leave_types_may_be_empty() -> None:
    assert policy_from_dict({**RAW, "protected_leave_types": []}).protected_leave_types == ()


@pytest.mark.parametrize("bad", [["NAP"], "SICK", {"SICK": 1}, [1]])
def test_protected_leave_types_are_validated(bad: Any) -> None:
    with pytest.raises(PolicyError, match="protected_leave_types"):
        policy_from_dict({**RAW, "protected_leave_types": bad})


def test_coverage_conflict_peers_is_optional_and_round_trips() -> None:
    assert policy_from_dict(RAW).coverage_conflict_peers is None
    assert "coverage_conflict_peers" not in policy_to_dict(policy_from_dict(RAW))
    policy = policy_from_dict({**RAW, "coverage_conflict_peers": Decimal(3)})
    assert policy.coverage_conflict_peers == 3
    assert policy_to_dict(policy)["coverage_conflict_peers"] == 3
    assert policy_from_dict(policy_to_dict(policy)) == policy


@pytest.mark.parametrize("bad", [0, -1, 1.5, "2", True])
def test_coverage_conflict_peers_must_be_a_positive_whole_number(bad: Any) -> None:
    with pytest.raises(PolicyError, match="coverage_conflict_peers"):
        policy_from_dict({**RAW, "coverage_conflict_peers": bad})
