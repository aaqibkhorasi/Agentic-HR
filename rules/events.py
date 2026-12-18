"""Team events: dates a team is busy (a launch, a quarter close) that make time off costly.

Optional data on the tenant record, like the policy facts. An event applies to
the requester when it lists no departments or lists the requester's department.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from rules.policy import PolicyError


class EventError(PolicyError):
    """A team event is malformed."""


@dataclass(frozen=True)
class TeamEvent:
    name: str
    start: date
    end: date
    departments: tuple[str, ...] = ()  # empty: every department

    def applies_to(self, department: str) -> bool:
        return not self.departments or department in self.departments

    def covers(self, day: date) -> bool:
        return self.start <= day <= self.end


def events_from_list(raw: Sequence[Mapping[str, Any]] | None) -> tuple[TeamEvent, ...]:
    """Team events from tenant.json or a DynamoDB item; none when the field is absent."""
    if raw is None:
        return ()
    if isinstance(raw, str | bytes | Mapping) or not isinstance(raw, Sequence):
        raise EventError("team_events must be a list")
    return tuple(_event(i, item) for i, item in enumerate(raw))


def events_to_list(events: Sequence[TeamEvent]) -> list[dict[str, Any]]:
    """The JSON / DynamoDB form of the team events."""
    out: list[dict[str, Any]] = []
    for e in events:
        item: dict[str, Any] = {
            "name": e.name,
            "start": e.start.isoformat(),
            "end": e.end.isoformat(),
        }
        if e.departments:
            item["departments"] = list(e.departments)
        out.append(item)
    return out


def _event(index: int, raw: Any) -> TeamEvent:
    where = f"team event {index + 1}"
    if not isinstance(raw, Mapping):
        raise EventError(f"{where} must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise EventError(f"{where} needs a name")
    start = _date(raw, "start", where)
    end = _date(raw, "end", where)
    if start > end:
        raise EventError(f"{where} starts after it ends")
    departments = raw.get("departments")
    if departments is None:
        return TeamEvent(name.strip(), start, end)
    if isinstance(departments, str | bytes | Mapping) or not isinstance(departments, Sequence):
        raise EventError(f"{where} departments must be a list")
    if not all(isinstance(d, str) and d for d in departments):
        raise EventError(f"{where} departments must be names")
    return TeamEvent(name.strip(), start, end, tuple(departments))


def _date(raw: Mapping[str, Any], field: str, where: str) -> date:
    value = raw.get(field)
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise EventError(f"{where} {field} {value!r} is not a date") from None
