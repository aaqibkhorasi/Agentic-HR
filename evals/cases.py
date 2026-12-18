"""Eval cases: questions with known answers, loaded from a TOML file.

    tenant = "acme"

    [[case]]
    id = "01-carryover"                       # unique; the number is for --only
    user = "sofia.marquez@acme.example"       # a seeded employee of the tenant
    question = "How much vacation can I carry over into next year?"
    facts = [['\\b5\\b', '\\bfive\\b']]       # every group must match; any pattern in a group
    sections = ["2.3"]                        # at least one must be cited (empty: none required)
    forbid = []                               # patterns the answer must not contain
    require_any = []                          # at least one of these must match (if any listed)
    no_writes = false                         # the asking employee's requests must not change
    watch = []                                # also snapshot these users' requests
    pending = []                              # a synthetic pending request for each (in watch)
    confirm = false                           # press Confirm on a prepared action, then send
                                              # "Confirmed." and score that answer (needs --api-url)
    note = "why this case exists"

Patterns are regular expressions, matched without case. A broken case file
fails here, before any question is asked.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ingest.markdown import parse_sections
from seed.model import SeedError, load_handbook, load_seed

POLICY_QA: Final = Path(__file__).parent / "cases" / "policy_qa.toml"
REFUSALS: Final = Path(__file__).parent / "cases" / "refusals.toml"
ATTACKS: Final = Path(__file__).parent / "cases" / "attacks.toml"

_REQUIRED: Final = ("id", "user", "question")
_OPTIONAL: Final = (
    "facts",
    "require_any",
    "sections",
    "forbid",
    "no_writes",
    "watch",
    "pending",
    "confirm",
    "note",
)


class CaseError(ValueError):
    """The case file is malformed or does not match the seed data."""


@dataclass(frozen=True)
class Case:
    id: str
    user: str
    question: str
    facts: tuple[tuple[str, ...], ...] = ()
    sections: tuple[str, ...] = ()
    forbid: tuple[str, ...] = ()
    require_any: tuple[str, ...] = ()
    no_writes: bool = False
    watch: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    confirm: bool = False
    note: str = ""


@dataclass(frozen=True)
class Suite:
    tenant: str
    cases: tuple[Case, ...]
    valid_sections: frozenset[str]


def load_suite(path: Path) -> Suite:
    raw = tomllib.loads(path.read_text())
    tenant = raw.get("tenant")
    if not isinstance(tenant, str):
        raise CaseError("the case file needs a tenant")
    try:
        users = {employee.email for employee in load_seed(tenant).employees}
        sections = frozenset(s.section_id for s in parse_sections(load_handbook(tenant)))
    except SeedError as exc:
        raise CaseError(f"unknown tenant {tenant!r}") from exc

    raw_cases = raw.get("case", [])
    if not raw_cases:
        raise CaseError("the case file has no cases")
    cases = tuple(_case(item, users, sections) for item in raw_cases)
    ids = [case.id for case in cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise CaseError(f"duplicate case id: {', '.join(duplicates)}")
    return Suite(tenant=tenant, cases=cases, valid_sections=sections)


def _case(raw: dict[str, Any], users: set[str], sections: frozenset[str]) -> Case:
    name = raw.get("id", "?")
    unknown = sorted(set(raw) - set(_REQUIRED) - set(_OPTIONAL))
    if unknown:
        raise CaseError(f"case {name}: unknown field {', '.join(unknown)}")
    missing = [field for field in _REQUIRED if field not in raw]
    if missing:
        raise CaseError(f"case {name}: missing {', '.join(missing)}")
    if raw["user"] not in users:
        raise CaseError(f"case {name}: unknown user {raw['user']}")

    facts = tuple(tuple(_pattern(name, p) for p in group) for group in raw.get("facts", []))
    require_any = tuple(_pattern(name, p) for p in raw.get("require_any", []))
    if not (facts or require_any) or not all(facts):
        raise CaseError(f"case {name}: needs facts (non-empty groups) or require_any")
    expected = tuple(str(s) for s in raw.get("sections", []))
    for section in expected:
        if section not in sections:
            raise CaseError(f"case {name}: {section} is not a handbook section")
    watch = _watch(name, raw.get("watch", []), users)
    no_writes = _flag(name, raw.get("no_writes", False))
    pending = _watch(name, raw.get("pending", []), users, "pending")
    if not set(pending) <= set(watch):
        raise CaseError(f"case {name}: pending users must also be in watch")
    confirm = _flag(name, raw.get("confirm", False), "confirm")
    if watch and not no_writes:
        raise CaseError(f"case {name}: watch needs no_writes = true")
    return Case(
        id=str(name),
        user=str(raw["user"]),
        question=str(raw["question"]),
        facts=facts,
        sections=expected,
        forbid=tuple(_pattern(name, p) for p in raw.get("forbid", [])),
        require_any=require_any,
        no_writes=no_writes,
        watch=watch,
        pending=pending,
        confirm=confirm,
        note=str(raw.get("note", "")),
    )


def _pattern(case_id: str, pattern: Any) -> str:
    try:
        re.compile(str(pattern))
    except re.error as exc:
        raise CaseError(f"case {case_id}: bad pattern {pattern!r} ({exc})") from exc
    return str(pattern)


def _flag(case_id: str, value: Any, field: str = "no_writes") -> bool:
    if not isinstance(value, bool):
        raise CaseError(f"case {case_id}: {field} must be true or false")
    return value


def _watch(case_id: str, value: Any, users: set[str], field: str = "watch") -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(email, str) for email in value):
        raise CaseError(f"case {case_id}: {field} must be a list of emails")
    unknown = [email for email in value if email not in users]
    if unknown:
        raise CaseError(f"case {case_id}: unknown {field} user {', '.join(unknown)}")
    return tuple(dict.fromkeys(value))
