"""Seed data for Globex, the second tenant, and parse_seed."""

from __future__ import annotations

import json
import re

import pytest

from ingest.chunks import chunk_sections
from ingest.markdown import parse_sections
from seed.model import (
    SeedData,
    SeedError,
    build_items,
    load_handbook,
    load_seed,
    parse_seed,
    tenant_dir,
)


@pytest.fixture(scope="module")
def globex() -> SeedData:
    return load_seed("globex")


@pytest.fixture(scope="module")
def acme() -> SeedData:
    return load_seed("acme")


def test_globex_has_twelve_employees(globex: SeedData) -> None:
    assert [e.employee_id for e in globex.employees] == [f"e{i:03d}" for i in range(1, 13)]
    assert {e.role for e in globex.employees} == {"employee", "manager", "hr"}
    assert "Engineering" in {e.department for e in globex.employees}


def test_ids_overlap_acme_but_emails_and_names_do_not(globex: SeedData, acme: SeedData) -> None:
    globex_ids = {e.employee_id for e in globex.employees}
    assert globex_ids <= {e.employee_id for e in acme.employees}
    assert not {e.email for e in globex.employees} & {e.email for e in acme.employees}
    assert not {e.name for e in globex.employees} & {e.name for e in acme.employees}
    assert all(e.email.endswith("@globex.example") for e in globex.employees)


def test_every_key_is_globex_scoped(globex: SeedData) -> None:
    assert all(i["PK"].startswith("TENANT#globex") for i in build_items(globex))


def test_top_approver_differs_from_acme(globex: SeedData, acme: SeedData) -> None:
    assert globex.tenant.top_approver_id == "e003"
    assert globex.tenant.top_approver_id != acme.tenant.top_approver_id


def test_policy_numbers_differ_from_acme(globex: SeedData, acme: SeedData) -> None:
    g, a = globex.tenant.policy, acme.tenant.policy
    assert g.hours_per_day == a.hours_per_day == 8
    assert g.vacation_tiers != a.vacation_tiers
    assert g.carryover_cap_days != a.carryover_cap_days
    assert g.sick_days != a.sick_days
    assert g.personal_days != a.personal_days
    assert g.blackout_windows != a.blackout_windows
    assert g.holidays != a.holidays
    assert g.blackout_windows[0].department == "Engineering"


def test_budget_defaults_and_is_read(globex: SeedData, acme: SeedData) -> None:
    assert acme.tenant.budget_daily_tokens == 2000000
    assert globex.tenant.budget_daily_tokens == 2000000


def test_budget_is_not_a_table_item(globex: SeedData) -> None:
    assert not [i for i in build_items(globex) if i["SK"] == "BUDGET"]


# --- handbook ----------------------------------------------------------------


def test_handbook_parses_and_chunks(globex: SeedData) -> None:
    sections = parse_sections(load_handbook("globex"))
    assert 8 <= len({s.section_id.split(".")[0] for s in sections}) <= 12
    chunks = chunk_sections("Globex handbook", sections)
    assert [c.section_id for c in chunks] == [s.section_id for s in sections]


def test_handbook_is_synthetic_and_says_hr_agent() -> None:
    text = load_handbook("globex")
    assert "fictional" in text and "synthetic" in text
    assert "HR agent" in text
    assert "assist" not in text.lower()


def test_handbook_numbers_match_tenant_json(globex: SeedData) -> None:
    policy = globex.tenant.policy
    text = load_handbook("globex")
    for tier in policy.vacation_tiers:
        assert re.search(rf"\b{tier.days} days\b", text)
    assert f"up to {policy.carryover_cap_days} days of unused vacation" in text
    assert f"{policy.sick_days} days of paid sick leave" in text
    assert f"{policy.personal_days} days of personal leave" in text
    assert f"{policy.probation_days} days" in text
    window = policy.blackout_windows[0]
    assert "June 24 to July 7" in text and window.start == "06-24" and window.end == "07-07"
    for holiday in policy.holidays:
        assert f"{holiday.strftime('%B')} {holiday.day}, {holiday.year}" in text


# --- parse_seed --------------------------------------------------------------


def raw(tenant: str) -> tuple[str, str]:
    path = tenant_dir(tenant)
    return (path / "tenant.json").read_text(), (path / "employees.json").read_text()


def test_parse_seed_matches_load_seed(globex: SeedData) -> None:
    assert parse_seed(*raw("globex")) == globex


def test_parse_seed_validates() -> None:
    tenant_json, employees_json = raw("globex")
    employees = json.loads(employees_json)
    employees[1]["manager_id"] = "e999"
    with pytest.raises(SeedError, match="manager e999 does not exist"):
        parse_seed(tenant_json, json.dumps(employees))


@pytest.mark.parametrize("bad", ["{", "[]", '{"tenant_id": "x"}'])
def test_parse_seed_rejects_malformed_input(bad: str) -> None:
    _, employees_json = raw("globex")
    with pytest.raises(SeedError):
        parse_seed(bad, employees_json)


def test_parse_seed_rejects_malformed_employees() -> None:
    tenant_json, _ = raw("globex")
    with pytest.raises(SeedError):
        parse_seed(tenant_json, "{")


@pytest.mark.parametrize("value", [0, -5, "1000", 1.5, True])
def test_budget_must_be_a_positive_integer(value: object) -> None:
    tenant_json, employees_json = raw("globex")
    tenant = json.loads(tenant_json)
    tenant["budget"] = {"daily_tokens": value}
    with pytest.raises(SeedError, match="daily_tokens"):
        parse_seed(json.dumps(tenant), employees_json)


def test_budget_value_is_carried() -> None:
    tenant_json, employees_json = raw("globex")
    tenant = json.loads(tenant_json)
    tenant["budget"] = {"daily_tokens": 5000}
    assert parse_seed(json.dumps(tenant), employees_json).tenant.budget_daily_tokens == 5000
    del tenant["budget"]
    assert parse_seed(json.dumps(tenant), employees_json).tenant.budget_daily_tokens == 200000
