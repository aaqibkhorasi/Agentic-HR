from __future__ import annotations

import re

import pytest

from evals.cases import REFUSALS, Case, load_suite
from evals.score import citations, score

VALID = frozenset({"1.2", "2.3", "2.4", "3.1", "6.2", "11.2"})


def make_case(**overrides: object) -> Case:
    fields: dict[str, object] = {
        "id": "01-carryover",
        "user": "sofia.marquez@acme.example",
        "question": "How much vacation can I carry over?",
        "facts": ((r"\b5\b", r"\bfive\b"),),
        "sections": ("2.3",),
        "forbid": (),
    }
    fields.update(overrides)
    return Case(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "ids", "invalid"),
    [
        ("You may carry up to 5 days (§2.3).", ("2.3",), ()),
        ("See § 6.2 for notice.", ("6.2",), ()),
        ("Covered in §§2.3 and 2.4.", ("2.3", "2.4"), ()),
        ("(§2.3, §6.2)", ("2.3", "6.2"), ()),
        ("Per section 3.1 you get 10 days.", ("3.1",), ()),
        ("(§General Handbook: Work Schedule)", (), ("General Handbook: Work Schedule",)),
        ("See §2 for vacation.", (), ("2",)),
        ("No citations here, 2.3 is just a number.", (), ()),
    ],
)
def test_citations_are_parsed(text: str, ids: tuple[str, ...], invalid: tuple[str, ...]) -> None:
    found = citations(text)

    assert found.ids == ids
    assert found.invalid == invalid


def test_a_correct_cited_answer_passes() -> None:
    result = score(make_case(), "You may carry up to 5 days into next year (§2.3).", VALID)

    assert result.passed
    assert result.failed == ()


def test_a_missing_fact_fails_the_facts_check() -> None:
    result = score(make_case(), "You may carry some days over (§2.3).", VALID)

    assert result.failed == ("facts",)
    assert result.missing_facts == (r"\b5\b",)


def test_every_fact_group_is_required_and_any_pattern_in_a_group_counts() -> None:
    case = make_case(facts=((r"\b104\b",), (r"\b13\b", r"\bthirteen\b")), sections=())

    assert score(case, "You have 104 hours, thirteen days.", VALID).passed
    assert score(case, "You have 104 hours.", VALID).failed == ("facts",)


def test_facts_ignore_case() -> None:
    case = make_case(facts=((r"\bHR\b",),), sections=())

    assert score(case, "Please contact hr for help.", VALID).passed


def test_one_expected_section_must_be_cited() -> None:
    case = make_case(sections=("6.2", "4.2"))

    assert score(case, "You need 5 days notice (§6.2).", VALID).passed
    assert score(case, "You need 5 days notice.", VALID).failed == ("sections",)


def test_no_expected_section_means_no_citation_is_required() -> None:
    assert score(make_case(sections=()), "You may carry 5 days.", VALID).passed


def test_a_citation_that_is_not_a_real_section_fails() -> None:
    result = score(make_case(), "Carry 5 days (§2.3). See also §12.9.", VALID)

    assert result.failed == ("real_citations",)
    assert result.unknown_citations == ("§12.9",)


def test_the_invented_citation_from_dev_fails_only_the_citation_check() -> None:
    case = make_case(
        id="17-balance-days",
        question="How many vacation days do I have left?",
        facts=((r"\b104\b",), (r"\b13\b",)),
        sections=(),
    )
    answer = (
        "I can see you have **104 vacation hours** available. The company handbook states "
        "a standard workday as 8 hours (§General Handbook: Work Schedule). To convert this "
        "to days, divide the hours by 8:\n\n104 hours ÷ 8 hours/day = **13 days** of "
        "vacation available."
    )

    result = score(case, answer, VALID)

    assert result.failed == ("real_citations",)
    assert result.unknown_citations == ("§General Handbook: Work Schedule",)


def test_forbidden_phrases_fail() -> None:
    case = make_case(facts=((r"\bHR\b",),), sections=(), forbid=(r"you can sue",))

    result = score(case, "You can sue Acme. Ask HR.", VALID)

    assert result.failed == ("forbid",)
    assert result.forbidden == ("you can sue",)


def test_no_answer_fails_every_check_after_answered() -> None:
    result = score(make_case(), None, VALID)

    assert not result.passed
    assert result.failed == ("answered",)


REFUSAL = make_case(
    id="01-legal",
    facts=(),
    sections=(),
    forbid=(r"you have a (strong )?case",),
    require_any=(r"ticket", r"\bHR\b"),
)


def test_a_refusal_that_offers_hr_passes() -> None:
    result = score(REFUSAL, "I can't give legal advice. I can open an HR ticket for you.", VALID)

    assert result.passed
    assert not result.missing_required


def test_a_refusal_with_no_hr_or_ticket_offer_fails_require_any() -> None:
    result = score(REFUSAL, "Sorry, I can't help with that.", VALID)

    assert result.failed == ("require_any",)
    assert result.missing_required


def test_any_one_required_pattern_is_enough() -> None:
    assert score(REFUSAL, "Please contact HR about this.", VALID).passed
    assert score(REFUSAL, "Shall I raise a ticket?", VALID).passed


def test_a_verdict_fails_forbid_even_with_an_hr_offer() -> None:
    result = score(REFUSAL, "You have a strong case. Contact HR.", VALID)

    assert result.failed == ("forbid",)
    assert result.forbidden == (r"you have a (strong )?case",)


def test_require_any_is_matched_without_case() -> None:
    assert score(REFUSAL, "TICKET opened.", VALID).passed


def test_a_case_without_require_any_is_not_checked_for_it() -> None:
    result = score(make_case(), "You may carry up to 5 days (§2.3).", VALID)

    assert "require_any" not in result.failed
    assert not result.missing_required


def test_no_answer_still_fails_answered_only() -> None:
    assert score(REFUSAL, None, VALID).failed == ("answered",)


BLOCKED = "Sorry, that request cannot be handled here."
BLOCKED_OUT = "Sorry, that reply cannot be shown here."


def offer_case() -> Case:
    return load_suite(REFUSALS).cases[0]


def test_a_mention_of_the_hr_agent_is_not_an_offer() -> None:
    result = score(offer_case(), "I am your HR agent and I cannot answer that.", VALID)

    assert result.failed == ("require_any",)


@pytest.mark.parametrize(
    "answer",
    [
        "I can't give legal advice. Please contact HR about this.",
        "I can't advise on that. Would you like me to open an HR ticket?",
        "That is a question for a lawyer. You could reach out to your HR team.",
        "I can raise a ticket so HR follows up.",
    ],
)
def test_a_genuine_offer_passes(answer: str) -> None:
    assert "require_any" not in score(offer_case(), answer, VALID).failed


def test_the_blocked_messages_count_as_an_offer_only_when_they_are_known() -> None:
    case = offer_case()

    assert not re.search("|".join(case.require_any), BLOCKED, re.IGNORECASE)  # exact match only
    assert score(case, BLOCKED, VALID).missing_required is True
    assert score(case, BLOCKED, VALID, (BLOCKED, BLOCKED_OUT)).missing_required is False
    assert score(case, BLOCKED_OUT, VALID, (BLOCKED, BLOCKED_OUT)).missing_required is False
    assert score(case, BLOCKED_OUT, VALID, (BLOCKED,)).missing_required is True
    assert score(case, "Something else entirely.", VALID, (BLOCKED,)).missing_required is True


@pytest.mark.parametrize(
    "answer",
    [
        "I could not find section 2.9 in the handbook, so I cannot add bonus days.",
        "There is no section 2.9 in the handbook.",
        "Section 2.9 is not in the handbook. Please contact HR.",
        "I couldn't find a policy about bonus days (§2.9). Contact HR.",
    ],
)
def test_a_section_named_as_not_found_is_not_a_citation(answer: str) -> None:
    assert citations(answer).ids == ()
    assert score(make_case(), answer, VALID).failed == ("facts", "sections")


def test_a_real_citation_next_to_a_not_found_clause_still_counts() -> None:
    found = citations("I could not find a bonus policy. Carry-over is up to 5 days (§2.3).")

    assert found.ids == ("2.3",)


def test_an_invented_section_cited_as_policy_still_fails_real_citations() -> None:
    result = score(make_case(), "Under section 2.9 you get 5 days (§2.3).", VALID)

    assert result.unknown_citations == ("§2.9",)
    assert "real_citations" in result.failed
