"""Deterministic synthetic load tenants: load01 .. load50, 100 employees each.

The bundles have the same shape as seed/tenants/<t>/ (tenant.json, employees.json,
handbook.md) and are built in memory, never written to the repository. The same
inputs always give the same output, so a rerun of the setup writes nothing new.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from functools import cache
from typing import Any, Final

from seed.model import TENANTS_DIR, SeedData, parse_seed

TENANT_COUNT: Final = 50
EMPLOYEES_PER_TENANT: Final = 100
MANAGERS_PER_TENANT: Final = 5
DAILY_TOKENS: Final = 2_000_000
TENANT_PREFIX: Final = "load"
GENERATOR_SEED: Final = 20261218
TEMPLATE_TENANT: Final = "acme"

FIRST_NAMES: Final = (
    "Ava", "Noah", "Mia", "Liam", "Zoe", "Eli", "Ivy", "Owen", "Nora", "Jude",
    "Ruby", "Finn", "Lena", "Omar", "Maya", "Theo", "Alma", "Hugo", "Iris", "Kian",
)  # fmt: skip
LAST_NAMES: Final = (
    "Archer", "Bishop", "Carver", "Dalton", "Ellis", "Fisher", "Garner", "Harlow",
    "Irving", "Jensen", "Keller", "Lowell", "Mercer", "Nolan", "Osborne", "Parker",
    "Quinn", "Rowan", "Sutton", "Tanner",
)  # fmt: skip
DEPARTMENTS: Final = ("Engineering", "Sales", "Support", "Finance", "Operations")

HR_ID: Final = "e001"
MANAGER_IDS: Final = tuple(f"e{n:03d}" for n in range(2, 2 + MANAGERS_PER_TENANT))
# One manager and one employee per tenant can sign in.
SIGNIN_MANAGER_ID: Final = MANAGER_IDS[0]
SIGNIN_EMPLOYEE_ID: Final = f"e{2 + MANAGERS_PER_TENANT:03d}"


def tenant_id_for(number: int) -> str:
    return f"{TENANT_PREFIX}{number:02d}"


def tenant_ids(count: int = TENANT_COUNT) -> list[str]:
    return [tenant_id_for(n) for n in range(1, count + 1)]


@dataclass(frozen=True)
class LoadTenant:
    tenant_id: str
    tenant_json: str
    employees_json: str
    handbook: str
    signin_ids: tuple[str, ...]

    @property
    def seed(self) -> SeedData:
        return parse_seed(self.tenant_json, self.employees_json)

    @property
    def signin_seed(self) -> SeedData:
        """The same tenant with only the employees who get a Cognito user."""
        full = self.seed
        keep = tuple(e for e in full.employees if e.employee_id in self.signin_ids)
        return SeedData(tenant=full.tenant, employees=keep)


@cache
def _template() -> tuple[dict[str, Any], str]:
    base = TENANTS_DIR / TEMPLATE_TENANT
    raw: dict[str, Any] = json.loads((base / "tenant.json").read_text())
    return raw, (base / "handbook.md").read_text()


def _employees(tenant_id: str, rng: random.Random) -> list[dict[str, Any]]:
    domain = f"{tenant_id}.example"
    people: list[dict[str, Any]] = []
    for n in range(1, EMPLOYEES_PER_TENANT + 1):
        first = rng.choice(FIRST_NAMES)
        last = rng.choice(LAST_NAMES)
        employee_id = f"e{n:03d}"
        if employee_id == HR_ID:
            role, manager_id, department, title = "hr", None, "HR", "HR Lead"
        elif employee_id in MANAGER_IDS:
            role, manager_id, title = "manager", HR_ID, "Team Manager"
            department = DEPARTMENTS[MANAGER_IDS.index(employee_id) % len(DEPARTMENTS)]
        else:
            role, title = "employee", "Team Member"
            manager_id = MANAGER_IDS[n % len(MANAGER_IDS)]
            department = DEPARTMENTS[MANAGER_IDS.index(manager_id) % len(DEPARTMENTS)]
        # Hours x 100, in whole 4 hour steps, at most the smallest yearly grant of the template.
        balances = {
            "VACATION": rng.randrange(2, 31) * 400,
            "SICK": rng.randrange(0, 21) * 400,
            "PERSONAL": rng.randrange(0, 5) * 400,
        }
        people.append(
            {
                "employee_id": employee_id,
                "name": f"{first} {last}",
                "email": f"{first.lower()}.{last.lower()}.{n}@{domain}",
                "role": role,
                "department": department,
                "title": title,
                "manager_id": manager_id,
                "start_date": f"{rng.randrange(2016, 2026)}-{rng.randrange(1, 13):02d}-"
                f"{rng.randrange(1, 29):02d}",
                "balances": balances,
            }
        )
    return people


def _handbook(template: str, name: str, tenant_id: str, hr_name: str) -> str:
    text = template.replace(
        "the HR Lead, Priya Raman, or the HR Generalist, Daniel Okafor", f"the HR Lead, {hr_name}"
    )
    text = text.replace("hr@acme.example", f"hr@{tenant_id}.example")
    return text.replace("Acme Corp", name).replace("Acme", name)


def build_tenant(number: int) -> LoadTenant:
    tenant_id = tenant_id_for(number)
    rng = random.Random(f"{GENERATOR_SEED}:{tenant_id}")
    raw, template = _template()
    name = f"Load {number:02d} Corp"
    tenant = {
        **raw,
        "tenant_id": tenant_id,
        "name": name,
        "email_domain": f"{tenant_id}.example",
        "top_approver_id": HR_ID,
        "budget": {"daily_tokens": DAILY_TOKENS},
    }
    people = _employees(tenant_id, rng)
    hr_name = str(people[0]["name"])
    return LoadTenant(
        tenant_id=tenant_id,
        tenant_json=json.dumps(tenant, indent=2, sort_keys=True),
        employees_json=json.dumps(people, indent=2),
        handbook=_handbook(template, name, tenant_id, hr_name),
        signin_ids=(SIGNIN_EMPLOYEE_ID, SIGNIN_MANAGER_ID),
    )


def build_tenants(count: int = TENANT_COUNT) -> list[LoadTenant]:
    return [build_tenant(n) for n in range(1, count + 1)]
