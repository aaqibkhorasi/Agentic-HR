"""Manager briefing: facts against hand-computed fixtures, flag thresholds, protected leave."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest

from rules.briefing import (
    PROTECTED_LABEL,
    Briefing,
    BriefingFacts,
    PeerLeave,
    build_briefing,
    flag_texts,
    validate_summary,
)
from rules.engine import LeaveRequest, Requester, check_request
from rules.events import TeamEvent
from rules.policy import PolicyError, policy_from_dict

RAW: dict[str, Any] = {
    "hours_per_day": 8,
    "vacation_tiers": [{"min_years": 0, "days": 15}],
    "carryover_cap_days": 5,
    "probation_days": 90,
    "sick_days": 10,
    "personal_days": 2,
    "notice": {"long_leave_min_days": 3, "long_leave_days": 14, "short_leave_business_days": 2},
    "blackout_windows": [],
    "holidays": ["2027-02-15"],
}
POLICY = policy_from_dict(RAW)
TODAY = date(2026, 12, 18)  # a Friday
FEB1 = date(2027, 2, 1)  # a Monday


def build(**overrides: Any) -> Briefing:
    args: dict[str, Any] = {
        "leave_type": "VACATION",
        "start": FEB1,
        "end": date(2027, 2, 5),
        "hours": 4000,
        "department": "Engineering",
        "available_hours": 10000,
        "pending_hours": 800,
        "peers": [],
        "team_size": 5,
        "events": [],
        "today": TODAY,
    }
    args.update(overrides)
    policy = args.pop("policy", POLICY)
    return build_briefing(policy, **args)


def facts_of(**overrides: Any) -> BriefingFacts:
    facts = build(**overrides).facts
    assert facts is not None
    return facts


def peer(peer_id: str, start: date, end: date, status: str = "APPROVED") -> PeerLeave:
    return PeerLeave(peer_id, start, end, status)


def flag_codes(**overrides: Any) -> list[str]:
    return [f.code for f in build(**overrides).flags]


# --- facts ---------------------------------------------------------------


def test_team_overlap_counts() -> None:
    # Feb 1 p5 | Feb 2 p1 | Feb 3 p1 and p2 | Feb 4 p2 | Feb 5 nobody
    peers = [
        peer("p1", date(2027, 2, 2), date(2027, 2, 3)),
        peer("p2", date(2027, 2, 3), date(2027, 2, 4), "PENDING"),
        peer("p3", date(2027, 2, 1), date(2027, 2, 5), "REJECTED"),
        peer("p4", date(2027, 2, 6), date(2027, 2, 7)),  # a weekend
        peer("p5", date(2027, 1, 25), date(2027, 2, 1)),
    ]
    facts = facts_of(peers=peers)
    assert (facts.peers_off_max, facts.days_with_peers_off, facts.team_size) == (2, 4, 5)
    assert facts.business_days == 5


def test_same_peer_with_two_requests_on_a_day_counts_once() -> None:
    peers = [
        peer("p1", date(2027, 2, 1), date(2027, 2, 2)),
        peer("p1", date(2027, 2, 2), date(2027, 2, 3), "PENDING"),
    ]
    assert facts_of(peers=peers).peers_off_max == 1


@pytest.mark.parametrize("status", ["CANCELLED", "REJECTED", "DENIED"])
def test_other_statuses_are_not_counted(status: str) -> None:
    facts = facts_of(peers=[peer("p1", FEB1, FEB1, status)])
    assert (facts.peers_off_max, facts.days_with_peers_off) == (0, 0)


def test_weekends_and_holidays_are_not_counted() -> None:
    # Feb 15 2027 is a company holiday in the policy; Feb 13-14 is a weekend.
    peers = [peer("p1", date(2027, 2, 13), date(2027, 2, 15))]
    facts = facts_of(start=date(2027, 2, 12), end=date(2027, 2, 16), peers=peers)
    assert facts.business_days == 2  # Fri Feb 12 and Tue Feb 16
    assert (facts.peers_off_max, facts.days_with_peers_off) == (0, 0)


def test_balance_after_is_available_minus_pending_minus_request() -> None:
    facts = facts_of(available_hours=10000, pending_hours=800, hours=4000)
    assert facts.balance_after == 5200
    assert facts.to_dict()["balance_after"] == "52.00"


def test_balance_after_can_be_negative() -> None:
    facts = facts_of(available_hours=1000, pending_hours=0, hours=4000)
    assert facts.to_dict()["balance_after"] == "-30.00"


def test_long_vacation_notice_is_calendar_days() -> None:
    notice = facts_of().notice  # Dec 18 to Feb 1 is 45 days; the minimum is 14
    assert notice is not None
    assert (notice.given, notice.minimum, notice.unit) == (45, 14, "days")


def test_short_leave_notice_is_business_days() -> None:
    # Dec 21, 22 and 23 sit between Fri Dec 18 and Thu Dec 24; the minimum is 2.
    facts = facts_of(
        leave_type="PERSONAL", start=date(2026, 12, 24), end=date(2026, 12, 24), hours=800
    )
    notice = facts.notice
    assert notice is not None
    assert (notice.given, notice.minimum, notice.unit) == (3, 2, "business days")


def test_short_vacation_uses_the_short_leave_notice() -> None:
    facts = facts_of(start=date(2026, 12, 23), end=date(2026, 12, 24), hours=1600)
    notice = facts.notice
    assert notice is not None
    assert (notice.given, notice.minimum, notice.unit) == (2, 2, "business days")


def test_sick_leave_has_no_notice_when_not_protected() -> None:
    policy = policy_from_dict({**RAW, "protected_leave_types": []})
    facts = build(policy=policy, leave_type="SICK").facts
    assert facts is not None
    assert facts.notice is None
    assert facts.to_dict()["notice"] is None


@pytest.mark.parametrize("offset", range(10, 22))
@pytest.mark.parametrize("leave_type", ["VACATION", "PERSONAL"])
def test_notice_minimum_matches_the_rules_engine(leave_type: str, offset: int) -> None:
    today = date(2026, 12, 21)
    start = today + timedelta(days=offset)
    end = start + timedelta(days=4)
    facts = facts_of(leave_type=leave_type, start=start, end=end, today=today)
    decision = check_request(
        POLICY,
        Requester(date(2020, 1, 1), "Engineering"),
        LeaveRequest(start, end, leave_type),
        10_000_000,
        today,
    )
    notice = facts.notice
    assert notice is not None
    short = "NOTICE_TOO_SHORT" in {v.code for v in decision.violations}
    assert short == (notice.given < notice.minimum)


def test_team_events_overlapping_business_days_by_department() -> None:
    events = [
        TeamEvent("Release freeze", date(2027, 2, 3), date(2027, 2, 9), ("Engineering",)),
        TeamEvent("All hands", date(2027, 2, 5), date(2027, 2, 5)),
        TeamEvent("Sales kickoff", date(2027, 2, 1), date(2027, 2, 5), ("Sales",)),
        TeamEvent("Weekend party", date(2027, 2, 6), date(2027, 2, 7)),
        TeamEvent("Later", date(2027, 3, 1), date(2027, 3, 2)),
    ]
    assert facts_of(events=events).events == ("All hands", "Release freeze")


# --- flags ---------------------------------------------------------------


def _off(count: int) -> list[PeerLeave]:
    return [peer(f"p{i}", FEB1, FEB1) for i in range(count)]


@pytest.mark.parametrize(
    ("team_size", "threshold"), [(2, 2), (3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (10, 5)]
)
def test_team_overlap_threshold(team_size: int, threshold: int) -> None:
    def flagged(off: int) -> bool:
        return "TEAM_OVERLAP" in flag_codes(peers=_off(off), team_size=team_size)

    assert flagged(threshold)
    if threshold + 1 <= team_size:
        assert flagged(threshold + 1)
    assert not flagged(threshold - 1)


def test_one_peer_off_is_never_a_team_overlap() -> None:
    assert "TEAM_OVERLAP" not in flag_codes(peers=_off(1), team_size=1)


def test_team_overlap_flag_text() -> None:
    flags = build(peers=_off(3), team_size=5).flags
    assert flags[0].code == "TEAM_OVERLAP"
    assert flags[0].text == "Up to 3 of 5 teammates are off on one day of this request."


@pytest.mark.parametrize(
    ("offset", "flagged"), [(13, True), (14, True), (15, True), (16, True), (17, False)]
)
def test_notice_flag_threshold(offset: int, flagged: bool) -> None:
    # Minimum 14 days; below it, at it, and up to 2 days above are flagged.
    today = date(2026, 12, 21)
    start = today + timedelta(days=offset)
    codes = flag_codes(start=start, end=start + timedelta(days=4), today=today)
    assert ("NOTICE_AT_MINIMUM" in codes) is flagged


def test_notice_flag_for_short_leave_uses_business_days() -> None:
    def codes(start: date) -> list[str]:
        return flag_codes(leave_type="PERSONAL", start=start, end=start, hours=800)

    # Between Fri Dec 18 and Wed Dec 23 there are 2 business days: the minimum.
    assert "NOTICE_AT_MINIMUM" in codes(date(2026, 12, 23))
    # Between Fri Dec 18 and Fri Dec 25 there are 4: two above the minimum.
    assert "NOTICE_AT_MINIMUM" in codes(date(2026, 12, 25))
    # Between Fri Dec 18 and Mon Dec 28 there are 5: three above.
    assert "NOTICE_AT_MINIMUM" not in codes(date(2026, 12, 28))


def test_notice_flag_text() -> None:
    today = date(2026, 12, 21)
    flags = build(start=date(2027, 1, 4), end=date(2027, 1, 8), today=today).flags
    assert [f.code for f in flags] == ["NOTICE_AT_MINIMUM"]
    assert flags[0].text == "Notice given is 14 days; the policy minimum is 14 days."


def test_team_event_flag() -> None:
    events = [TeamEvent("Release freeze", date(2027, 2, 3), date(2027, 2, 3))]
    flags = build(events=events).flags
    assert [f.code for f in flags] == ["TEAM_EVENT"]
    assert flags[0].text == "Overlaps team event: Release freeze."
    assert "TEAM_EVENT" not in flag_codes(
        events=[TeamEvent("Other", date(2027, 2, 3), date(2027, 2, 3), ("Sales",))]
    )


@pytest.mark.parametrize(
    ("left", "flagged"), [(799, True), (800, False), (801, False), (-100, True)]
)
def test_low_balance_flag_threshold(left: int, flagged: bool) -> None:
    codes = flag_codes(available_hours=left + 4000, pending_hours=0, hours=4000)
    assert ("LOW_BALANCE_AFTER" in codes) is flagged


def test_low_balance_flag_text() -> None:
    flags = build(available_hours=4400, pending_hours=0, hours=4000).flags
    assert [f.code for f in flags] == ["LOW_BALANCE_AFTER"]
    assert flags[0].text == "Balance after this request is 4.00 hours."


def test_flags_come_in_a_fixed_order() -> None:
    events = [TeamEvent("Release freeze", FEB1, FEB1)]
    codes = flag_codes(
        peers=_off(3),
        events=events,
        available_hours=4000,
        pending_hours=0,
        today=date(2027, 1, 20),
    )
    assert codes == ["TEAM_OVERLAP", "NOTICE_AT_MINIMUM", "TEAM_EVENT", "LOW_BALANCE_AFTER"]


def test_a_quiet_request_has_no_flags() -> None:
    assert build().flags == ()


# --- protected leave -----------------------------------------------------


def test_protected_type_gives_only_the_label() -> None:
    briefing = build(leave_type="SICK", peers=_off(4), events=[TeamEvent("X", FEB1, FEB1)])
    assert briefing.to_dict() == {"label": PROTECTED_LABEL}
    assert PROTECTED_LABEL == "approve per policy"
    assert briefing.facts is None
    assert briefing.flags == ()
    assert briefing.lines() == [PROTECTED_LABEL]


def test_protection_follows_the_policy() -> None:
    policy = policy_from_dict({**RAW, "protected_leave_types": ["PERSONAL", "VACATION"]})
    assert build(policy=policy).to_dict() == {"label": PROTECTED_LABEL}
    assert "facts" in build(policy=policy, leave_type="SICK").to_dict()


def test_sick_is_protected_by_default() -> None:
    assert build(leave_type="SICK").to_dict() == {"label": PROTECTED_LABEL}


def test_unknown_leave_type_is_an_error() -> None:
    with pytest.raises(ValueError, match="not a leave type"):
        build(leave_type="SABBATICAL")


def test_policy_field_defaults_to_sick_and_is_validated() -> None:
    assert policy_from_dict(RAW).protected_leave_types == ("SICK",)
    with pytest.raises(PolicyError):
        policy_from_dict({**RAW, "protected_leave_types": ["NAP"]})


# --- output --------------------------------------------------------------


def _walk(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [x for v in value.values() for x in _walk(v)]
    if isinstance(value, list):
        return [x for v in value for x in _walk(v)]
    return [value]


def test_to_dict_is_json_safe_with_no_floats() -> None:
    events = [TeamEvent("Release freeze", date(2027, 2, 3), date(2027, 2, 3))]
    out = build(peers=_off(3), events=events).to_dict()
    assert json.loads(json.dumps(out)) == out
    assert all(type(v) in (str, int, type(None)) for v in _walk(out))


def test_output_has_no_peer_ids() -> None:
    peers = [peer("emp-secret-17", FEB1, FEB1), peer("emp-secret-18", FEB1, FEB1)]
    briefing = build(peers=peers)
    assert "secret" not in json.dumps(briefing.to_dict())
    assert "secret" not in " ".join(briefing.lines())


def test_briefing_is_immutable() -> None:
    briefing = build()
    with pytest.raises(AttributeError):
        briefing.label = "x"  # type: ignore[misc]


def test_lines_state_the_facts() -> None:
    events = [TeamEvent("Release freeze", date(2027, 2, 3), date(2027, 2, 3))]
    lines = build(peers=_off(1), events=events, available_hours=10000, hours=4000).lines()
    assert lines == [
        "Team: at most 1 of 5 teammates off on one day; 1 of 5 requested business days "
        "have a teammate off.",
        "Balance after this request: 52.00 hours.",
        "Notice: 45 days given; policy minimum is 14 days.",
        "Team events: Release freeze.",
        "Overlaps team event: Release freeze.",
    ]


def test_no_text_in_a_briefing_recommends() -> None:
    events = [TeamEvent("Release freeze", FEB1, FEB1)]
    briefing = build(peers=_off(4), events=events, available_hours=4000, pending_hours=0)
    text = " ".join(briefing.lines()).lower()
    for word in ("approve", "reject", "deny", "decline", "recommend", "suggest", "should"):
        assert word not in text


# --- validate_summary ----------------------------------------------------


@pytest.fixture
def facts() -> BriefingFacts:
    return facts_of(
        peers=_off(2),
        events=[TeamEvent("Release freeze", date(2027, 2, 3), date(2027, 2, 3))],
    )


def test_accepts_a_correct_summary(facts: BriefingFacts) -> None:
    text = (
        "2 of 5 teammates are off on one day. Balance after this request is 52.00 hours "
        "and notice is 45 days against a minimum of 14."
    )
    assert validate_summary(text, facts) is None


def test_accepts_numbers_in_other_forms(facts: BriefingFacts) -> None:
    assert validate_summary("Balance after is 52 hours, or 52.0 in decimals.", facts) is None
    assert validate_summary("The request is 40 hours, about 40.00.", facts) is None


def test_rejects_restated_dates(facts: BriefingFacts) -> None:
    assert validate_summary("The request runs 2027-02-01 to 2027-02-05.", facts) == (
        "UNSUPPORTED_NUMBER"
    )


def test_digits_of_a_date_do_not_support_a_number() -> None:
    # The request starts on 2026-12-18's notice window; 18 is only in the dates here.
    facts = facts_of(start=date(2027, 1, 18), end=date(2027, 1, 22), today=date(2026, 12, 18))
    assert validate_summary("18 teammates are off.", facts) == "UNSUPPORTED_NUMBER"


def test_digits_in_event_names_do_not_support_a_number() -> None:
    events = [TeamEvent("Q9 release", date(2027, 2, 3), date(2027, 2, 3))]
    facts = facts_of(events=events)
    assert validate_summary("9 teammates are off.", facts) == "UNSUPPORTED_NUMBER"


def test_accepts_text_without_numbers(facts: BriefingFacts) -> None:
    assert validate_summary("A team event overlaps the request.", facts) is None


@pytest.mark.parametrize("text", ["Balance after is 53.00 hours.", "Balance is 12.5 hours.", "7"])
def test_rejects_a_wrong_number(facts: BriefingFacts, text: str) -> None:
    assert validate_summary(text, facts) == "UNSUPPORTED_NUMBER"


@pytest.mark.parametrize(
    "word",
    ["approve", "reject", "deny", "decline", "recommend", "suggest", "should", "advise", "grant"],
)
def test_rejects_each_recommendation_word(facts: BriefingFacts, word: str) -> None:
    assert validate_summary(f"The manager may {word.upper()} this.", facts) == "RECOMMENDATION"
    assert validate_summary(f"Please {word}.", facts) == "RECOMMENDATION"


@pytest.mark.parametrize(
    "text",
    [
        "2 peers have approved leave.",
        "The system grants nothing.",
        "A teammate was rejected earlier.",
        "It was denied, and the denial stands.",
        "Teammates declined cover.",
        "This is not recommended.",
        "That is a suggestion.",
        "A manager should look.",
        "Advisable to wait.",
        "You ought to check.",
        "You must check.",
        "It is best to wait.",
        "Approval is pending.",
        "A manager shouldn't wait.",
        "A manager mustn't wait.",
        "You oughtn't wait.",
        "They are denying it.",
        "It is best  to wait.",
        "It is best\nto wait.",
    ],
)
def test_rejects_recommendation_stems(facts: BriefingFacts, text: str) -> None:
    assert validate_summary(text, facts) == "RECOMMENDATION"


@pytest.mark.parametrize(
    "text",
    [
        "Accepting this leaves 4 of 4 teammates off.",
        "It is acceptable.",
        "Leave is allowed here.",
        "That would allow it.",
        "This is ok.",
        "OK to proceed.",
        "The request can be okayed.",
        "Okay.",
        "Fine to go ahead.",
        "You can go  ahead.",
        "Safe to sign off on this.",
        "It was signed off earlier.",
        "It is fine to book.",
        "It is safe to book.",
        "No concerns here.",
        "No concern at all.",
        "The request is reasonable.",
        "Green-light it.",
        "A greenlight is possible.",
        "Green light.",
        "Good to go.",
        "A rubber-stamp job.",
        "Rubber stamp it.",
    ],
)
def test_rejects_plain_paraphrases(facts: BriefingFacts, text: str) -> None:
    assert validate_summary(text, facts) == "RECOMMENDATION"


@pytest.mark.parametrize(
    "text",
    [
        "Teammates have booked leave.",
        "The team looks small.",
        "4 peers are off.",
        "A token is shown.",
        "Notice is fine.",
        "The cook is off.",
        "Requested 5 business days with 4 of 5 peers off on the busiest day.",
    ],
)
def test_safe_neighbors_are_accepted(text: str) -> None:
    facts = facts_of(peers=_off(4))
    assert validate_summary(text, facts) is None


def test_stems_match_from_word_starts_only(facts: BriefingFacts) -> None:
    assert validate_summary("Teammates have booked leave.", facts) is None
    assert validate_summary("The unapproved list is empty.", facts) is None


@pytest.mark.parametrize("text", ["Two teammates are off.", "Seven teammates are off."])
def test_rejects_number_words_not_in_the_facts(text: str) -> None:
    # March dates, one peer off: no 2 or 7 among the counts, dates or hours text.
    march = date(2027, 3, 1)
    only = facts_of(
        start=march, end=date(2027, 3, 5), peers=[peer("p1", march, march)], team_size=4
    )
    assert validate_summary(text, only) == "UNSUPPORTED_NUMBER"


def test_accepts_number_words_in_the_facts(facts: BriefingFacts) -> None:
    assert validate_summary("Two teammates are off on one day.", facts) is None
    assert validate_summary("Fourteen days is the minimum.", facts) is None


def test_a_dozen_needs_a_twelve() -> None:
    plain = facts_of()
    assert validate_summary("About a dozen days.", plain) == "UNSUPPORTED_NUMBER"
    assert validate_summary("About a Dozen days.", plain) == "UNSUPPORTED_NUMBER"


def test_number_word_matches_digits_in_the_facts() -> None:
    facts = facts_of(start=date(2027, 2, 1), end=date(2027, 2, 12), hours=8000)
    assert validate_summary("Ten business days.", facts) is None


def test_rejects_an_over_long_text(facts: BriefingFacts) -> None:
    assert validate_summary("a" * 299, facts) is None
    assert validate_summary("a" * 300, facts) == "TOO_LONG"


def test_rejects_empty_text(facts: BriefingFacts) -> None:
    assert validate_summary("   ", facts) == "EMPTY"


@pytest.mark.parametrize(
    "text",
    [
        "Both teammates are off.",
        "A couple of days.",
        "Half the team is off.",
        "Twice the usual.",
        "Thirty teammates.",
        "Twenty-one days.",
        "A hundred hours.",
    ],
)
def test_rejects_unchecked_number_words(text: str) -> None:
    only = facts_of(
        start=date(2027, 3, 1), end=date(2027, 3, 5), peers=_off_on(date(2027, 3, 1)), team_size=4
    )
    assert validate_summary(text, only) == "UNSUPPORTED_NUMBER"


def _off_on(day: date) -> list[PeerLeave]:
    return [peer("p1", day, day)]


def test_none_words_mean_zero() -> None:
    quiet = facts_of()
    assert quiet.peers_off_max == 0
    for text in ("No one else is off.", "Nobody is off.", "None are off."):
        assert validate_summary(text, quiet) is None
    busy = facts_of(peers=_off(1))
    assert validate_summary("No one else is off.", busy) == "UNSUPPORTED_NUMBER"


def test_both_and_single_follow_the_facts(facts: BriefingFacts) -> None:
    assert validate_summary("Both teammates are off.", facts) is None
    assert validate_summary("A single day has an event.", facts) is None


def test_a_dozen_with_odd_spacing() -> None:
    assert validate_summary("A  dozen days.", facts_of()) == "UNSUPPORTED_NUMBER"


def test_team_size_below_the_peers_given_is_an_error() -> None:
    with pytest.raises(ValueError, match="team_size"):
        build(peers=_off(3), team_size=2)
    build(peers=_off(3), team_size=3)


# --- prompt lines and the numbers flag texts bring -----------------------


def test_prompt_lines_label_every_fact_and_hold_no_dates_or_event_names() -> None:
    facts = facts_of(peers=_off(2), events=[TeamEvent("Release freeze 9", FEB1, date(2027, 2, 3))])

    assert facts.prompt_lines() == [
        "Requested: 5 business days (40.00 hours)",
        "Peers off on the busiest day: 2 of 5",
        "Business days with at least one peer off: 1 of 5",
        "Balance after this request: 52.00 hours",
        "Notice given: 45 days (policy minimum 14 days)",
    ]
    text = " ".join(facts.prompt_lines())
    assert "2027" not in text and "Release" not in text


def test_prompt_lines_for_one_day_and_business_day_notice() -> None:
    facts = facts_of(end=FEB1, hours=800, today=date(2027, 1, 27))

    lines = facts.prompt_lines()
    assert lines[0] == "Requested: 1 business day (8.00 hours)"
    assert lines[-1] == "Notice given: 2 business days (policy minimum 2 business days)"


def test_every_number_in_the_prompt_lines_is_an_allowed_number() -> None:
    facts = facts_of(peers=_off(3), team_size=6)
    for line in facts.prompt_lines():
        assert validate_summary(line, facts) is None, line


def test_numbers_in_the_flag_texts_are_allowed_even_when_no_fact_is_that_number() -> None:
    # No count, hours or notice here is 1, but the overlap flag text says "on one day".
    off = [peer(f"p{i}", FEB1, date(2027, 2, 5)) for i in range(3)]
    briefing = build(peers=off, team_size=6)
    facts = briefing.facts
    assert facts is not None
    assert (facts.peers_off_max, facts.days_with_peers_off, facts.team_size) == (3, 5, 6)
    assert "1" not in facts.display_values()
    assert "TEAM_OVERLAP" in [f.code for f in briefing.flags]

    assert validate_summary("Up to 3 of 6 teammates are off on one day.", facts) is None
    assert validate_summary("Up to 3 of 6 teammates are off on two days.", facts) == (
        "UNSUPPORTED_NUMBER"
    )


def test_flag_texts_match_the_flags_the_code_raises() -> None:
    briefing = build(
        peers=[peer(f"p{i}", FEB1, date(2027, 2, 5)) for i in range(3)],
        team_size=6,
        available_hours=5000,
        today=date(2027, 1, 20),
    )
    assert briefing.facts is not None
    raised = {f.text for f in briefing.flags}
    assert raised >= {t for t in flag_texts(briefing.facts) if "Notice" in t or "Up to" in t}
    for flag in briefing.flags:
        assert validate_summary(flag.text, briefing.facts) is None or flag.code == "TEAM_EVENT"
