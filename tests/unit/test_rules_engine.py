"""The PTO rules engine, checked against the Acme policy facts."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from rules.engine import Decision, LeaveRequest, Requester, check_request
from rules.policy import BlackoutWindow, Policy
from seed.model import load_seed

TODAY = date(2027, 3, 1)  # a Monday
ENGINEER = Requester(start_date=date(2020, 1, 6), department="Engineering")
SALES = Requester(start_date=date(2020, 1, 6), department="Sales")
PLENTY = 100_000  # hours x 100


@pytest.fixture(scope="module")
def policy() -> Policy:
    return load_seed("acme").tenant.policy


def check(
    policy: Policy,
    start: date,
    end: date,
    leave_type: str = "VACATION",
    *,
    requester: Requester = ENGINEER,
    available: int = PLENTY,
    today: date = TODAY,
) -> Decision:
    return check_request(policy, requester, LeaveRequest(start, end, leave_type), available, today)


def codes(decision: Decision) -> list[str]:
    return [v.code for v in decision.violations]


# --- hours -----------------------------------------------------------------


def test_a_week_of_vacation_uses_40_hours(policy: Policy) -> None:
    decision = check(policy, date(2027, 4, 5), date(2027, 4, 11))  # Monday to Sunday
    assert decision.allowed
    assert decision.violations == ()
    assert decision.hours == 4000


def test_holidays_are_not_taken_from_the_balance(policy: Policy) -> None:
    decision = check(policy, date(2027, 11, 22), date(2027, 11, 26))  # Thanksgiving week
    assert decision.hours == 2400


def test_a_request_with_no_business_days_is_refused(policy: Policy) -> None:
    decision = check(policy, date(2027, 4, 10), date(2027, 4, 11))  # weekend
    assert codes(decision) == ["NO_WORKING_DAYS"]
    assert decision.hours == 0
    assert not decision.allowed


def test_start_after_end_is_refused(policy: Policy) -> None:
    decision = check(policy, date(2027, 4, 9), date(2027, 4, 5))
    assert codes(decision) == ["INVALID_DATES"]
    assert decision.hours == 0


def test_unknown_leave_type_is_refused(policy: Policy) -> None:
    decision = check(policy, date(2027, 4, 5), date(2027, 4, 9), "PARENTAL")
    assert codes(decision) == ["UNKNOWN_LEAVE_TYPE"]
    assert decision.hours == 0


# --- notice ----------------------------------------------------------------


def test_long_vacation_with_exactly_14_days_notice_passes(policy: Policy) -> None:
    start = TODAY + timedelta(days=14)  # Monday
    assert check(policy, start, start + timedelta(days=2)).allowed


def test_long_vacation_with_13_days_notice_fails(policy: Policy) -> None:
    tuesday = TODAY + timedelta(days=1)
    start = TODAY + timedelta(days=14)  # Monday, 13 days after Tuesday
    decision = check(policy, start, start + timedelta(days=2), today=tuesday)
    assert codes(decision) == ["NOTICE_TOO_SHORT"]
    message = decision.violations[0].message
    assert "14 days" in message
    assert "13 days" in message


def test_three_business_days_count_as_long_leave(policy: Policy) -> None:
    # Thursday to Monday is 3 business days: needs 14 days' notice.
    decision = check(policy, date(2027, 3, 11), date(2027, 3, 15))
    assert codes(decision) == ["NOTICE_TOO_SHORT"]


def test_short_vacation_with_2_business_days_notice_passes(policy: Policy) -> None:
    assert check(policy, date(2027, 3, 4), date(2027, 3, 5)).allowed  # Thu-Fri: Tue, Wed


def test_short_vacation_with_1_business_day_notice_fails(policy: Policy) -> None:
    decision = check(policy, date(2027, 3, 3), date(2027, 3, 3))  # Wednesday: Tue only
    assert codes(decision) == ["NOTICE_TOO_SHORT"]
    assert "2 business days" in decision.violations[0].message


def test_weekend_days_are_not_notice(policy: Policy) -> None:
    friday = date(2027, 3, 5)
    decision = check(policy, date(2027, 3, 9), date(2027, 3, 9), "PERSONAL", today=friday)
    assert codes(decision) == ["NOTICE_TOO_SHORT"]  # only Monday in between


def test_personal_days_need_short_notice(policy: Policy) -> None:
    assert check(policy, date(2027, 3, 4), date(2027, 3, 4), "PERSONAL").allowed
    assert codes(check(policy, date(2027, 3, 2), date(2027, 3, 2), "PERSONAL")) == [
        "NOTICE_TOO_SHORT"
    ]


def test_sick_leave_needs_no_notice(policy: Policy) -> None:
    assert check(policy, TODAY, TODAY + timedelta(days=4), "SICK").allowed


# --- starts in the past ----------------------------------------------------


def test_vacation_starting_today_is_too_late(policy: Policy) -> None:
    decision = check(policy, TODAY, TODAY)
    assert codes(decision) == ["STARTS_IN_PAST"]


def test_sick_leave_before_today_is_refused(policy: Policy) -> None:
    decision = check(policy, TODAY - timedelta(days=1), TODAY, "SICK")
    assert codes(decision) == ["STARTS_IN_PAST"]


# --- probation -------------------------------------------------------------


def test_vacation_in_the_first_90_days_is_refused(policy: Policy) -> None:
    new_hire = Requester(start_date=date(2027, 1, 4), department="Engineering")
    day_90 = new_hire.start_date + timedelta(days=89)  # 2027-04-03, a Saturday
    decision = check(
        policy, day_90 - timedelta(days=1), day_90 - timedelta(days=1), requester=new_hire
    )
    assert codes(decision) == ["IN_PROBATION"]
    assert "2027-04-04" in decision.violations[0].message


def test_vacation_after_probation_passes(policy: Policy) -> None:
    new_hire = Requester(start_date=date(2026, 12, 7), department="Engineering")
    first_free_day = new_hire.start_date + timedelta(days=90)  # 2027-03-07, Sunday
    monday = first_free_day + timedelta(days=1)
    assert check(policy, monday, monday, requester=new_hire).allowed
    # A request that starts the day before probation ends still breaks the rule.
    friday = first_free_day - timedelta(days=2)
    assert codes(check(policy, friday, monday, requester=new_hire)) == ["IN_PROBATION"]


def test_probation_boundary_on_business_days(policy: Policy) -> None:
    new_hire = Requester(start_date=date(2026, 12, 2), department="Engineering")  # Wednesday
    last_day = new_hire.start_date + timedelta(days=89)  # day 90: Monday 2027-03-01
    early = date(2027, 2, 1)
    assert codes(check(policy, last_day, last_day, requester=new_hire, today=early)) == [
        "IN_PROBATION"
    ]
    next_day = last_day + timedelta(days=1)  # Tuesday
    assert check(policy, next_day, next_day, requester=new_hire, today=early).allowed


def test_sick_and_personal_leave_are_allowed_in_probation(policy: Policy) -> None:
    new_hire = Requester(start_date=date(2027, 2, 15), department="Engineering")
    assert check(policy, TODAY, TODAY, "SICK", requester=new_hire).allowed
    assert check(policy, date(2027, 3, 4), date(2027, 3, 4), "PERSONAL", requester=new_hire).allowed


# --- blackout --------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (date(2027, 12, 13), date(2027, 12, 15)),  # touches the first day
        (date(2027, 12, 30), date(2028, 1, 4)),  # runs past the end
        (date(2027, 12, 20), date(2027, 12, 22)),  # inside
        (date(2028, 12, 18), date(2028, 12, 18)),  # next year too
    ],
)
def test_sales_vacation_in_the_year_end_blackout_is_refused(
    policy: Policy, start: date, end: date
) -> None:
    decision = check(policy, start, end, requester=SALES)
    assert codes(decision) == ["BLACKOUT"]
    assert "year-end close" in decision.violations[0].message
    assert "December 15 to December 31" in decision.violations[0].message


def test_sales_vacation_outside_the_blackout_passes(policy: Policy) -> None:
    assert check(policy, date(2027, 12, 6), date(2027, 12, 10), requester=SALES).allowed
    assert check(policy, date(2028, 1, 4), date(2028, 1, 7), requester=SALES).allowed


def test_blackout_ignores_weekend_days_that_use_no_balance(policy: Policy) -> None:
    # Friday Dec 14 to Sunday Dec 16 2029: the two days inside the window are a weekend.
    assert check(policy, date(2029, 12, 14), date(2029, 12, 16), requester=SALES).allowed


def test_sales_sick_leave_in_the_blackout_passes(policy: Policy) -> None:
    december = date(2027, 12, 16)
    assert check(policy, december, december, "SICK", requester=SALES, today=december).allowed


def test_sales_personal_day_in_the_blackout_is_refused(policy: Policy) -> None:
    assert codes(
        check(policy, date(2027, 12, 16), date(2027, 12, 16), "PERSONAL", requester=SALES)
    ) == ["BLACKOUT"]


def test_other_departments_are_not_blacked_out(policy: Policy) -> None:
    assert check(policy, date(2027, 12, 20), date(2027, 12, 22)).allowed


def test_window_that_crosses_the_new_year(policy: Policy) -> None:
    window = BlackoutWindow("Engineering", "12-20", "01-10", ("VACATION",), "code freeze")
    frozen = replace(policy, blackout_windows=(window,))
    assert codes(check(frozen, date(2028, 1, 6), date(2028, 1, 7))) == ["BLACKOUT"]
    assert codes(check(frozen, date(2027, 12, 20), date(2027, 12, 20))) == ["BLACKOUT"]
    assert check(frozen, date(2028, 1, 11), date(2028, 1, 12)).allowed
    assert check(frozen, date(2027, 12, 17), date(2027, 12, 17)).allowed


# --- balance ---------------------------------------------------------------


def test_exactly_enough_balance_passes(policy: Policy) -> None:
    assert check(policy, date(2027, 4, 5), date(2027, 4, 9), available=4000).allowed


def test_one_hour_short_fails(policy: Policy) -> None:
    decision = check(policy, date(2027, 4, 5), date(2027, 4, 9), available=3900)
    assert codes(decision) == ["INSUFFICIENT_BALANCE"]
    assert decision.hours == 4000
    message = decision.violations[0].message
    assert "40 hours" in message
    assert "39 hours" in message


def test_hours_in_messages_keep_fractions(policy: Policy) -> None:
    decision = check(policy, date(2027, 4, 5), date(2027, 4, 5), available=750)
    assert "7.5 hours" in decision.violations[0].message


# --- several rules ---------------------------------------------------------


def test_every_broken_rule_is_reported_in_order(policy: Policy) -> None:
    new_hire = Requester(start_date=date(2027, 2, 1), department="Sales")
    decision = check(
        policy,
        date(2027, 3, 3),
        date(2027, 3, 5),  # 3 days, 2 days' notice, in probation
        requester=new_hire,
        available=800,
    )
    assert codes(decision) == ["NOTICE_TOO_SHORT", "IN_PROBATION", "INSUFFICIENT_BALANCE"]


def test_a_request_in_the_past_does_not_also_report_notice(policy: Policy) -> None:
    decision = check(policy, TODAY - timedelta(days=7), TODAY - timedelta(days=3))
    assert codes(decision) == ["STARTS_IN_PAST"]


def test_every_acme_employee_can_be_checked(policy: Policy) -> None:
    seed = load_seed("acme")
    for e in seed.employees:
        requester = Requester(start_date=e.start_date, department=e.department)
        decision = check_request(
            policy,
            requester,
            LeaveRequest(date(2027, 6, 14), date(2027, 6, 18), "SICK"),
            e.balances["SICK"],
            TODAY,
        )
        assert decision.hours == 3200  # Juneteenth (Friday) is a holiday


# --- overlap with the employee's own requests ------------------------------


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (date(2027, 4, 7), date(2027, 4, 7)),  # inside
        (date(2027, 4, 1), date(2027, 4, 5)),  # ends on its first day
        (date(2027, 4, 9), date(2027, 4, 14)),  # starts on its last day
        (date(2027, 4, 1), date(2027, 4, 20)),  # covers it
    ],
)
def test_overlapping_an_existing_request_is_refused(policy: Policy, start: date, end: date) -> None:
    existing = [(date(2027, 4, 5), date(2027, 4, 9))]
    decision = check_request(
        policy, ENGINEER, LeaveRequest(start, end, "VACATION"), PLENTY, TODAY, existing
    )
    assert codes(decision) == ["OVERLAPS_REQUEST"]
    assert "2027-04-05 to 2027-04-09" in decision.violations[0].message


def test_adjacent_requests_do_not_overlap(policy: Policy) -> None:
    existing = [(date(2027, 4, 5), date(2027, 4, 9))]
    for start, end in [
        (date(2027, 4, 12), date(2027, 4, 13)),
        (date(2027, 4, 1), date(2027, 4, 2)),
    ]:
        decision = check_request(
            policy, ENGINEER, LeaveRequest(start, end, "VACATION"), PLENTY, TODAY, existing
        )
        assert decision.allowed


def test_overlap_comes_before_balance(policy: Policy) -> None:
    existing = [(date(2027, 4, 5), date(2027, 4, 9))]
    decision = check_request(
        policy,
        ENGINEER,
        LeaveRequest(date(2027, 4, 8), date(2027, 4, 8), "SICK"),
        0,
        TODAY,
        existing,
    )
    assert codes(decision) == ["OVERLAPS_REQUEST", "INSUFFICIENT_BALANCE"]
