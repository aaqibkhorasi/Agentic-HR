"""The Acme handbook: section ids for citations, and agreement with the policy facts."""

from __future__ import annotations

import re

import pytest

from ingest.markdown import HandbookError, Section, parse_sections
from seed.model import SeedData, load_handbook, load_seed

MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]  # fmt: skip


@pytest.fixture(scope="module")
def acme() -> SeedData:
    return load_seed("acme")


@pytest.fixture(scope="module")
def sections() -> dict[str, Section]:
    return {s.section_id: s for s in parse_sections(load_handbook("acme"))}


def text(sections: dict[str, Section], section_id: str) -> str:
    return sections[section_id].text


# --- parser ----------------------------------------------------------------


def test_parse_sections_reads_ids_titles_and_groups() -> None:
    markdown = (
        "# Handbook\n\nIntro line.\n\n"
        "## 1 Basics\n\n"
        "### 1.1 First rule\n\nAlpha.\nBeta.\n\n"
        "### 1.2 Second rule\n\nGamma.\n\n"
        "## 2 More\n\n"
        "### 2.1 Third rule\n\nDelta.\n"
    )
    assert parse_sections(markdown) == [
        Section("1.1", "First rule", "Basics", "Alpha.\nBeta."),
        Section("1.2", "Second rule", "Basics", "Gamma."),
        Section("2.1", "Third rule", "More", "Delta."),
    ]


@pytest.mark.parametrize(
    ("markdown", "message"),
    [
        ("## 1 A\n\n### 1.1 X\n\ntext\n\n### 1.1 Y\n\ntext\n", "duplicate section 1.1"),
        ("## 1 A\n\n### 2.1 X\n\ntext\n", "section 2.1 is under group 1"),
        ("## 1 A\n\n### 1.1 X\n\n", "section 1.1 has no text"),
        ("## 1 A\n\nloose text\n\n### 1.1 X\n\ntext\n", "group 1 has text outside a section"),
        ("### 1.1 X\n\ntext\n", "section 1.1 is not inside a group"),
        ("## 1 A\n\n### 1.x Bad\n\ntext\n", "bad section heading"),
        ("## 1 A\n\n#### Deep\n\ntext\n", "unsupported heading"),
    ],
)
def test_parse_sections_rejects_bad_structure(markdown: str, message: str) -> None:
    with pytest.raises(HandbookError, match=message):
        parse_sections(markdown)


# --- the Acme handbook -----------------------------------------------------


def test_acme_handbook_has_enough_sections(sections: dict[str, Section]) -> None:
    assert len(sections) >= 30


def test_acme_handbook_says_it_is_fictional(sections: dict[str, Section]) -> None:
    assert "fictional" in text(sections, "1.1").lower()


def test_hours_per_day(acme: SeedData, sections: dict[str, Section]) -> None:
    assert f"{acme.tenant.policy.hours_per_day} hours" in text(sections, "1.2")


def test_vacation_tiers(acme: SeedData, sections: dict[str, Section]) -> None:
    allowance = text(sections, "2.1")
    for tier in acme.tenant.policy.vacation_tiers:
        assert f"{tier.days} days" in allowance
        if tier.min_years:
            assert f"{tier.min_years} years" in allowance


def test_carryover(acme: SeedData, sections: dict[str, Section]) -> None:
    assert f"{acme.tenant.policy.carryover_cap_days} days" in text(sections, "2.3")


def test_probation(acme: SeedData, sections: dict[str, Section]) -> None:
    assert f"{acme.tenant.policy.probation_days} days" in text(sections, "2.4")


def test_sick_days(acme: SeedData, sections: dict[str, Section]) -> None:
    assert f"{acme.tenant.policy.sick_days} days" in text(sections, "3.1")


def test_personal_days(acme: SeedData, sections: dict[str, Section]) -> None:
    assert f"{acme.tenant.policy.personal_days} days" in text(sections, "4.1")


def test_notice(acme: SeedData, sections: dict[str, Section]) -> None:
    notice = acme.tenant.policy.notice
    body = text(sections, "6.2")
    assert f"{notice.long_leave_min_days} or more" in body
    assert f"{notice.long_leave_days} days" in body
    assert f"{notice.short_leave_business_days} business days" in body


def test_blackout(acme: SeedData, sections: dict[str, Section]) -> None:
    body = text(sections, "7.1")
    for window in acme.tenant.policy.blackout_windows:
        assert window.department in body
        for month_day in (window.start, window.end):
            month, day = (int(p) for p in month_day.split("-"))
            assert f"{MONTHS[month - 1]} {day}" in body


def test_holidays(acme: SeedData, sections: dict[str, Section]) -> None:
    from datetime import date

    rows = re.findall(r"\| (\w+) (\d{1,2}), (\d{4}) \|", text(sections, "5.1"))
    in_handbook = [date(int(y), MONTHS.index(m) + 1, int(d)) for m, d, y in rows]
    assert list(acme.tenant.policy.holidays) == in_handbook


def test_holiday_dates_are_real_weekdays(sections: dict[str, Section]) -> None:
    from datetime import date

    rows = re.findall(r"\| (\w+ \d{1,2}, \d{4}) \| (\w+) \|", text(sections, "5.1"))
    assert len(rows) >= 10
    for when, weekday in rows:
        month_name, day, year = when.replace(",", "").split()
        actual = date(int(year), MONTHS.index(month_name) + 1, int(day))
        assert actual.strftime("%A") == weekday, when
        assert actual.weekday() < 5, f"{when} falls on a weekend"
