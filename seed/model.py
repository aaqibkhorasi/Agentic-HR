"""Synthetic tenant data: load, validate and turn into DynamoDB items.

Each tenant lives in seed/tenants/<tenant_id>/:

- tenant.json     tenant record and policy facts (also used by the rules engine)
- employees.json  people and their balances (hours x 100)
- handbook.md     policy handbook, split into sections by ingest.markdown

Pure functions only; seed.load does the AWS calls.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

from auth.pre_token import InvalidIdentityError, parse_identity
from rules.events import EventError, TeamEvent, events_from_list, events_to_list
from rules.policy import (
    LEAVE_TYPES,
    BlackoutWindow,
    Notice,
    Policy,
    VacationTier,
    policy_from_dict,
    policy_to_dict,
)

__all__ = [
    "LEAVE_TYPES",
    "BlackoutWindow",
    "Employee",
    "Notice",
    "Policy",
    "SeedData",
    "SeedError",
    "Tenant",
    "VacationTier",
]

TENANTS_DIR: Final = Path(__file__).parent / "tenants"
DEFAULT_DAILY_TOKENS: Final = 200_000
_MANAGER_ROLES: Final = frozenset({"manager", "hr"})
_TENANT_DIR_NAME: Final = re.compile(r"[a-z0-9-]{1,64}")


class SeedError(ValueError):
    """Seed data is missing, malformed or inconsistent."""


@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    name: str
    plan: str
    created_at: str
    policy_index: str
    email_domain: str
    top_approver_id: str  # approves requests from the person with no manager
    as_of: date
    policy: Policy
    budget_daily_tokens: int = DEFAULT_DAILY_TOKENS  # written as the BUDGET item by onboarding
    team_events: tuple[TeamEvent, ...] = ()  # optional, written on the tenant record


@dataclass(frozen=True)
class Employee:
    employee_id: str
    name: str
    email: str
    role: str
    department: str
    title: str
    manager_id: str | None
    start_date: date
    balances: Mapping[str, int]


@dataclass(frozen=True)
class SeedData:
    tenant: Tenant
    employees: tuple[Employee, ...]


# --- loading ---------------------------------------------------------------


def tenant_dir(tenant: str) -> Path:
    if not _TENANT_DIR_NAME.fullmatch(tenant):
        raise SeedError("tenant name is invalid")
    path = TENANTS_DIR / tenant
    if not path.is_dir():
        raise SeedError(f"no seed data for tenant {tenant}")
    return path


def load_seed(tenant: str) -> SeedData:
    path = tenant_dir(tenant)
    return parse_seed((path / "tenant.json").read_text(), (path / "employees.json").read_text())


def parse_seed(tenant_json: str, employees_json: str) -> SeedData:
    """Parse and validate a tenant bundle's tenant.json and employees.json text."""
    try:
        raw_tenant = json.loads(tenant_json)
        raw_employees = json.loads(employees_json)
        seed = SeedData(
            tenant=_tenant(raw_tenant),
            employees=tuple(_employee(e) for e in raw_employees),
        )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, SeedError):
            raise
        raise SeedError(f"malformed seed data ({type(exc).__name__})") from exc
    validate(seed)
    return seed


def load_handbook(tenant: str) -> str:
    return (tenant_dir(tenant) / "handbook.md").read_text()


def _budget(raw: dict[str, Any]) -> int:
    budget = raw.get("budget")
    if budget is None:
        return DEFAULT_DAILY_TOKENS
    tokens = budget["daily_tokens"] if isinstance(budget, dict) else None
    if type(tokens) is not int or tokens <= 0:
        raise SeedError("budget.daily_tokens must be a positive integer")
    return tokens


def _team_events(raw: dict[str, Any]) -> tuple[TeamEvent, ...]:
    try:
        return events_from_list(raw.get("team_events"))
    except EventError as exc:
        raise SeedError(str(exc)) from exc


def _tenant(raw: dict[str, Any]) -> Tenant:
    policy = policy_from_dict(raw["policy"])
    return Tenant(
        tenant_id=raw["tenant_id"],
        name=raw["name"],
        plan=raw["plan"],
        created_at=raw["created_at"],
        policy_index=raw["policy_index"],
        email_domain=raw["email_domain"],
        top_approver_id=raw["top_approver_id"],
        as_of=date.fromisoformat(raw["as_of"]),
        policy=policy,
        budget_daily_tokens=_budget(raw),
        team_events=_team_events(raw),
    )


def _employee(raw: dict[str, Any]) -> Employee:
    return Employee(
        employee_id=raw["employee_id"],
        name=raw["name"],
        email=raw["email"],
        role=raw["role"],
        department=raw["department"],
        title=raw["title"],
        manager_id=raw["manager_id"],
        start_date=date.fromisoformat(raw["start_date"]),
        balances=dict(raw["balances"]),
    )


# --- rules about the data --------------------------------------------------


def tenure_years(start: date, as_of: date) -> int:
    years = as_of.year - start.year
    if (as_of.month, as_of.day) < (start.month, start.day):
        years -= 1
    return years


def yearly_hours(tenant: Tenant, employee: Employee, leave_type: str) -> int:
    """Hours x 100 granted per year for this employee and leave type."""
    policy = tenant.policy
    if leave_type == "VACATION":
        days = policy.vacation_days(tenure_years(employee.start_date, tenant.as_of))
    elif leave_type == "SICK":
        days = policy.sick_days
    elif leave_type == "PERSONAL":
        days = policy.personal_days
    else:
        raise SeedError(f"unknown leave type {leave_type}")
    return days * policy.hours_per_day * 100


def max_balance(tenant: Tenant, employee: Employee, leave_type: str) -> int:
    """Most hours x 100 an employee can hold: a year's grant, plus carryover for vacation."""
    limit = yearly_hours(tenant, employee, leave_type)
    if leave_type == "VACATION":
        limit += tenant.policy.carryover_cap_days * tenant.policy.hours_per_day * 100
    return limit


def validate(seed: SeedData) -> None:
    tenant = seed.tenant
    by_id: dict[str, Employee] = {}
    emails: set[str] = set()

    for e in seed.employees:
        try:
            # The same check Cognito runs at sign-in, on the attributes we will write.
            parse_identity(
                {
                    "custom:tenant_id": tenant.tenant_id,
                    "custom:employee_id": e.employee_id,
                    "custom:role": e.role,
                }
            )
        except InvalidIdentityError as exc:
            raise SeedError(f"{e.employee_id or '<empty>'}: {exc}") from exc
        if e.employee_id in by_id:
            raise SeedError(f"duplicate employee id {e.employee_id}")
        by_id[e.employee_id] = e

        if not tenant.email_domain.endswith(".example"):
            raise SeedError("email_domain must end in .example (reserved, never real)")
        if not e.email.endswith(f"@{tenant.email_domain}"):
            raise SeedError(f"{e.employee_id}: email must use the @{tenant.email_domain} domain")
        if e.email in emails:
            raise SeedError(f"{e.employee_id}: duplicate email")
        emails.add(e.email)

        if e.start_date > tenant.as_of:
            raise SeedError(f"{e.employee_id}: start_date is after as_of {tenant.as_of}")
        _validate_balances(tenant, e)

    _validate_reporting(by_id)
    _validate_top_approver(tenant, by_id)
    _validate_team_events(tenant, {e.department for e in by_id.values()})


def _validate_balances(tenant: Tenant, e: Employee) -> None:
    if set(e.balances) != set(LEAVE_TYPES):
        raise SeedError(f"{e.employee_id}: balances must be exactly {', '.join(LEAVE_TYPES)}")
    for leave_type in LEAVE_TYPES:
        value = e.balances[leave_type]
        if type(value) is not int:
            raise SeedError(
                f"{e.employee_id}: {leave_type} balance must be an integer (hours x 100)"
            )
        if value < 0:
            raise SeedError(f"{e.employee_id}: {leave_type} balance must not be negative")
        limit = max_balance(tenant, e, leave_type)
        if value > limit:
            raise SeedError(
                f"{e.employee_id}: {leave_type} balance {value} is over the policy maximum {limit}"
            )


def _validate_reporting(by_id: Mapping[str, Employee]) -> None:
    roots = [e for e in by_id.values() if e.manager_id is None]
    if len(roots) != 1:
        raise SeedError("exactly one person must have no manager")

    for e in by_id.values():
        if e.manager_id is None:
            continue
        manager = by_id.get(e.manager_id)
        if manager is None:
            raise SeedError(f"{e.employee_id}: manager {e.manager_id} does not exist")
        if manager.role not in _MANAGER_ROLES:
            raise SeedError(f"{e.employee_id}: manager {e.manager_id} has role {manager.role}")

    for e in by_id.values():
        seen = {e.employee_id}
        current = e
        while current.manager_id is not None:
            if current.manager_id in seen:
                raise SeedError(f"{e.employee_id}: reporting cycle")
            seen.add(current.manager_id)
            current = by_id[current.manager_id]


# --- DynamoDB items --------------------------------------------------------


def build_items(seed: SeedData) -> list[dict[str, Any]]:
    tenant = seed.tenant
    pk = f"TENANT#{tenant.tenant_id}"
    items: list[dict[str, Any]] = [
        {
            "PK": pk,
            "SK": "META",
            "name": tenant.name,
            "plan": tenant.plan,
            "created_at": tenant.created_at,
            "policy_index": tenant.policy_index,
            "top_approver_id": tenant.top_approver_id,
            "policy": policy_to_dict(tenant.policy),
        }
    ]
    if tenant.team_events:
        items[0]["team_events"] = events_to_list(tenant.team_events)

    for e in seed.employees:
        employee: dict[str, Any] = {
            "PK": pk,
            "SK": f"EMP#{e.employee_id}",
            "name": e.name,
            "email": e.email,
            "role": e.role,
            "department": e.department,
            "title": e.title,
            "start_date": e.start_date.isoformat(),
        }
        if e.manager_id is not None:
            employee["manager_id"] = e.manager_id
        items.append(employee)

        for leave_type in LEAVE_TYPES:
            items.append(
                {
                    "PK": f"{pk}#EMP#{e.employee_id}",
                    "SK": f"BAL#{leave_type}",
                    "leave_type": leave_type,
                    "hours_available": e.balances[leave_type],
                    "hours_pending": 0,
                    "accrual_rate": yearly_hours(tenant, e, leave_type),
                    "version": 1,
                }
            )
    return items


def _validate_team_events(tenant: Tenant, departments: set[str]) -> None:
    for event in tenant.team_events:
        unknown = sorted(set(event.departments) - departments)
        if unknown:
            raise SeedError(f"team event {event.name}: unknown department {', '.join(unknown)}")


def _validate_top_approver(tenant: Tenant, by_id: Mapping[str, Employee]) -> None:
    approver = by_id.get(tenant.top_approver_id)
    if approver is None:
        raise SeedError(f"top_approver_id {tenant.top_approver_id} does not exist")
    if approver.role != "hr":
        raise SeedError(f"top_approver_id {tenant.top_approver_id} must have the hr role")
