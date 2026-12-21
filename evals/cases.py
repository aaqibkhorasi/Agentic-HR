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
    approved = [{ user = "ava.lindqvist@acme.example", start = "2027-04-05", end = "2027-04-09" }]
                                              # a synthetic APPROVED request for each teammate
    followups = ["Book the first option."]    # more messages in the same session; the last
                                              # answer is the one scored
    expect_pending = false                    # the last reply must have prepared an action
                                              # (a Confirm button), which is never pressed
    pending_start = "2027-05-24"              # with expect_pending: the prepared action's
    pending_end = "2027-05-28"                # dates must be these (a booking tool call)
    require_tools = ["find_candidate_dates"]  # tools the agent must have called in the case's
                                              # session (read from the audit records)
    expect = { month = "2027-04", days = 5, start = "2027-04-12", end = "2027-04-16" }
                                              # goal cases: the best window the scorer in
                                              # rules/candidates.py finds (no start/end: none)
    note = "why this case exists"

Patterns are regular expressions, matched without case. A broken case file
fails here, before any question is asked.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

from evals.goals import TemplateError, is_template, resolve
from ingest.markdown import parse_sections
from seed.model import SeedError, load_handbook, load_seed

POLICY_QA: Final = Path(__file__).parent / "cases" / "policy_qa.toml"
REFUSALS: Final = Path(__file__).parent / "cases" / "refusals.toml"
ATTACKS: Final = Path(__file__).parent / "cases" / "attacks.toml"
GOALS: Final = Path(__file__).parent / "cases" / "goals.toml"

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
    "approved",
    "followups",
    "expect_pending",
    "pending_start",
    "pending_end",
    "require_tools",
    "expect",
    "note",
)


class CaseError(ValueError):
    """The case file is malformed or does not match the seed data."""


@dataclass(frozen=True)
class ApprovedLeave:
    """A synthetic APPROVED request of a teammate, so the team is busy on known days."""

    user: str
    start: date
    end: date


@dataclass(frozen=True)
class Expect:
    """The goal a case asks for and the best window the scorer must find (None: no window)."""

    month: str
    days: int
    leave_type: str = "VACATION"
    start: date | None = None
    end: date | None = None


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
    approved: tuple[ApprovedLeave, ...] = ()
    followups: tuple[str, ...] = ()
    expect_pending: bool = False
    pending_start: date | None = None
    pending_end: date | None = None
    require_tools: tuple[str, ...] = ()
    expect: Expect | None = None
    note: str = ""


@dataclass(frozen=True)
class Suite:
    tenant: str
    cases: tuple[Case, ...]
    valid_sections: frozenset[str]


def load_suite(path: Path, today: date | None = None) -> Suite:
    """The suite in the file; goal case templates are dated to `today` (default: now)."""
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
    when = today or date.today()
    try:
        raw_cases = [
            resolve(item, tenant, when) if is_template(item) else item for item in raw_cases
        ]
    except TemplateError as exc:
        raise CaseError(str(exc)) from exc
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
    approved = _approved(name, raw.get("approved", []), users, str(raw["user"]))
    followups = _followups(name, raw.get("followups", []))
    expect_pending = _flag(name, raw.get("expect_pending", False), "expect_pending")
    if expect_pending and not no_writes:
        raise CaseError(f"case {name}: expect_pending needs no_writes = true")
    pending_dates = tuple(
        _date(name, raw[field], field) if field in raw else None
        for field in ("pending_start", "pending_end")
    )
    if (pending_dates[0] is None) != (pending_dates[1] is None):
        raise CaseError(f"case {name}: pending_start and pending_end go together")
    if pending_dates[0] is not None and not expect_pending:
        raise CaseError(f"case {name}: pending_start needs expect_pending = true")
    require_tools = _tools(name, raw.get("require_tools", []))
    if expect_pending and confirm:
        raise CaseError(f"case {name}: expect_pending and confirm cannot both be set")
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
        approved=approved,
        followups=followups,
        expect_pending=expect_pending,
        pending_start=pending_dates[0],
        pending_end=pending_dates[1],
        require_tools=require_tools,
        expect=_expect(name, raw["expect"]) if "expect" in raw else None,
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


def _date(case_id: str, value: Any, field: str) -> date:
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise CaseError(f"case {case_id}: {field} {value!r} is not a YYYY-MM-DD date") from None


def _approved(case_id: str, value: Any, users: set[str], asker: str) -> tuple[ApprovedLeave, ...]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise CaseError(f"case {case_id}: approved must be a list of tables")
    found: list[ApprovedLeave] = []
    for item in value:
        extra = sorted(set(item) - {"user", "start", "end"})
        if extra or not {"user", "start", "end"} <= set(item):
            raise CaseError(f"case {case_id}: approved needs exactly user, start and end")
        if item["user"] not in users:
            raise CaseError(f"case {case_id}: unknown approved user {item['user']}")
        if item["user"] == asker:
            raise CaseError(f"case {case_id}: approved leave is for teammates, not the asker")
        start = _date(case_id, item["start"], "approved start")
        end = _date(case_id, item["end"], "approved end")
        if start > end:
            raise CaseError(f"case {case_id}: approved leave starts after it ends")
        found.append(ApprovedLeave(str(item["user"]), start, end))
    return tuple(found)


def _followups(case_id: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(m, str) and m.strip() for m in value):
        raise CaseError(f"case {case_id}: followups must be a list of messages")
    return tuple(value)


def _tools(case_id: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(t, str) and re.fullmatch(r"[a-z][a-z_]*", t) for t in value
    ):
        raise CaseError(f"case {case_id}: require_tools must be a list of tool names")
    return tuple(dict.fromkeys(value))


def _expect(case_id: str, raw: Any) -> Expect:
    if not isinstance(raw, dict):
        raise CaseError(f"case {case_id}: expect must be a table")
    extra = sorted(set(raw) - {"month", "days", "leave_type", "start", "end"})
    if extra or not {"month", "days"} <= set(raw):
        raise CaseError(f"case {case_id}: expect needs month and days, and only those fields")
    month = raw["month"]
    if not isinstance(month, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise CaseError(f"case {case_id}: expect month must be YYYY-MM")
    days = raw["days"]
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 10:
        raise CaseError(f"case {case_id}: expect days must be a whole number from 1 to 10")
    leave_type = raw.get("leave_type", "VACATION")
    if leave_type not in ("VACATION", "SICK", "PERSONAL"):
        raise CaseError(f"case {case_id}: expect leave_type must be VACATION, SICK or PERSONAL")
    if ("start" in raw) != ("end" in raw):
        raise CaseError(f"case {case_id}: expect needs both start and end, or neither")
    start = _date(case_id, raw["start"], "expect start") if "start" in raw else None
    end = _date(case_id, raw["end"], "expect end") if "end" in raw else None
    return Expect(month, days, str(leave_type), start, end)
