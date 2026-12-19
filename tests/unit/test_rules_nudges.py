"""Nightly nudge checks: thresholds, windows, carryover math, privacy and order."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta

import pytest

from rules.nudges import (
    APPROVAL_WAITING,
    COVERAGE,
    PTO_EXPIRING,
    Balance,
    Employee,
    LeaveRequest,
    Nudge,
    find_nudges,
)
from rules.policy import Notice, Policy, VacationTier

POLICY = Policy(
    hours_per_day=8,
    vacation_tiers=(VacationTier(0, 15),),
    carryover_cap_days=5,
    probation_days=90,
    sick_days=10,
    personal_days=2,
    notice=Notice(3, 14, 2),
    blackout_windows=(),
    holidays=(date(2026, 12, 23),),
    coverage_conflict_peers=2,
)
NOW = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)  # a Monday
TEAM = [Employee("m1", None), Employee("a", "m1"), Employee("b", "m1"), Employee("c", "m1")]


def leave(emp: str, start: str, end: str, status: str = "APPROVED") -> LeaveRequest:
    return LeaveRequest(emp, "m1", date.fromisoformat(start), date.fromisoformat(end), status,
                        "2026-12-14T00:00:00.000+00:00", 800)  # fmt: skip


def run(
    requests: list[LeaveRequest] | None = None,
    balances: list[Balance] | None = None,
    policy: Policy = POLICY,
    now: datetime = NOW,
    employees: list[Employee] | None = None,
) -> list[Nudge]:
    return find_nudges(now, policy, employees or TEAM, requests or [], balances or [])


def topics(nudges: list[Nudge], topic: str) -> list[Nudge]:
    return [n for n in nudges if n.topic == topic]


# Coverage


def test_coverage_below_at_and_above_threshold() -> None:
    one = [leave("a", "2026-12-16", "2026-12-16")]
    assert not topics(run(one), COVERAGE)
    two = [*one, leave("b", "2026-12-16", "2026-12-16", "PENDING")]
    [n] = topics(run(two), COVERAGE)
    assert n.recipient_id == "m1"
    assert n.facts["conflict_days"] == 1 and n.facts["peak_off"] == 2
    assert n.facts["dates"] == "2026-12-16"
    three = [*two, leave("c", "2026-12-16", "2026-12-16")]
    assert topics(run(three), COVERAGE)[0].facts["peak_off"] == 3


def test_coverage_ignores_other_statuses_and_other_teams() -> None:
    reqs = [
        leave("a", "2026-12-16", "2026-12-16", "REJECTED"),
        leave("b", "2026-12-16", "2026-12-16", "CANCELLED"),
        leave("m1", "2026-12-16", "2026-12-16"),
    ]
    assert not topics(run(reqs), COVERAGE)


def test_same_person_twice_counts_once() -> None:
    reqs = [leave("a", "2026-12-16", "2026-12-16"), leave("a", "2026-12-16", "2026-12-17")]
    assert not topics(run(reqs), COVERAGE)


def test_coverage_skips_weekends_and_holidays() -> None:
    weekend = [leave("a", "2026-12-19", "2026-12-20"), leave("b", "2026-12-19", "2026-12-20")]
    assert not topics(run(weekend), COVERAGE)
    holiday = [leave("a", "2026-12-23", "2026-12-23"), leave("b", "2026-12-23", "2026-12-23")]
    assert not topics(run(holiday), COVERAGE)


def test_coverage_window_is_the_next_14_days() -> None:
    def hit(day: str) -> bool:
        return bool(topics(run([leave("a", day, day), leave("b", day, day)]), COVERAGE))

    assert hit("2026-12-15") and hit("2026-12-28")  # tomorrow and today + 14
    assert not hit("2026-12-14") and not hit("2026-12-29")


def test_coverage_lists_three_dates_and_counts_all() -> None:
    reqs = [leave(e, "2026-12-15", "2026-12-18") for e in ("a", "b")]
    [n] = topics(run(reqs), COVERAGE)
    assert n.facts["conflict_days"] == 4
    assert n.facts["dates"] == "2026-12-15, 2026-12-16, 2026-12-17"
    assert "and 1 more" in n.text


def test_coverage_default_threshold_is_half_the_team_rounded_up() -> None:
    policy = dataclasses.replace(POLICY, coverage_conflict_peers=None)
    team = [Employee("m1", None)] + [Employee(f"e{i}", "m1") for i in range(5)]
    day = "2026-12-16"
    two = [leave("e0", day, day), leave("e1", day, day)]
    assert not topics(run(two, policy=policy, employees=team), COVERAGE)  # needs 3 of 5
    three = [*two, leave("e2", day, day)]
    assert topics(run(three, policy=policy, employees=team), COVERAGE)
    pair = [leave("a", day, day), leave("b", day, day)]
    assert topics(run(pair, policy=policy), COVERAGE)  # team of 3: max(2, 2)


def test_tenant_threshold_overrides_default() -> None:
    policy = dataclasses.replace(POLICY, coverage_conflict_peers=3)
    two = [leave("a", "2026-12-16", "2026-12-16"), leave("b", "2026-12-16", "2026-12-16")]
    assert not topics(run(two, policy=policy), COVERAGE)


# PTO expiring


def bal(available: int, pending: int = 0, leave_type: str = "VACATION") -> Balance:
    return Balance("a", leave_type, available, pending)


def test_expiring_carryover_math_in_integers() -> None:
    now = datetime(2026, 12, 20, tzinfo=UTC)
    # cap = 5 x 8 = 40.00 hours; available is net of pending, so 100.50 - 40.00 = 60.50
    [n] = topics(run(balances=[bal(10050, 2025)], now=now), PTO_EXPIRING)
    assert n.recipient_id == "a"
    assert n.facts == {"hours_lost": "60.50", "year_end": "2026-12-31", "days_left": 11}
    assert "60.50 hours" in n.text


def test_expiring_at_and_below_cap_sends_nothing() -> None:
    now = datetime(2026, 12, 20, tzinfo=UTC)
    assert not run(balances=[bal(4000)], now=now)
    assert not run(balances=[bal(4000, 1000)], now=now)  # pending is not subtracted again
    assert topics(run(balances=[bal(4001)], now=now), PTO_EXPIRING)[0].facts["hours_lost"] == "0.01"


def test_expiring_window_edges() -> None:
    inside = datetime(2026, 12, 1, tzinfo=UTC)  # 30 days left
    outside = datetime(2026, 11, 30, tzinfo=UTC)  # 31 days left
    assert topics(run(balances=[bal(9000)], now=inside), PTO_EXPIRING)
    assert not topics(run(balances=[bal(9000)], now=outside), PTO_EXPIRING)
    last = datetime(2026, 12, 31, tzinfo=UTC)
    assert topics(run(balances=[bal(9000)], now=last), PTO_EXPIRING)[0].facts["days_left"] == 0


def test_expiring_only_counts_vacation() -> None:
    assert not run(balances=[bal(9000, leave_type="SICK")], now=datetime(2026, 12, 20, tzinfo=UTC))


# Approval waiting


def waiting(created: datetime, approver: str = "m1", status: str = "PENDING") -> LeaveRequest:
    return LeaveRequest("a", approver, date(2027, 1, 4), date(2027, 1, 4), status,
                        created.isoformat(timespec="milliseconds"), 800)  # fmt: skip


def test_waiting_more_than_24_hours_counts() -> None:
    assert not topics(run([waiting(NOW - timedelta(hours=23))]), APPROVAL_WAITING)
    assert not topics(run([waiting(NOW - timedelta(hours=24))]), APPROVAL_WAITING)
    [n] = topics(run([waiting(NOW - timedelta(hours=25))]), APPROVAL_WAITING)
    assert n.recipient_id == "m1"
    assert n.facts == {"waiting": 1, "oldest_days": 1}


def test_waiting_count_and_oldest_in_whole_days() -> None:
    reqs = [
        waiting(NOW - timedelta(hours=30)),
        waiting(NOW - timedelta(hours=80)),
        waiting(NOW - timedelta(hours=2)),
        waiting(NOW - timedelta(hours=90), status="APPROVED"),
    ]
    [n] = topics(run(reqs), APPROVAL_WAITING)
    assert n.facts == {"waiting": 2, "oldest_days": 3}
    assert "2 leave requests have been waiting" in n.text


def test_waiting_reads_z_timestamps() -> None:
    created = (NOW - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    r = dataclasses.replace(waiting(NOW), created_at=created)
    assert topics(run([r]), APPROVAL_WAITING)


# Whole output


def test_no_names_in_text_or_facts() -> None:
    names = [Employee("m1", None), Employee("alice", "m1"), Employee("bob", "m1")]
    reqs = [
        LeaveRequest(e, "m1", date(2026, 12, 16), date(2026, 12, 16), "PENDING",
                     (NOW - timedelta(hours=30)).isoformat(), 800)
        for e in ("alice", "bob")
    ]  # fmt: skip
    got = find_nudges(NOW, POLICY, names, reqs, [Balance("alice", "VACATION", 20000, 0)])
    assert {n.topic for n in got} == {COVERAGE, PTO_EXPIRING, APPROVAL_WAITING}
    for n in got:
        blob = (n.text + repr(dict(n.facts))).lower()
        assert "alice" not in blob and "bob" not in blob
        assert all(isinstance(v, str | int) for v in n.facts.values())
        assert not any(w in blob for w in ("claude", "anthropic", " ai "))


def test_output_is_sorted_by_topic_then_recipient() -> None:
    employees = [Employee("m1", None), Employee("m2", None), Employee("a", "m1"),
                 Employee("b", "m1"), Employee("c", "m2"), Employee("d", "m2")]  # fmt: skip
    day = date(2026, 12, 16)
    reqs = [LeaveRequest(e, "m2", day, day, "APPROVED", NOW.isoformat(), 800) for e in "abcd"]
    old = (NOW - timedelta(hours=48)).isoformat()
    reqs += [LeaveRequest("a", "m2", day, day, "PENDING", old, 800),
             LeaveRequest("a", "m1", day, day, "PENDING", old, 800)]  # fmt: skip
    balances = [Balance("b", "VACATION", 20000, 0), Balance("a", "VACATION", 20000, 0)]
    now = datetime(2026, 12, 14, 2, tzinfo=UTC)
    first = find_nudges(now, POLICY, employees, reqs, balances)
    again = find_nudges(now, POLICY, list(reversed(employees)), reqs[::-1], balances[::-1])
    assert first == again
    keys = [(n.topic, n.recipient_id) for n in first]
    assert keys == sorted(keys)
    assert [k for k in keys if k[0] == COVERAGE] == [(COVERAGE, "m1"), (COVERAGE, "m2")]


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError):
        find_nudges(datetime(2026, 12, 14), POLICY, TEAM, [], [])


def test_waiting_naive_timestamp_is_read_as_utc() -> None:
    naive = (NOW - timedelta(hours=30)).replace(tzinfo=None).isoformat()
    assert topics(run([dataclasses.replace(waiting(NOW), created_at=naive)]), APPROVAL_WAITING)
    fresh = (NOW - timedelta(hours=23)).replace(tzinfo=None).isoformat()
    assert not run([dataclasses.replace(waiting(NOW), created_at=fresh)])


@pytest.mark.parametrize("bad", ["", "not a date", "2026-13-45T00:00:00"])
def test_waiting_skips_an_unreadable_timestamp(bad: str) -> None:
    good = waiting(NOW - timedelta(hours=30))
    broken = dataclasses.replace(waiting(NOW), created_at=bad)
    [n] = topics(run([broken, good]), APPROVAL_WAITING)
    assert n.facts["waiting"] == 1
    # coverage does not use created_at, so a bad one still counts there
    day = date(2026, 12, 16)
    reqs = [dataclasses.replace(leave(e, "2026-12-16", "2026-12-16"), created_at=bad) for e in "ab"]
    assert day and topics(run(reqs), COVERAGE)


def test_coverage_counts_leave_already_running_on_its_in_window_days() -> None:
    reqs = [leave("a", "2026-12-10", "2026-12-15"), leave("b", "2026-12-14", "2026-12-15")]
    [n] = topics(run(reqs), COVERAGE)
    assert n.facts["dates"] == "2026-12-15" and n.facts["conflict_days"] == 1


def test_coverage_counts_only_inside_the_window_for_a_spanning_request() -> None:
    reqs = [leave("a", "2026-12-28", "2027-01-08"), leave("b", "2026-12-28", "2027-01-08")]
    [n] = topics(run(reqs), COVERAGE)
    assert n.facts["conflict_days"] == 1 and n.facts["dates"] == "2026-12-28"


def test_expiring_uses_the_tenant_hours_per_day() -> None:
    policy = dataclasses.replace(POLICY, hours_per_day=6)  # cap = 5 x 6 = 30.00 hours
    now = datetime(2026, 12, 20, tzinfo=UTC)
    [n] = topics(run(balances=[bal(4050, 300)], policy=policy, now=now), PTO_EXPIRING)
    assert n.facts["hours_lost"] == "10.50"
    assert not run(balances=[bal(3000)], policy=policy, now=now)


def test_singular_and_plural_wording() -> None:
    one = topics(run(balances=[bal(9000)], now=datetime(2026, 12, 30, tzinfo=UTC)), PTO_EXPIRING)
    assert "(1 day left)" in one[0].text
    zero = topics(run(balances=[bal(9000)], now=datetime(2026, 12, 31, tzinfo=UTC)), PTO_EXPIRING)
    assert "(0 days left)" in zero[0].text
    [w] = topics(run([waiting(NOW - timedelta(hours=30))]), APPROVAL_WAITING)
    assert "1 leave request has been waiting" in w.text and "oldest has waited 1 day." in w.text
    [w2] = topics(run([waiting(NOW - timedelta(hours=60))]), APPROVAL_WAITING)
    assert "oldest has waited 2 days." in w2.text
    [c] = topics(
        run([leave("a", "2026-12-16", "2026-12-16"), leave("b", "2026-12-16", "2026-12-16")]),
        COVERAGE,
    )
    assert "1 upcoming business day in" in c.text and " has 2 or more" in c.text
