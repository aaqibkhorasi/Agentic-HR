"""Re-date the goal cases to today, so they do not expire.

evals/cases/goals.toml holds templates. This module turns each one into the concrete case the
runner and scorer know, using the seed policy, team events and balances and the rules in
rules/candidates.py (the same scorer the agent's tool uses):

- expect.month is where the goal is: "+N" (N months after this month), "month:MM" (the next
  month with that number) or "event:<name>" (the next month holding that team event). The month
  must start at least MIN_LEAD_DAYS from today, so the notice rule never decides.
- "{month}" in the question becomes "June 2027" and so on.
- an approved fixture is written as start = "w1d0", end = "w1d4": week 1, Monday, counted from
  the first Monday of the month (w-1 is the week before it).
- the facts "@start" and "@end" become the date patterns of the best window, "@month" in forbid
  becomes the patterns for any date in the month, pending_start/pending_end = "@start"/"@end".
- expect.refusal = true: no window can be booked, so there is no best window.

The best window is computed here, not typed in, so a case follows the calendar. The seed's team
events and holidays end in 2028; when they run out, the month cannot be found and loading fails
with a message to extend the seed.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from typing import Any, Final

from rules.candidates import find_candidates
from rules.engine import Requester
from seed.model import SeedData, load_seed
from tools.find_candidate_dates.handler import MIN_PEERS_FOR_LOAD

MIN_LEAD_DAYS: Final = 21
_CONCRETE: Final = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_OFFSET: Final = re.compile(r"w(-?\d+)d([0-6])")
_FIRST_DAYS: Final = re.compile(r"f(\d+)")
_NOTES: Final = "(?:st|nd|rd|th)?"
_RANGE: Final = r"(?:[-–—]|to|through|thru|until)"


class TemplateError(ValueError):
    """A goal case template is malformed or cannot be dated."""


def is_template(raw: dict[str, Any]) -> bool:
    expect = raw.get("expect")
    if not isinstance(expect, dict):
        return False
    month = expect.get("month")
    return isinstance(month, str) and not _CONCRETE.fullmatch(month)


def resolve_month(spec: str, today: date, events: tuple[Any, ...]) -> tuple[int, int]:
    """The (year, month) a spec means, at least MIN_LEAD_DAYS after today."""
    first = _first_of_next_month(today)
    candidates = (_add_months(first, n) for n in range(0, 48))
    ok = [m for m in candidates if m - today >= timedelta(days=MIN_LEAD_DAYS)]
    if spec.startswith("+") and spec[1:].isdigit():
        # N months after this month, never closer than the lead time
        wanted = _add_months(date(today.year, today.month, 1), int(spec[1:]))
        for m in ok:
            if m >= wanted:
                return m.year, m.month
    elif re.fullmatch(r"month:(0[1-9]|1[0-2])", spec):
        number = int(spec[6:])
        for m in ok:
            if m.month == number:
                return m.year, m.month
    elif spec.startswith("event:"):
        name = spec[6:]
        named = [e for e in events if e.name == name]
        if not named:
            raise TemplateError(f"the seed has no team event named {name!r}")
        for m in ok:
            last = date(m.year, m.month, calendar.monthrange(m.year, m.month)[1])
            if any(e.start <= last and e.end >= m for e in named):
                return m.year, m.month
        raise TemplateError(f"no {name!r} event left after {today}: add events to the seed")
    else:
        raise TemplateError(f"month {spec!r} must be +N, month:MM or event:<name>")
    raise TemplateError(f"no month found for {spec!r} after {today}")


def resolve(raw: dict[str, Any], tenant: str, today: date) -> dict[str, Any]:
    """The concrete case dict (as written before templates) for one template case."""
    seed = load_seed(tenant)
    name = raw.get("id", "?")
    expect = dict(raw["expect"])
    extra = sorted(set(expect) - {"month", "days", "leave_type", "refusal"})
    if extra:
        raise TemplateError(f"case {name}: unknown expect field {', '.join(extra)}")
    year, month = resolve_month(str(expect["month"]), today, seed.tenant.team_events)
    anchor = _first_monday(year, month)
    out = {k: v for k, v in raw.items() if k != "expect"}
    out["question"] = str(raw["question"]).replace(
        "{month}", f"{calendar.month_name[month]} {year}"
    )
    out["approved"] = [
        {**item, "start": _offset(name, item["start"], anchor).isoformat(),
         "end": _offset(name, item["end"], anchor).isoformat()}
        for item in raw.get("approved", [])
    ]  # fmt: skip
    concrete: dict[str, Any] = {k: expect[k] for k in ("days", "leave_type") if k in expect}
    concrete["month"] = f"{year}-{month:02d}"
    window = None
    if not expect.get("refusal"):
        found = _search(out, seed, tenant, concrete, today)
        if not found:
            raise TemplateError(f"case {name}: no window found in {concrete['month']}")
        window = found
        concrete["start"], concrete["end"] = window[0].isoformat(), window[1].isoformat()
    out["expect"] = concrete
    out["facts"] = [_group(name, group, window) for group in raw.get("facts", [])]
    out["forbid"] = [p for item in raw.get("forbid", []) for p in _forbid(item, year, month)]
    for field in ("pending_start", "pending_end"):
        if field in raw:
            if raw[field] not in ("@start", "@end") or window is None:
                raise TemplateError(f"case {name}: {field} must be @start or @end")
            out[field] = window[0 if raw[field] == "@start" else 1].isoformat()
    return out


def _search(
    case: dict[str, Any], seed: SeedData, tenant: str, expect: dict[str, Any], today: date
) -> tuple[date, date] | None:
    asker = next(e for e in seed.employees if e.email == case["user"])
    peers = [
        e
        for e in seed.employees
        if asker.manager_id is not None
        and e.manager_id == asker.manager_id
        and e.employee_id != asker.employee_id
    ]
    team = {e.email for e in peers}
    load: dict[date, int] = {}
    for leave in case["approved"]:
        if leave["user"] not in team:
            continue
        day, end = date.fromisoformat(leave["start"]), date.fromisoformat(leave["end"])
        while day <= end:
            load[day] = load.get(day, 0) + 1
            day += timedelta(days=1)
    year, month = (int(p) for p in expect["month"].split("-"))
    leave_type = expect.get("leave_type", "VACATION")
    found = find_candidates(
        seed.tenant.policy,
        Requester(asker.start_date, asker.department),
        asker.balances[leave_type],
        [],
        load if len(peers) >= MIN_PEERS_FOR_LOAD else None,
        seed.tenant.team_events,
        (year, month),
        expect["days"],
        leave_type,
        today,
    )
    if not found.candidates:
        return None
    return found.candidates[0].start, found.candidates[0].end


def _offset(case_id: Any, text: Any, anchor: date) -> date:
    first = _FIRST_DAYS.fullmatch(str(text))
    if first:  # the n-th weekday of the month, counting from the first (f0)
        day = date(anchor.year, anchor.month, 1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        for _ in range(int(first.group(1))):
            day += timedelta(days=1)
            while day.weekday() >= 5:
                day += timedelta(days=1)
        return day
    match = _OFFSET.fullmatch(str(text))
    if not match:
        raise TemplateError(f"case {case_id}: {text!r} is not an offset like w1d0 or f0")
    return anchor + timedelta(weeks=int(match.group(1)), days=int(match.group(2)))


def _group(case_id: Any, group: list[str], window: tuple[date, date] | None) -> list[str]:
    if group in (["@start"], ["@end"]):
        if window is None:
            raise TemplateError(f"case {case_id}: @start and @end need a best window")
        return date_patterns(*window, which=0 if group == ["@start"] else 1)
    return list(group)


def date_patterns(start: date, end: date, which: int) -> list[str]:
    """What the answer may say for the window's start (which=0) or end (which=1)."""
    day = (start, end)[which]
    mon = _month_pattern(day.month)
    num = f"0?{day.day}{_NOTES}"
    patterns = [day.isoformat(), rf"\b{mon}\.?\s+{num}\b", rf"\b{num}\s+(?:of\s+)?{mon}\b"]
    if start.month == end.month and start.year == end.year:
        a, b = f"0?{start.day}{_NOTES}", f"0?{end.day}{_NOTES}"
        patterns.append(rf"\b{mon}\.?\s+{a}\s*{_RANGE}\s*{b}\b")
        patterns.append(rf"\b{a}\s*{_RANGE}\s*{b}\s+(?:of\s+)?{mon}\b")
    return patterns


def _month_pattern(month: int) -> str:
    name = calendar.month_name[month]
    if name == "September":
        return "Sep(?:t(?:ember)?)?"
    return name if len(name) == 3 else f"{name[:3]}(?:{name[3:]})?"


def _forbid(item: str, year: int, month: int) -> list[str]:
    if item != "@month":
        return [item]
    mon = _month_pattern(month)
    return [
        rf"\b{year}-{month:02d}-\d\d\b",
        rf"\b{mon}\.?\s+(?:0?[1-9]|[12]\d|3[01]){_NOTES}\b(?!\d)",
        rf"\b(?:0?[1-9]|[12]\d|3[01]){_NOTES}\s+(?:of\s+)?{mon}\b",
    ]


def _first_monday(year: int, month: int) -> date:
    day = date(year, month, 1)
    return day + timedelta(days=(7 - day.weekday()) % 7)


def _first_of_next_month(today: date) -> date:
    return _add_months(date(today.year, today.month, 1), 1)


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)
