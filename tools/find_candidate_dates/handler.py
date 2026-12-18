"""find_candidate_dates tool: the best windows of time off in a month, ranked by team load.

Everyone may call it, for themselves only. Arguments: month (YYYY-MM), days (1 to 10 business
days) and leave_type (default VACATION). Identity comes only from the interceptor's headers.

The rules engine checks every window (see rules/candidates.py), so only bookable windows are
offered. The team is the caller's peers (same manager) and the manager. Others' time off
reaches the answer only as counts per day; no name, id or request id of another person is
read into the reply. One audit record per call holds the inputs and counts only.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from boto3.dynamodb.conditions import Key

from auth.pre_token import Identity
from rules.candidates import MAX_DAYS, MIN_DAYS, Candidate, find_candidates
from rules.engine import Requester
from rules.events import events_from_list
from rules.policy import LEAVE_TYPES, policy_from_dict
from tools.shared.audit import put_audit
from tools.shared.errors import guarded
from tools.shared.hours import hours
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import (
    ACTIVE_STATUSES,
    active_ranges,
    employee_pk,
    employee_requests,
    own_requests,
    tenant_pk,
)
from tools.shared.tenant_data import tenant_table

TOOL: Final = "find_candidate_dates"
_MONTH: Final = re.compile(r"(\d{4})-(\d{2})")


class InvalidInput(ValueError):
    pass


def utc_now() -> datetime:
    return datetime.now(UTC)


def _parse(args: Mapping[str, Any]) -> tuple[tuple[int, int], int, str]:
    month = args.get("month")
    match = _MONTH.fullmatch(month) if isinstance(month, str) else None
    if match is None or not 1 <= int(match.group(2)) <= 12 or int(match.group(1)) < 1:
        raise InvalidInput("month must be in YYYY-MM form")
    days = args.get("days")
    if type(days) is not int or not MIN_DAYS <= days <= MAX_DAYS:
        raise InvalidInput(f"days must be a whole number from {MIN_DAYS} to {MAX_DAYS}")
    leave_type = args.get("leave_type")
    if leave_type is None:
        leave_type = "VACATION"
    if not isinstance(leave_type, str) or leave_type.upper() not in LEAVE_TYPES:
        raise InvalidInput(f"leave_type must be one of {', '.join(LEAVE_TYPES)}")
    return (int(match.group(1)), int(match.group(2))), days, leave_type.upper()


def _get(table: Any, pk: str, sk: str) -> dict[str, Any] | None:
    item = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
    return dict(item) if item else None


def team_load(
    table: Any, identity: Identity, manager_id: str | None, first: date, last: date
) -> dict[date, int]:
    """People of the caller's team off on each day of [first, last]: counts, nothing else.

    The team is the other people with the same manager, and the manager. Only APPROVED and
    PENDING requests count.
    """
    if manager_id is None:
        return {}
    page = {
        "KeyConditionExpression": Key("PK").eq(tenant_pk(identity)) & Key("SK").begins_with("EMP#"),
        "ConsistentRead": True,
    }
    employees: list[dict[str, Any]] = []
    while True:
        result = table.query(**page)
        employees.extend(result["Items"])
        if "LastEvaluatedKey" not in result:
            break
        page["ExclusiveStartKey"] = result["LastEvaluatedKey"]
    team_ids = [
        str(e["SK"]).removeprefix("EMP#")
        for e in employees
        if e["SK"] != f"EMP#{identity.employee_id}"
        and (e.get("manager_id") == manager_id or e["SK"] == f"EMP#{manager_id}")
    ]
    load: dict[date, int] = {}
    for member in team_ids:
        for r in employee_requests(table, identity, member):
            if r["status"] not in ACTIVE_STATUSES:
                continue
            day = max(date.fromisoformat(r["start"]), first)
            end = min(date.fromisoformat(r["end"]), last)
            while day <= end:
                load[day] = load.get(day, 0) + 1
                day += timedelta(days=1)
    return load


def _view(c: Candidate) -> dict[str, Any]:
    return {
        "start": c.start.isoformat(),
        "end": c.end.isoformat(),
        "business_days": c.business_days,
        "hours": c.hours,
        "hours_display": hours(c.hours),
        "team_load_total": c.team_load_total,
        "team_load_max": c.team_load_max,
        "events": list(c.events),
        "holidays": [h.isoformat() for h in c.holidays],
        "reason": c.reason,
    }


def find_dates(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    try:
        month, days, leave_type = _parse(args)
    except InvalidInput as exc:
        invalid = {"status": "INVALID_INPUT", "message": str(exc)}
        _audit(table, identity, {}, invalid, now, session_id)
        return invalid

    inputs = {"month": f"{month[0]:04d}-{month[1]:02d}", "days": days, "leave_type": leave_type}
    meta = _get(table, tenant_pk(identity), "META")
    employee = _get(table, tenant_pk(identity), f"EMP#{identity.employee_id}")
    bal = _get(table, employee_pk(identity), f"BAL#{leave_type}")
    if meta is None or employee is None or bal is None:
        missing = {"status": "NOT_FOUND", "message": "Your HR record was not found. Contact HR."}
        _audit(table, identity, inputs, missing, now, session_id)
        return missing

    policy = policy_from_dict(meta["policy"])
    first = date(month[0], month[1], 1)
    # Windows may run past the month end; load is read through the longest possible window.
    last = first + timedelta(days=31 + days * 2 + 14)
    load = team_load(table, identity, employee.get("manager_id"), first, last)
    search = find_candidates(
        policy,
        Requester(date.fromisoformat(employee["start_date"]), employee["department"]),
        int(bal["hours_available"]),
        active_ranges(own_requests(table, identity)),
        load,
        events_from_list(meta.get("team_events")),
        month,
        days,
        leave_type,
        now.date(),
    )
    result: dict[str, Any] = {
        "status": "OK",
        "month": inputs["month"],
        "days": days,
        "leave_type": leave_type,
        "candidates": [_view(c) for c in search.candidates],
        "considered": search.considered,
        "allowed": search.allowed,
        "refusals": dict(search.refusals),
    }
    if not search.candidates:
        result["message"] = "No window of that length in that month can be booked."
    _audit(table, identity, inputs, result, now, session_id)
    return result


def _audit(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> None:
    summary: dict[str, Any] = {"status": result["status"]}
    if result["status"] == "OK":
        summary |= {
            "count": len(result["candidates"]),
            "considered": result["considered"],
            "allowed": result["allowed"],
        }
    put_audit(table, identity, TOOL, inputs, summary, now, session_id)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = find_dates(identity, event, table, utc_now(), session_id)
        log_event(
            "tool_call",
            tool=tool_name(context) or TOOL,
            tenant_id=identity.tenant_id,
            status=result["status"],
            latency_ms=elapsed_ms(started),
        )
        return result

    return guarded(
        identity,
        TOOL,
        session_id,
        started,
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="find_candidate_dates"),
        run,
    )
