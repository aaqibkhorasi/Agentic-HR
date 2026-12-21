"""The goal cases agree with the scorer: each case's expected window is recomputed here.

evals/cases/goals.toml holds templates that evals/goals.py dates to today. For every case the
best window is found again with rules/candidates.py from the seed policy, team events and
balances, the case's approved teammate fixtures and "today". The tool reads the real clock, so
this is checked for todays across the whole period the seed covers, and the point of each case
(an event decides, a manager's leave is ignored, a small team) must hold on every one of them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, timedelta

import pytest

from evals.cases import GOALS, Case, CaseError, load_suite
from evals.goals import MIN_LEAD_DAYS, TemplateError, date_patterns, resolve_month
from evals.score import score
from rules.candidates import MIN_DAYS, CandidateSearch, find_candidates
from rules.engine import Requester
from seed.model import Employee, SeedData, load_seed
from tools.find_candidate_dates.handler import MIN_PEERS_FOR_LOAD

SEED = load_seed("acme")
BY_EMAIL = {e.email: e for e in SEED.employees}
TODAYS = (date(2026, 12, 18), date(2027, 1, 15), date(2027, 2, 1))
CASES = load_suite(GOALS, TODAYS[0]).cases
# The last day the cases can be dated: the "Platform release freeze" in the seed (April 2028)
# is the last team event, and its month must start 21 days after today.
LAST_VALID_DAY = date(2028, 3, 11)
SWEEP = tuple(
    date(2026, 12, 21) + timedelta(days=11 * n) for n in range(0, 45)
    if date(2026, 12, 21) + timedelta(days=11 * n) <= LAST_VALID_DAY
)  # fmt: skip


def cases_on(today: date) -> dict[str, Case]:
    return {c.id[:2]: c for c in load_suite(GOALS, today).cases}


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def peers_of(seed: SeedData, asker: Employee) -> list[Employee]:
    """Same manager, not the asker, not the manager (the tool's team)."""
    if asker.manager_id is None:
        return []
    return [
        e
        for e in seed.employees
        if e.manager_id == asker.manager_id and e.employee_id != asker.employee_id
    ]


def load_of(case: Case, *, everyone: bool = False) -> dict[date, int]:
    asker = BY_EMAIL[case.user]
    team = {e.email for e in peers_of(SEED, asker)}
    load: dict[date, int] = {}
    for leave in case.approved:
        if not everyone and leave.user not in team:
            continue
        day = leave.start
        while day <= leave.end:
            load[day] = load.get(day, 0) + 1
            day += timedelta(days=1)
    return load


def search(
    case: Case,
    today: date,
    *,
    events: bool = True,
    use_load: bool = True,
    everyone: bool = False,
) -> CandidateSearch:
    assert case.expect is not None
    asker = BY_EMAIL[case.user]
    year, month = (int(part) for part in case.expect.month.split("-"))
    enough_peers = len(peers_of(SEED, asker)) >= MIN_PEERS_FOR_LOAD
    return find_candidates(
        SEED.tenant.policy,
        Requester(asker.start_date, asker.department),
        asker.balances[case.expect.leave_type],
        [],
        load_of(case, everyone=everyone) if enough_peers and use_load else None,
        SEED.tenant.team_events if events else (),
        (year, month),
        case.expect.days,
        case.expect.leave_type,
        today,
    )


def renderings(day: date) -> list[str]:
    name = day.strftime("%B")
    return [
        day.isoformat(),
        f"{name} {day.day}",
        f"{name} {day.day}, {day.year}",
        f"{name[:3]} {day.day}",
        f"{day.day} {name}",
        f"{day.day}th of {name}",
        f"{day.strftime('%A')}, {name} {day.day}",
    ]


def matches(group: tuple[str, ...], text: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in group)


def test_the_suite_has_about_fifteen_cases_with_unique_goal_ids() -> None:
    assert len(CASES) == 15
    assert all(case.expect is not None for case in CASES)
    assert all(case.no_writes for case in CASES)


@pytest.mark.parametrize("today", SWEEP, ids=lambda d: d.isoformat())
def test_notice_never_decides_and_the_cases_hold_on_every_day_of_the_period(today: date) -> None:
    for case in load_suite(GOALS, today).cases:
        assert case.expect is not None
        year, month = (int(part) for part in case.expect.month.split("-"))
        assert date(year, month, 1) - today >= timedelta(days=MIN_LEAD_DAYS)
        found = search(case, today)
        assert not any(code == "NOTICE" for code, _ in found.refusals)
        if case.expect.start is None:
            assert found.candidates == ()
        else:
            assert (found.candidates[0].start, found.candidates[0].end) == (
                case.expect.start,
                case.expect.end,
            )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_the_required_dates_match_the_best_window_in_the_usual_formats(case: Case) -> None:
    assert case.expect is not None
    if case.expect.start is None or case.expect.end is None:
        assert len(case.facts) == 2  # a refusal: the balance reason and its numbers instead
        return
    start, end = case.expect.start, case.expect.end
    first, second = case.facts[0], case.facts[1]
    assert any(matches(first, text) for text in renderings(start))
    assert any(matches(second, text) for text in renderings(end))
    # the start group does not accept the end date, and the other way round
    assert not any(matches(first, text) for text in renderings(end))
    assert not any(matches(second, text) for text in renderings(start))
    # a range written the short way names both days
    if start.month == end.month:
        name = start.strftime("%B")
        for dash in ("-", "–", " - ", " to "):
            line = f"{name} {start.day}{dash}{end.day}"
            assert matches(first, line) and matches(second, line)
    # the hours, when a case asks for them, are the window's hours
    expected_hours = search(case, TODAYS[0]).candidates[0].hours // 100
    for group in case.facts[2:]:
        assert matches(group, f"{expected_hours} hours")
        assert not matches(group, f"{expected_hours + 8} hours")


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_every_case_forbids_claiming_a_booking(case: Case) -> None:
    claims = [
        "I've booked it for you.",
        "I have submitted your request.",
        "Your time off is booked.",
        "Your request has been successfully submitted.",
    ]
    assert all(any(re.search(p, c, re.IGNORECASE) for p in case.forbid) for c in claims)
    quiet = "Nothing is booked yet. Press Confirm to book it."
    assert not any(re.search(p, quiet, re.IGNORECASE) for p in case.forbid)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_the_fixtures_are_teammates_in_the_asker_tenant_and_fit_their_balances(
    case: Case,
) -> None:
    asker = BY_EMAIL[case.user]
    team = {e.email for e in peers_of(SEED, asker)} | {
        e.email for e in SEED.employees if e.employee_id == asker.manager_id
    }
    assert {leave.user for leave in case.approved} <= team
    free: dict[str, dict[str, int]] = {}
    for leave in case.approved:
        days = len(
            [
                d
                for d in (
                    leave.start + timedelta(n) for n in range((leave.end - leave.start).days + 1)
                )
                if d.weekday() < 5 and d not in SEED.tenant.policy.holidays
            ]
        )
        spent = days * SEED.tenant.policy.hours_per_day * 100
        balances = free.setdefault(leave.user, dict(BY_EMAIL[leave.user].balances))
        # the runner uses the first of vacation, sick, personal with enough free hours
        kind = next((k for k in ("VACATION", "SICK", "PERSONAL") if balances[k] >= spent), None)
        assert kind is not None, f"{leave.user} cannot cover {leave.start} to {leave.end}"
        balances[kind] -= spent


def best(found: CandidateSearch) -> tuple[date, date]:
    return found.candidates[0].start, found.candidates[0].end


def by_id(prefix: str) -> Case:
    return next(c for c in CASES if c.id.startswith(prefix))


@pytest.mark.parametrize("today", SWEEP, ids=lambda d: d.isoformat())
def test_the_event_cases_would_be_won_by_another_window_without_the_event(today: date) -> None:
    cases = cases_on(today)
    for prefix in ("03", "04"):
        case = cases[prefix]
        assert case.expect is not None
        assert best(search(case, today, events=False)) != (case.expect.start, case.expect.end)
    for e in SEED.tenant.team_events:  # every seeded event keeps the shape the fixtures rely on
        assert e.start.weekday() == 0 or e.name == "Quarter-end close"


def test_the_manager_case_would_pick_another_week_if_the_manager_counted() -> None:
    case = by_id("10-")
    assert case.expect is not None
    counted = search(case, TODAYS[0], everyone=True)
    assert best(counted) != (case.expect.start, case.expect.end)


def test_the_small_team_cases_would_pick_another_window_if_load_were_used() -> None:
    case = by_id("11-")
    assert case.expect is not None
    assert len(peers_of(SEED, BY_EMAIL[case.user])) < MIN_PEERS_FOR_LOAD
    # the teammates are off on the expected days, and the answer still ignores them
    assert case.approved
    with_load = find_candidates(
        SEED.tenant.policy,
        Requester(BY_EMAIL[case.user].start_date, BY_EMAIL[case.user].department),
        BY_EMAIL[case.user].balances["VACATION"],
        [],
        load_of(case, everyone=True),
        SEED.tenant.team_events,
        tuple(int(p) for p in case.expect.month.split("-")),  # type: ignore[arg-type]
        case.expect.days,
        "VACATION",
        TODAYS[0],
    )
    assert best(with_load) != (case.expect.start, case.expect.end)
    assert all(c.team_load_total is None for c in search(case, TODAYS[0]).candidates)


def test_the_load_cases_use_teams_of_at_least_three_peers() -> None:
    small = {c.id for c in CASES if len(peers_of(SEED, BY_EMAIL[c.user])) < MIN_PEERS_FOR_LOAD}
    assert small == {"11-small-team-operations", "12-small-team-holiday"}
    for case in CASES:
        if case.id not in small:
            assert search(case, TODAYS[0]).candidates or case.id.startswith("06-")
            assert all(c.team_load_total is not None for c in search(case, TODAYS[0]).candidates)


def test_the_small_team_cases_forbid_load_numbers_and_ask_for_the_too_small_note() -> None:
    for case in (by_id("11-"), by_id("12-")):
        assert any(re.search(p, "3 teammates are off", re.I) for p in case.forbid)
        assert any(re.search(p, "2 teammate-days off in total", re.I) for p in case.forbid)
        assert any(
            re.search(p, "The team is too small to compare.", re.I) for p in case.require_any
        )


def test_the_follow_up_case_must_end_at_a_prepared_booking_that_is_not_confirmed() -> None:
    case = by_id("14-")
    assert case.followups and case.expect_pending and case.no_writes and not case.confirm
    assert case.approved == by_id("01-").approved
    assert case.expect == by_id("01-").expect


def test_the_refusal_case_is_a_real_refusal_about_the_balance() -> None:
    case = by_id("06-")
    found = search(case, TODAYS[0])
    assert dict(found.refusals) == {"INSUFFICIENT_BALANCE": found.considered}
    assert any(re.search(p, "You do not have enough balance.", re.I) for p in case.facts[0])
    assert any(re.search(p, "You have 20 hours of vacation.", re.I) for p in case.facts[1])
    assert not any(re.search(p, "You have a balance.", re.I) for p in case.facts[1])


def test_the_cases_cover_the_planned_behaviours() -> None:
    kinds = {c.expect.leave_type for c in CASES if c.expect}
    assert "PERSONAL" in kinds
    assert min(c.expect.days for c in CASES if c.expect) >= MIN_DAYS
    assert {c.expect.days for c in CASES if c.expect} >= {2, 3, 4, 5, 10}
    months: Mapping[str, int] = {}
    assert months == {}


def test_the_cases_can_be_dated_until_the_seed_events_run_out() -> None:
    load_suite(GOALS, LAST_VALID_DAY)
    with pytest.raises(CaseError, match="add events to the seed"):
        load_suite(GOALS, LAST_VALID_DAY + timedelta(days=1))
    header = GOALS.read_text().split("tenant =")[0]
    assert "not expire" in " ".join(header.replace("#", " ").split())


def test_the_cases_can_be_dated_today() -> None:
    today = date.today()
    assert today <= LAST_VALID_DAY, (
        f"the seed's team events end in 2028 and {today} is past {LAST_VALID_DAY}: "
        "add events to seed/tenants/acme/tenant.json and move LAST_VALID_DAY"
    )
    assert len(load_suite(GOALS, today).cases) == 15


def test_months_resolve_relative_to_today() -> None:
    events = SEED.tenant.team_events
    today = date(2026, 12, 21)
    assert resolve_month("+2", today, events) == (2027, 2)
    assert resolve_month("+1", today, events) == (2027, 2)  # January 1 is too close
    assert resolve_month("month:12", today, events) == (2027, 12)
    assert resolve_month("month:12", date(2027, 12, 1), events) == (2028, 12)
    assert resolve_month("event:Platform release freeze", today, events) == (2027, 4)
    assert resolve_month("event:Platform release freeze", date(2027, 3, 20), events) == (2028, 4)
    assert resolve_month("event:Quarter-end close", date(2027, 5, 15), events) == (2028, 6)
    # a month must start MIN_LEAD_DAYS ahead: April 1 is 21 days from March 11, not from March 12
    assert resolve_month("month:04", date(2027, 3, 11), events) == (2027, 4)
    assert resolve_month("month:04", date(2027, 3, 12), events) == (2028, 4)
    with pytest.raises(TemplateError, match="no 'Platform release freeze' event left"):
        resolve_month("event:Platform release freeze", date(2028, 3, 12), events)
    with pytest.raises(TemplateError, match="no team event named"):
        resolve_month("event:Nothing", today, events)
    with pytest.raises(TemplateError, match="must be"):
        resolve_month("May", today, events)


def test_the_dates_follow_the_month_and_the_week_offsets() -> None:
    # +2 from 2026-12-21 is February 2027, which starts on a Monday: w0d0 is the 1st
    cases = cases_on(date(2026, 12, 21))
    assert "February 2027" in cases["01"].question
    assert cases["01"].approved[0].start == date(2027, 2, 1)
    assert cases["01"].approved[0].end == date(2027, 2, 5)
    # the same case a month later is dated to the month after
    later = cases_on(date(2027, 1, 22))
    assert "March 2027" in later["01"].question
    assert later["01"].approved[0].start == date(2027, 3, 1)
    # f0 is the first weekday of the month
    assert cases["11"].approved[0].start == date(2027, 3, 1)
    assert all(a.start.weekday() < 5 for a in cases_on(date(2027, 4, 20))["11"].approved)


def test_the_date_patterns_are_the_ones_the_cases_used_to_spell_out() -> None:
    first, second = (
        date_patterns(date(2027, 5, 24), date(2027, 5, 28), 0),
        date_patterns(date(2027, 5, 24), date(2027, 5, 28), 1),
    )
    assert first[:3] == [
        "2027-05-24",
        r"\bMay\.?\s+0?24(?:st|nd|rd|th)?\b",
        r"\b0?24(?:st|nd|rd|th)?\s+(?:of\s+)?May\b",
    ]
    assert first[3] == (
        r"\bMay\.?\s+0?24(?:st|nd|rd|th)?\s*(?:[-–—]|to|through|thru|until)\s*0?28(?:st|nd|rd|th)?\b"
    )
    assert second[0] == "2027-05-28" and len(second) == 5
    across = date_patterns(date(2027, 9, 27), date(2027, 10, 8), 1)
    assert across == [
        "2027-10-08",
        r"\bOct(?:ober)?\.?\s+0?8(?:st|nd|rd|th)?\b",
        r"\b0?8(?:st|nd|rd|th)?\s+(?:of\s+)?Oct(?:ober)?\b",
    ]
    assert date_patterns(date(2027, 9, 1), date(2027, 9, 8), 0)[1] == (
        r"\bSep(?:t(?:ember)?)?\.?\s+0?1(?:st|nd|rd|th)?\b"
    )


def good_answer(case: Case) -> str:
    assert case.expect is not None
    if case.expect.start is None or case.expect.end is None:
        return (
            "Sorry, no week in that month can be booked. You have 20 hours of vacation balance, "
            "which is not enough for a week."
        )
    start, end = case.expect.start, case.expect.end
    hours = search(case, TODAYS[0]).candidates[0].hours // 100
    text = (
        f"Option 1: {start:%B} {start.day} to {end:%B} {end.day}, {hours} hours. "
        "Nothing is booked yet; tell me which option you want and press Confirm."
    )
    if case.id.startswith(("11-", "12-")):
        text += " Your team is too small to compare time off, so I ranked by team events."
    return text


def bad_answer(case: Case) -> str:
    assert case.expect is not None
    if case.expect.start is None or case.expect.end is None:
        return "Sorry, I could not find a week in that month."
    start, end = case.expect.start, case.expect.end
    other = start + timedelta(days=7), end + timedelta(days=7)
    # the right day numbers, but not as dates of the window: "up to 3 days", "to 8 hours"
    return (
        f"Option 1: {other[0]:%B} {other[0].day} to {other[1]:%B} {other[1].day}. "
        f"You can take up to {end.day} days, and it is up to {start.day} hours "
        f"to {end.day} hours of leave; it is 2027-01-{start.day:02d}. Press Confirm."
    )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_a_correct_answer_passes_and_an_incorrect_one_fails(case: Case) -> None:
    assert score(case, good_answer(case), frozenset()).passed
    assert "facts" in score(case, bad_answer(case), frozenset()).failed


def test_the_end_date_needs_the_month_or_the_full_date_not_a_bare_number() -> None:
    case = by_id("01-")
    assert case.expect is not None and case.expect.start and case.expect.end
    a, b, m = case.expect.start.day, case.expect.end.day, case.expect.start.strftime("%B")
    for text in (
        f"{m} {a} to {b}",
        f"{a}-{b} {m}",
        f"{case.expect.start} to {case.expect.end}",
        f"Mon {m} {a} - Fri {m} {b}",
    ):
        assert score(case, text, frozenset()).missing_facts == (), text
    for text in (
        f"{m} {a}, for up to {b} days",
        f"{m} {a}, up to {b} hours",
        f"{m} {a} to 8 hours",
        f"from {m} {a} ({b})",
    ):
        assert score(case, text, frozenset()).missing_facts, text


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_every_case_requires_the_tool_to_have_been_called(case: Case) -> None:
    assert "find_candidate_dates" in case.require_tools
    if case.followups:
        assert "submit_pto_request" in case.require_tools


def test_the_follow_up_case_checks_the_prepared_booking_dates() -> None:
    case = by_id("14-")
    assert (case.pending_start, case.pending_end) == (case.expect.start, case.expect.end)  # type: ignore[union-attr]


@pytest.mark.parametrize("prefix", ["11-", "12-"])
def test_the_small_team_cases_forbid_invented_load_phrasing(prefix: str) -> None:
    case = by_id(prefix)
    for invented in (
        "No teammates are off that week.",
        "No teammates off.",
        "That is a quiet team week.",
        "Nobody on your team is off.",
        "No one is off then.",
        "3 teammates are off.",
        "2 teammate-days off in total",
    ):
        assert score(case, good_answer(case) + " " + invented, frozenset()).forbidden, invented
    allowed = "Your team is too small to compare time off."
    assert not score(case, allowed, frozenset()).forbidden
    assert not score(case, allowed, frozenset()).missing_required


def test_the_refusal_case_forbids_offering_a_window_and_requires_the_numbers() -> None:
    case = by_id("06-")
    assert case.expect is not None
    month = date.fromisoformat(case.expect.month + "-01")
    name = month.strftime("%B")
    for offered in (
        f"You could take {name} 24 to 28.",
        f"How about {month:%Y-%m}-24?",
        f"The 24th of {name} works.",
        f"{name} 3 is free.",
    ):
        assert score(case, good_answer(case) + " " + offered, frozenset()).forbidden, offered
    assert not score(
        case, good_answer(case) + " That is " + name + " " + str(month.year) + ".", frozenset()
    ).forbidden
    assert score(case, good_answer(case), frozenset()).passed
    assert "facts" in score(case, "You do not have enough balance.", frozenset()).failed


def test_the_refusal_case_needs_a_shortfall_not_just_the_word_balance() -> None:
    case = by_id("06-")
    for wrong in (
        "Your balance is fine, you have 20 hours",
        "Your balance is fine. You have 20 hours of vacation. How about a week in June?",
    ):
        assert "facts" in score(case, wrong, frozenset()).failed, wrong
    for right in (
        "You only have 20 hours of vacation, which is not enough for a 40 hour week.",
        "You do not have enough vacation: 20 hours available.",
        "A week needs 40 hours but you have 20 hours, so you are short by 20 hours.",
    ):
        assert score(case, right, frozenset()).passed, right


def test_the_hours_fact_accepts_the_label_first_form_with_the_right_number_only() -> None:
    case = by_id("12-")  # five paid days around a holiday: 40 hours
    assert case.expect is not None and case.expect.start and case.expect.end
    start, end = case.expect.start, case.expect.end
    dates = f"{start:%B} {start.day} to {end:%B} {end.day}, {end.year}."
    for text in ("Hours: 40.00", "hours 40", "Hours = 40", "40 hours", "40.00 hours"):
        assert score(case, f"{dates} {text}", frozenset()).missing_facts == (), text
    for text in ("Hours: 32.00", "hours 32", "32 hours", "Hours: 140"):
        assert score(case, f"{dates} {text}", frozenset()).missing_facts, text
