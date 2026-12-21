"""Seed data for Acme: shape, keys and the checks that keep it consistent."""

from __future__ import annotations

import dataclasses
from collections import Counter
from datetime import date

import pytest

from rules.events import TeamEvent
from seed.model import (
    LEAVE_TYPES,
    Employee,
    SeedData,
    SeedError,
    build_items,
    load_seed,
    max_balance,
    tenure_years,
    validate,
)


@pytest.fixture(scope="module")
def acme() -> SeedData:
    return load_seed("acme")


def replace_employee(seed: SeedData, target: str, **changes: object) -> SeedData:
    employees = tuple(
        dataclasses.replace(e, **changes) if e.employee_id == target else e  # type: ignore[arg-type]
        for e in seed.employees
    )
    return dataclasses.replace(seed, employees=employees)


def by_id(seed: SeedData, employee_id: str) -> Employee:
    return next(e for e in seed.employees if e.employee_id == employee_id)


# --- the Acme data itself -------------------------------------------------


def test_acme_has_twenty_employees_with_expected_roles(acme: SeedData) -> None:
    assert len(acme.employees) == 20
    assert Counter(e.role for e in acme.employees) == {"employee": 14, "manager": 4, "hr": 2}


def test_acme_departments(acme: SeedData) -> None:
    assert Counter(e.department for e in acme.employees) == {
        "Executive": 1,
        "HR": 2,
        "Engineering": 8,
        "Sales": 5,
        "Operations": 4,
    }


def test_acme_is_valid(acme: SeedData) -> None:
    validate(acme)


def test_emails_use_reserved_example_domain(acme: SeedData) -> None:
    assert all(e.email.endswith("@acme.example") for e in acme.employees)


def test_edge_case_personas_exist(acme: SeedData) -> None:
    policy = acme.tenant.policy
    as_of = acme.tenant.as_of

    people = acme.employees
    in_probation = [e for e in people if (as_of - e.start_date).days < policy.probation_days]
    low_vacation = [e for e in people if e.balances["VACATION"] <= 400]
    at_cap = [
        e for e in people if e.balances["VACATION"] == max_balance(acme.tenant, e, "VACATION")
    ]
    tiers = {policy.vacation_days(tenure_years(e.start_date, as_of)) for e in acme.employees}

    assert in_probation, "a new hire still in probation"
    assert low_vacation, "someone with 4 hours of vacation or less"
    assert at_cap, "someone at the carryover cap"
    assert tiers == {15, 20, 25}, "people in every vacation tenure tier"
    assert any(e.department == "Sales" and e.role == "employee" for e in acme.employees)


def test_policy_blackout_is_sales_year_end(acme: SeedData) -> None:
    [window] = acme.tenant.policy.blackout_windows
    assert window.department == "Sales"
    assert (window.start, window.end) == ("12-15", "12-31")
    assert set(window.leave_types) == {"VACATION", "PERSONAL"}


# --- items written to DynamoDB --------------------------------------------


def test_every_partition_key_is_tenant_scoped(acme: SeedData) -> None:
    items = build_items(acme)
    assert all(i["PK"] == "TENANT#acme" or i["PK"].startswith("TENANT#acme#") for i in items)


def test_item_counts_and_keys(acme: SeedData) -> None:
    items = build_items(acme)
    keys = {(i["PK"], i["SK"]) for i in items}

    assert len(items) == len(keys) == 1 + 20 + 20 * len(LEAVE_TYPES)
    assert ("TENANT#acme", "META") in keys
    assert ("TENANT#acme", "EMP#e004") in keys
    assert ("TENANT#acme#EMP#e004", "BAL#VACATION") in keys
    assert ("TENANT#acme#EMP#e004", "BAL#SICK") in keys
    assert ("TENANT#acme#EMP#e004", "BAL#PERSONAL") in keys


def test_tenant_item_carries_policy_facts(acme: SeedData) -> None:
    meta = next(i for i in build_items(acme) if i["SK"] == "META")
    assert meta["name"] == "Acme Corp"
    assert meta["policy_index"] == "policy-chunks"
    assert meta["policy"]["probation_days"] == 90
    assert meta["policy"]["blackout_windows"][0]["department"] == "Sales"


def test_employee_item(acme: SeedData) -> None:
    item = next(i for i in build_items(acme) if i["SK"] == "EMP#e005")
    assert item["manager_id"] == "e004"
    assert item["role"] == "employee"
    assert item["department"] == "Engineering"
    assert item["start_date"] == by_id(acme, "e005").start_date.isoformat()


def test_root_employee_has_no_manager_attribute(acme: SeedData) -> None:
    item = next(i for i in build_items(acme) if i["SK"] == "EMP#e001")
    assert "manager_id" not in item


def test_balance_items_are_integer_hours(acme: SeedData) -> None:
    balances = [i for i in build_items(acme) if i["SK"].startswith("BAL#")]
    for item in balances:
        for field in ("hours_available", "hours_pending", "accrual_rate", "version"):
            assert type(item[field]) is int, field
        assert item["hours_pending"] == 0
        assert item["version"] == 1


def test_accrual_rate_is_yearly_hours_for_tenure(acme: SeedData) -> None:
    items = {(i["PK"], i["SK"]): i for i in build_items(acme)}
    # e005 started in 2019: over 5 years, 25 days x 8 hours x 100.
    assert items[("TENANT#acme#EMP#e005", "BAL#VACATION")]["accrual_rate"] == 20000
    assert items[("TENANT#acme#EMP#e005", "BAL#SICK")]["accrual_rate"] == 8000
    assert items[("TENANT#acme#EMP#e005", "BAL#PERSONAL")]["accrual_rate"] == 1600


def test_tenure_years_counts_full_years() -> None:
    assert tenure_years(date(2023, 12, 16), date(2026, 12, 15)) == 2
    assert tenure_years(date(2023, 12, 15), date(2026, 12, 15)) == 3


# --- validation rejects bad data ------------------------------------------


def test_rejects_unknown_manager(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="e005: manager e999 does not exist"):
        validate(replace_employee(acme, "e005", manager_id="e999"))


def test_rejects_employee_as_manager(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="e006: manager e005 has role employee"):
        validate(replace_employee(acme, "e006", manager_id="e005"))


def test_rejects_reporting_cycle(acme: SeedData) -> None:
    seed = replace_employee(acme, "e001", manager_id="e004")
    with pytest.raises(SeedError, match="cycle|exactly one"):
        validate(seed)


def test_rejects_second_person_without_manager(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="exactly one"):
        validate(replace_employee(acme, "e005", manager_id=None))


def test_rejects_duplicate_employee_id(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="duplicate employee id e004"):
        validate(replace_employee(acme, "e005", employee_id="e004"))


def test_rejects_duplicate_email(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="duplicate email"):
        validate(replace_employee(acme, "e005", email=by_id(acme, "e006").email))


def test_rejects_real_looking_email_domain(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="e005: email must use the @acme.example domain"):
        validate(replace_employee(acme, "e005", email="liam.chen@gmail.com"))


@pytest.mark.parametrize("bad_id", ["e#1", "", "x" * 65])
def test_rejects_invalid_employee_id(acme: SeedData, bad_id: str) -> None:
    with pytest.raises(SeedError, match="employee_id is (invalid|missing)"):
        validate(replace_employee(acme, "e020", employee_id=bad_id))


def test_rejects_invalid_role(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="role is invalid"):
        validate(replace_employee(acme, "e020", role="admin"))


def test_rejects_invalid_tenant_id(acme: SeedData) -> None:
    tenant = dataclasses.replace(acme.tenant, tenant_id="Acme#1")
    with pytest.raises(SeedError, match="tenant_id is invalid"):
        validate(dataclasses.replace(acme, tenant=tenant))


def test_rejects_float_balance(acme: SeedData) -> None:
    balances = {**by_id(acme, "e005").balances, "SICK": 80.5}
    with pytest.raises(SeedError, match="e005: SICK balance must be an integer"):
        validate(replace_employee(acme, "e005", balances=balances))


def test_rejects_balance_over_policy(acme: SeedData) -> None:
    balances = {**by_id(acme, "e005").balances, "SICK": 8001}
    with pytest.raises(SeedError, match="e005: SICK balance 8001 is over the policy maximum 8000"):
        validate(replace_employee(acme, "e005", balances=balances))


def test_rejects_negative_balance(acme: SeedData) -> None:
    balances = {**by_id(acme, "e005").balances, "PERSONAL": -100}
    with pytest.raises(SeedError, match="e005: PERSONAL balance must not be negative"):
        validate(replace_employee(acme, "e005", balances=balances))


def test_rejects_missing_leave_type(acme: SeedData) -> None:
    balances = {"VACATION": 800, "SICK": 800}
    with pytest.raises(SeedError, match="e005: balances must be exactly"):
        validate(replace_employee(acme, "e005", balances=balances))


def test_rejects_start_date_after_as_of(acme: SeedData) -> None:
    with pytest.raises(SeedError, match="e005: start_date is after"):
        validate(replace_employee(acme, "e005", start_date=date(2027, 1, 1)))


@pytest.mark.parametrize("name", ["../acme", "ACME", "acme/x", ""])
def test_load_seed_rejects_unsafe_tenant_names(name: str) -> None:
    with pytest.raises(SeedError):
        load_seed(name)


# --- who approves the top of the tree --------------------------------------


def test_acme_top_approver_is_the_hr_lead(acme: SeedData) -> None:
    assert acme.tenant.top_approver_id == "e002"
    meta = next(i for i in build_items(acme) if i["SK"] == "META")
    assert meta["top_approver_id"] == "e002"


def test_rejects_unknown_top_approver(acme: SeedData) -> None:
    tenant = dataclasses.replace(acme.tenant, top_approver_id="e999")
    with pytest.raises(SeedError, match="top_approver_id e999 does not exist"):
        validate(dataclasses.replace(acme, tenant=tenant))


def test_rejects_top_approver_without_hr_role(acme: SeedData) -> None:
    tenant = dataclasses.replace(acme.tenant, top_approver_id="e004")
    with pytest.raises(SeedError, match="top_approver_id e004 must have the hr role"):
        validate(dataclasses.replace(acme, tenant=tenant))


# --- team events -----------------------------------------------------------


def test_acme_has_two_team_events_in_2027_and_two_in_2028(acme: SeedData) -> None:
    events = acme.tenant.team_events
    assert len(events) == 4
    assert [e.start.year for e in events] == [2027, 2027, 2028, 2028]
    assert all(e.start.year == e.end.year for e in events)
    assert [e.name for e in events[:2]] == [e.name for e in events[2:]]
    assert {d for e in events for d in e.departments} <= {e.department for e in acme.employees}


def test_tenant_item_carries_team_events(acme: SeedData) -> None:
    meta = next(i for i in build_items(acme) if i["SK"] == "META")
    assert meta["team_events"][:2] == [
        {
            "name": "Platform release freeze",
            "start": "2027-04-12",
            "end": "2027-04-16",
            "departments": ["Engineering"],
        },
        {
            "name": "Quarter-end close",
            "start": "2027-06-28",
            "end": "2027-06-30",
            "departments": ["Sales", "Operations"],
        },
    ]
    assert [e["start"] for e in meta["team_events"][2:]] == ["2028-04-10", "2028-06-26"]


def test_tenant_item_has_no_team_events_when_there_are_none(acme: SeedData) -> None:
    tenant = dataclasses.replace(acme.tenant, team_events=())
    meta = next(
        i for i in build_items(dataclasses.replace(acme, tenant=tenant)) if i["SK"] == "META"
    )
    assert "team_events" not in meta


def test_team_events_are_optional_in_tenant_json() -> None:
    import json
    from pathlib import Path

    from seed.model import TENANTS_DIR, parse_seed

    raw = json.loads((TENANTS_DIR / "acme" / "tenant.json").read_text())
    del raw["team_events"]
    employees = (Path(TENANTS_DIR) / "acme" / "employees.json").read_text()
    assert parse_seed(json.dumps(raw), employees).tenant.team_events == ()


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "", "start": "2027-04-01", "end": "2027-04-02"},
        {"name": "Launch", "start": "2027-04-03", "end": "2027-04-02"},
        {"name": "Launch", "start": "April", "end": "2027-04-02"},
        {"name": "Launch", "start": "2027-04-01", "end": "2027-04-02", "departments": "Sales"},
    ],
)
def test_rejects_malformed_team_events(bad: dict[str, object]) -> None:
    import json

    from seed.model import TENANTS_DIR, parse_seed

    raw = json.loads((TENANTS_DIR / "acme" / "tenant.json").read_text())
    raw["team_events"] = [bad]
    employees = (TENANTS_DIR / "acme" / "employees.json").read_text()
    with pytest.raises(ValueError, match="team event 1"):
        parse_seed(json.dumps(raw), employees)


def test_rejects_a_team_event_for_an_unknown_department(acme: SeedData) -> None:
    event = TeamEvent("Launch", date(2027, 4, 1), date(2027, 4, 2), ("Marketing",))
    tenant = dataclasses.replace(acme.tenant, team_events=(event,))
    with pytest.raises(SeedError, match="unknown department Marketing"):
        validate(dataclasses.replace(acme, tenant=tenant))
