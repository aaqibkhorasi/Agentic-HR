"""Ranking candidate windows: every window offered must pass the rules engine."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest

from rules.candidates import Candidate, CandidateSearch, find_candidates
from rules.engine import LeaveRequest, Requester, check_request
from rules.events import EventError, TeamEvent, events_from_list, events_to_list
from rules.policy import BlackoutWindow, Policy
from seed.model import load_seed

TODAY = date(2027, 3, 1)
ENGINEER = Requester(start_date=date(2020, 1, 6), department="Engineering")
PLENTY = 100_000


@pytest.fixture(scope="module")
def policy() -> Policy:
    return load_seed("acme").tenant.policy


def search(
    policy: Policy,
    month: tuple[int, int] = (2027, 5),
    days: int = 5,
    *,
    load: dict[date, int] | None = None,
    events: tuple[TeamEvent, ...] = (),
    available: int = PLENTY,
    existing: tuple[tuple[date, date], ...] = (),
    requester: Requester = ENGINEER,
    leave_type: str = "VACATION",
    today: date = TODAY,
    top: int = 2,
) -> CandidateSearch:
    return find_candidates(
        policy, requester, available, existing, load or {}, events, month, days, leave_type,
        today, top,
    )  # fmt: skip


def week_load(start: date, count: int, days: int = 5) -> dict[date, int]:
    return {start + timedelta(days=i): count for i in range(days)}


def test_every_candidate_passes_the_rules_engine(policy: Policy) -> None:
    for month in [(2027, 4), (2027, 5), (2027, 11), (2027, 12)]:
        for days in (1, 3, 5, 10):
            for requester in (ENGINEER, replace(ENGINEER, department="Sales")):
                result = search(policy, month, days, requester=requester, top=100)
                assert result.considered > 0
                assert len(result.candidates) == result.allowed
                for c in result.candidates:
                    decision = check_request(
                        policy,
                        requester,
                        LeaveRequest(c.start, c.end, "VACATION"),
                        PLENTY,
                        TODAY,
                    )
                    assert decision.allowed
                    assert decision.hours == c.hours


def test_ranked_by_score_then_earlier_start(policy: Policy) -> None:
    result = search(policy, (2027, 4), load=week_load(date(2027, 4, 5), 3), top=100)
    keys = [(c.score, c.start) for c in result.candidates]
    assert keys == sorted(keys)
    first_week = next(c for c in result.candidates if c.start == date(2027, 4, 5))
    assert first_week.score == 150
    assert result.candidates[0].score == 0
    assert result.candidates[0].start == date(2027, 4, 12)  # the first window clear of load


def test_zero_load_ties_go_to_the_earliest_start(policy: Policy) -> None:
    result = search(policy, (2027, 4))
    assert [c.start for c in result.candidates] == [date(2027, 4, 1), date(2027, 4, 2)]
    assert all(c.score == 0 for c in result.candidates)


def test_default_returns_two_and_counts_everything(policy: Policy) -> None:
    result = search(policy, (2027, 4))
    assert len(result.candidates) == 2
    assert result.considered == result.allowed == 22  # April 2027 has 22 business days
    assert result.refusals == ()


def test_score_uses_load_per_business_day(policy: Policy) -> None:
    load = {date(2027, 4, 6): 2, date(2027, 4, 7): 1}
    result = search(policy, (2027, 4), 3, load=load, top=100)
    c = next(c for c in result.candidates if c.start == date(2027, 4, 5))
    assert (c.team_load_total, c.team_load_max, c.score) == (3, 2, 30)
    assert "3 teammate-days" in c.reason and "at most 2" in c.reason


def test_load_on_weekends_is_ignored(policy: Policy) -> None:
    # Apr 8, 9, 12, 13, 14: the window spans Saturday Apr 10, which carries load.
    load = {date(2027, 4, 10): 5, date(2027, 4, 11): 5}
    c = next(
        c for c in search(policy, (2027, 4), 5, load=load, top=100).candidates
        if c.start == date(2027, 4, 8)
    )  # fmt: skip
    assert (c.end, c.business_days) == (date(2027, 4, 14), 5)
    assert c.team_load_total == 0 and c.team_load_max == 0


def test_load_on_a_holiday_is_ignored(policy: Policy) -> None:
    # May 27, 28, Jun 1, 2, 3: the window spans Memorial Day (May 31), which carries load.
    load = {date(2027, 5, 31): 4, date(2027, 5, 29): 3}
    c = next(
        c for c in search(policy, (2027, 5), 5, load=load, top=100).candidates
        if c.start == date(2027, 5, 27)
    )  # fmt: skip
    assert c.holidays == (date(2027, 5, 31),)
    assert c.team_load_total == 0 and c.team_load_max == 0


def test_load_on_business_days_in_the_window_is_summed(policy: Policy) -> None:
    load = {date(2027, 4, 8): 1, date(2027, 4, 9): 2, date(2027, 4, 10): 9, date(2027, 4, 13): 3}
    c = next(
        c for c in search(policy, (2027, 4), 5, load=load, top=100).candidates
        if c.start == date(2027, 4, 8)
    )  # fmt: skip
    assert (c.team_load_total, c.team_load_max) == (6, 3)


def test_window_may_end_in_the_next_month_and_skips_holidays(policy: Policy) -> None:
    result = search(policy, (2027, 5), 5, top=100)
    c = next(c for c in result.candidates if c.start == date(2027, 5, 27))
    assert c.end == date(2027, 6, 3)  # May 31 is a holiday
    assert c.holidays == (date(2027, 5, 31),)
    assert c.business_days == 5
    assert c.hours == 4000  # five business days: the holiday is skipped, not counted
    assert "holiday" in c.reason
    assert all(c.start != date(2027, 5, 31) for c in result.candidates)
    assert all(c.start.month == 5 for c in result.candidates)


def test_holiday_inside_window_costs_no_hours(policy: Policy) -> None:
    result = search(policy, (2027, 11), 4, top=100)
    c = next(c for c in result.candidates if c.start == date(2027, 11, 22))
    assert c.holidays == (date(2027, 11, 25), date(2027, 11, 26))
    assert c.end == date(2027, 11, 29)
    assert c.hours == 3200


def test_blackout_windows_are_excluded(policy: Policy) -> None:
    sales = replace(ENGINEER, department="Sales")
    result = search(policy, (2027, 12), 3, requester=sales, top=100)
    assert result.candidates
    assert all(c.end < date(2027, 12, 15) for c in result.candidates)
    assert result.allowed < result.considered
    custom = replace(
        policy,
        blackout_windows=(BlackoutWindow("Engineering", "04-01", "04-30", ("VACATION",), "x"),),
    )
    blocked = search(custom, (2027, 4), 3)
    assert blocked.candidates == ()
    assert blocked.refusals == (("BLACKOUT", blocked.considered),)


def test_notice_excludes_early_windows(policy: Policy) -> None:
    # Five days of vacation needs 14 days' notice from March 1: April 5 is allowed, March 15 not.
    result = search(policy, (2027, 3), 5, top=100)
    assert min(c.start for c in result.candidates) == date(2027, 3, 15)
    assert result.allowed < result.considered


def test_balance_excludes_long_windows(policy: Policy) -> None:
    short = search(policy, (2027, 4), 5, available=2000)
    assert short.candidates == () and short.allowed == 0
    assert short.refusals == (("INSUFFICIENT_BALANCE", short.considered),)
    assert short.needed_hours == 4000  # five business days at 8 hours, against 20 available
    assert search(policy, (2027, 4), 2, available=2000).needed_hours is None
    assert search(policy, (2027, 4), 2, available=2000).allowed == 22


def test_overlap_with_own_requests_excluded(policy: Policy) -> None:
    mine = ((date(2027, 4, 12), date(2027, 4, 16)),)
    result = search(policy, (2027, 4), 5, existing=mine, top=100)
    for c in result.candidates:
        assert c.end < mine[0][0] or c.start > mine[0][1]
    assert result.allowed < result.considered


def test_none_allowed_gives_a_sorted_refusal_summary(policy: Policy) -> None:
    # Everything in this month is inside the probation period and short of balance.
    new = Requester(start_date=date(2027, 2, 1), department="Engineering")
    result = search(policy, (2027, 4), 5, requester=new, available=0)
    assert result.candidates == () and result.allowed == 0
    codes = dict(result.refusals)
    assert codes["IN_PROBATION"] == codes["INSUFFICIENT_BALANCE"] == result.considered
    assert list(result.refusals) == sorted(result.refusals, key=lambda i: (-i[1], i[0]))
    assert result.needed_hours is None  # probation blocks every window too


def test_needed_hours_comes_only_from_windows_refused_for_balance_alone(policy: Policy) -> None:
    # A window holding a company holiday still costs five business days: exactly 40 hours.
    holiday_month = search(policy, (2027, 5), 5, available=0)
    assert holiday_month.needed_hours == 4000
    # Part of April is blacked out, part is not: the open windows set the cost.
    partial = replace(
        policy,
        blackout_windows=(BlackoutWindow("Engineering", "04-12", "04-30", ("VACATION",), "x"),),
    )
    result = search(partial, (2027, 4), 3, available=0)
    assert dict(result.refusals)["BLACKOUT"] > 0
    assert result.needed_hours == 2400
    # Every April window is blacked out as well as short: more hours would not make any
    # window bookable, so there is no shortfall to report.
    custom = replace(
        policy,
        blackout_windows=(BlackoutWindow("Engineering", "04-01", "04-30", ("VACATION",), "x"),),
    )
    blocked = search(custom, (2027, 4), 3, available=0)
    assert dict(blocked.refusals)["INSUFFICIENT_BALANCE"] == blocked.considered
    assert blocked.needed_hours is None
    assert search(custom, (2027, 4), 3).needed_hours is None


def test_past_month_is_all_refused(policy: Policy) -> None:
    result = search(policy, (2027, 2), 2, today=date(2027, 3, 1))
    assert result.allowed == 0
    assert result.refusals[0][0] == "STARTS_IN_PAST"


def test_team_event_adds_a_penalty_and_names_the_event(policy: Policy) -> None:
    event = TeamEvent("Launch week", date(2027, 4, 1), date(2027, 4, 2))
    result = search(policy, (2027, 4), 3, events=(event,), top=100)
    first = next(c for c in result.candidates if c.start == date(2027, 4, 1))
    assert first.events == ("Launch week",)
    assert first.score == 2 * 25
    assert "Launch week" in first.reason
    assert result.candidates[0].start == date(2027, 4, 5)  # Apr 5 is the first clean start
    clean = next(c for c in result.candidates if c.start == date(2027, 4, 5))
    assert clean.events == () and clean.score == 0


def test_event_and_load_combine(policy: Policy) -> None:
    event = TeamEvent("Quarter close", date(2027, 4, 5), date(2027, 4, 5))
    load = {date(2027, 4, 5): 2}
    c = search(policy, (2027, 4), 1, load=load, events=(event,), top=100).candidates
    monday = next(x for x in c if x.start == date(2027, 4, 5))
    assert monday.score == 2 * 10 + 25


def test_event_department_filter(policy: Policy) -> None:
    sales_only = TeamEvent("Sales kickoff", date(2027, 4, 1), date(2027, 4, 30), ("Sales",))
    eng = search(policy, (2027, 4), 3, events=(sales_only,))
    assert all(c.events == () and c.score == 0 for c in eng.candidates)
    sales = search(
        policy,
        (2027, 4),
        3,
        events=(sales_only,),
        requester=replace(ENGINEER, department="Sales"),
        top=100,
    )
    assert all(c.events == ("Sales kickoff",) for c in sales.candidates)
    inside = [c for c in sales.candidates if c.end.month == 4]
    assert inside and all(c.score == 75 for c in inside)
    everyone = TeamEvent("All hands", date(2027, 4, 1), date(2027, 4, 1))
    one_day = search(policy, (2027, 4), 1, events=(everyone,), top=100).candidates
    assert [c.score for c in one_day[:2]] == [0, 0]
    assert one_day[-1].start == date(2027, 4, 1) and one_day[-1].score == 25


@pytest.mark.parametrize("days", [0, 11, -1])
def test_days_out_of_bounds(policy: Policy, days: int) -> None:
    with pytest.raises(ValueError, match="days must be"):
        search(policy, days=days)


def test_days_bounds_are_inclusive(policy: Policy) -> None:
    assert search(policy, (2027, 4), 1).candidates[0].business_days == 1
    assert search(policy, (2027, 4), 10).candidates[0].business_days == 10


def test_bad_month(policy: Policy) -> None:
    with pytest.raises(ValueError):
        search(policy, (2027, 13))


def test_deterministic_and_inputs_untouched(policy: Policy) -> None:
    load = week_load(date(2027, 4, 12), 2)
    before = dict(load)
    a = search(policy, (2027, 4), 5, load=load, top=100)
    b = search(policy, (2027, 4), 5, load=load, top=100)
    assert a == b
    assert load == before


def test_integers_only(policy: Policy) -> None:
    event = TeamEvent("Launch", date(2027, 5, 10), date(2027, 5, 12))
    result = search(policy, (2027, 5), 5, load=week_load(date(2027, 5, 3), 1), events=(event,))
    assert isinstance(result.considered, int) and isinstance(result.allowed, int)
    for c in result.candidates:
        for value in (c.business_days, c.hours, c.team_load_total, c.team_load_max, c.score):
            assert type(value) is int


def test_reason_has_only_counts_and_event_names(policy: Policy) -> None:
    events = (TeamEvent("Launch", date(2027, 4, 7), date(2027, 4, 7)),)
    load = {date(2027, 4, 6): 2, date(2027, 4, 7): 1}
    result = search(policy, (2027, 4), 3, load=load, events=events, top=100)
    c: Candidate = next(c for c in result.candidates if c.start == date(2027, 4, 5))
    assert c.reason == (
        "3 business days: 3 teammate-days off in total, at most 2 on one day; overlaps Launch."
    )
    quiet = search(policy, (2027, 4), 3).candidates[0]
    assert quiet.reason == "3 business days: no teammates are off; no team events."


# --- team events parsing ---------------------------------------------------


def test_events_parse_and_round_trip() -> None:
    raw: list[dict[str, Any]] = [
        {"name": "Launch", "start": "2027-04-01", "end": "2027-04-02"},
        {"name": "Audit", "start": "2027-05-01", "end": "2027-05-01", "departments": ["Sales"]},
    ]
    events = events_from_list(raw)
    assert events[0].departments == () and events[1].departments == ("Sales",)
    assert events_to_list(events) == raw


def test_events_are_optional() -> None:
    assert events_from_list(None) == ()
    assert events_from_list([]) == ()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("nope", "must be a list"),
        (["x"], "must be an object"),
        ([{"start": "2027-04-01", "end": "2027-04-02"}], "needs a name"),
        ([{"name": " ", "start": "2027-04-01", "end": "2027-04-02"}], "needs a name"),
        ([{"name": "A", "start": "2027-04-01"}], "end None is not a date"),
        ([{"name": "A", "start": "April", "end": "2027-04-02"}], "is not a date"),
        ([{"name": "A", "start": "2027-04-03", "end": "2027-04-02"}], "starts after"),
        (
            [{"name": "A", "start": "2027-04-01", "end": "2027-04-02", "departments": "Sales"}],
            "departments must be a list",
        ),
        (
            [{"name": "A", "start": "2027-04-01", "end": "2027-04-02", "departments": [1]}],
            "departments must be names",
        ),
    ],
)
def test_events_reject_bad_entries(raw: Any, message: str) -> None:
    with pytest.raises(EventError, match=message):
        events_from_list(raw)
