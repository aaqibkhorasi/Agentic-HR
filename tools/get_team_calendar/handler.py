"""get_team_calendar tool: approved time off of the caller's direct reports.

Only managers and HR may call it. Arguments: start and end (YYYY-MM-DD, at most 92
days inclusive). Who the reports are comes from the employee records (manager_id equal
to the caller's id from the identity headers); anyone else's id in the event is ignored.
Only APPROVED requests that overlap the range are shown, without notes or balances.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, Final

from boto3.dynamodb.conditions import Key

from auth.pre_token import Identity
from tools.shared.audit import put_audit
from tools.shared.errors import guarded
from tools.shared.hours import hours
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import APPROVED, tenant_pk
from tools.shared.roles import APPROVER_ROLES, not_allowed
from tools.shared.tenant_data import tenant_table

TOOL: Final = "get_team_calendar"
MAX_DAYS: Final = 92


class InvalidInput(ValueError):
    pass


def _date(args: Mapping[str, Any], name: str) -> date:
    value = args.get(name)
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise InvalidInput(f"{name} must be a date in YYYY-MM-DD form") from None


def _parse(args: Mapping[str, Any]) -> tuple[date, date]:
    start = _date(args, "start")
    end = _date(args, "end")
    if end < start:
        raise InvalidInput("end must not be before start")
    if (end - start).days + 1 > MAX_DAYS:
        raise InvalidInput(f"the range must be at most {MAX_DAYS} days")
    return start, end


def _query_all(table: Any, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def team_calendar(identity: Identity, args: Mapping[str, Any], table: Any) -> dict[str, Any]:
    if identity.role not in APPROVER_ROLES:
        return not_allowed()
    try:
        start, end = _parse(args)
    except InvalidInput as exc:
        return {"status": "INVALID_INPUT", "message": str(exc)}

    employees = _query_all(
        table,
        KeyConditionExpression=Key("PK").eq(tenant_pk(identity)) & Key("SK").begins_with("EMP#"),
        ConsistentRead=True,
    )
    reports = [e for e in employees if e.get("manager_id") == identity.employee_id]
    entries: list[dict[str, Any]] = []
    for report in reports:
        requests = _query_all(
            table,
            KeyConditionExpression=Key("PK").eq(f"{tenant_pk(identity)}#{report['SK']}")
            & Key("SK").begins_with("REQ#"),
            ConsistentRead=True,
        )
        for r in requests:
            if (
                r["status"] == APPROVED
                and date.fromisoformat(r["start"]) <= end
                and date.fromisoformat(r["end"]) >= start
            ):
                entries.append(
                    {
                        "employee": report["name"],
                        "leave_type": r["leave_type"],
                        "start": r["start"],
                        "end": r["end"],
                        "hours": hours(int(r["hours"])),
                    }
                )
    entries.sort(key=lambda e: (e["start"], e["employee"]))
    if not entries:
        return {"entries": [], "message": "No approved time off for your team in that range."}
    return {"entries": entries}


def _audited_inputs(args: Mapping[str, Any]) -> dict[str, str]:
    """The start and end the caller sent, only when they are valid dates (never free text)."""
    inputs: dict[str, str] = {}
    for name in ("start", "end"):
        with contextlib.suppress(InvalidInput):
            inputs[name] = _date(args, name).isoformat()
    return inputs


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = team_calendar(identity, event, table)
        put_audit(
            table,
            identity,
            TOOL,
            _audited_inputs(event),
            {"status": result.get("status", "OK"), "count": len(result.get("entries", []))},
            datetime.now(UTC),
            session_id,
        )
        log_event(
            "tool_call",
            tool=tool_name(context) or TOOL,
            tenant_id=identity.tenant_id,
            found=len(result.get("entries", [])),
            latency_ms=elapsed_ms(started),
        )
        return result

    return guarded(
        identity,
        TOOL,
        session_id,
        started,
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="get_team_calendar"),
        run,
    )
