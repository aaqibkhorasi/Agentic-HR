"""submit_pto_request tool: book time off for the caller.

Identity comes only from the interceptor's headers; the event holds only the
model's arguments (start, end, leave_type, note), and anything else in it is
ignored.

1. A retry of a call that already booked returns the stored reply.
2. The rules engine checks the request; a refusal books nothing.
3. Without a confirmation the call only stores a proposal and answers
   NEEDS_CONFIRMATION (see tools/shared/confirm.py); nothing is booked.
4. With the employee's confirmation, one transaction puts the request (in the
   approver's queue), moves the hours from available to pending if enough
   remain, puts the idempotency record and the audit record, and spends the
   confirmation. If any part fails, nothing is written. A confirmation that
   expired or was spent meanwhile gives NEEDS_CONFIRMATION again.

Every call writes one audit record, refusals included, but never the note.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, Final

from botocore.exceptions import ClientError

from auth.pre_token import Identity
from rules.engine import Decision, LeaveRequest, Requester, Violation, check_request
from rules.policy import LEAVE_TYPES, policy_from_dict
from tools.shared.audit import audit_item
from tools.shared.confirm import action_id, consume_item, is_confirmed, propose
from tools.shared.errors import guarded
from tools.shared.hours import hours
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import (
    PENDING,
    active_ranges,
    approver_pk,
    employee_pk,
    failed_conditions,
    idempotency_item,
    new_event_id,
    new_request_id,
    own_requests,
    retry_on_conflict,
    stored_result,
    submit_key,
    tenant_pk,
)
from tools.shared.tenant_data import tenant_table

TOOL: Final = "submit_pto_request"
MAX_NOTE: Final = 500


class InvalidInput(ValueError):
    pass


def utc_now() -> datetime:
    return datetime.now(UTC)


def submit(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    return retry_on_conflict(
        TOOL, identity.tenant_id, lambda: _submit_once(identity, args, table, now, session_id)
    )


def _submit_once(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    try:
        start, end, leave_type, note = _parse(args)
    except InvalidInput as exc:
        invalid = {"status": "INVALID_INPUT", "message": str(exc)}
        _audit(table, identity, {}, invalid, now, session_id)
        return invalid

    key = submit_key(identity, leave_type, start, end)
    inputs = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "leave_type": leave_type,
        "note_chars": len(note),
    }
    previous = stored_result(table, identity, key)
    if previous is not None:
        return _replay(table, identity, inputs, previous, now, session_id)
    meta = _get(table, tenant_pk(identity), "META")
    employee = _get(table, tenant_pk(identity), f"EMP#{identity.employee_id}")
    bal = _get(table, employee_pk(identity), f"BAL#{leave_type}")
    if meta is None or employee is None or bal is None:
        result = {"status": "NOT_FOUND", "message": "Your HR record was not found. Contact HR."}
        _audit(table, identity, inputs, result, now, session_id)
        return result

    approver = employee.get("manager_id") or meta["top_approver_id"]
    if approver == identity.employee_id:
        result = {"status": "NOT_FOUND", "message": "No approver is set up for you. Contact HR."}
        _audit(table, identity, inputs, result, now, session_id)
        return result

    decision = check_request(
        policy_from_dict(meta["policy"]),
        Requester(date.fromisoformat(employee["start_date"]), employee["department"]),
        LeaveRequest(start, end, leave_type),
        int(bal["hours_available"]),
        now.date(),
        active_ranges(own_requests(table, identity)),
    )
    if not decision.allowed:
        result = _refused(decision)
        _audit(table, identity, inputs, result, now, session_id)
        return result

    # Everything that is written is in the confirmed action: the note reaches the approver,
    # and the hours are what gets held, so a change in either needs a new confirmation.
    params = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "leave_type": leave_type,
        "hours": decision.hours,
        "note": note,
    }
    action = action_id(TOOL, params)
    if not is_confirmed(table, identity, action, now):
        return _propose(table, identity, params, inputs, now, session_id)

    request_id = new_request_id()
    created_at = now.isoformat(timespec="milliseconds")
    result = {
        "status": PENDING,
        "request_id": request_id,
        "leave_type": leave_type,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "hours": hours(decision.hours),
        "message": "Sent to your manager for approval.",
    }
    request = {
        "PK": employee_pk(identity),
        "SK": f"REQ#{start.isoformat()}#{request_id}",
        "request_id": request_id,
        "leave_type": leave_type,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "hours": decision.hours,
        "status": PENDING,
        "approver_id": approver,
        "note": note,
        "created_at": created_at,
        "idempotency_key": key,
        "GSI1PK": approver_pk(identity, approver),
        "GSI1SK": f"STATUS#{PENDING}#{created_at}",
    }
    name = table.name
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": name,
                        "Item": request,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Update": {
                        "TableName": name,
                        "Key": {"PK": employee_pk(identity), "SK": f"BAL#{leave_type}"},
                        "UpdateExpression": "SET hours_available = hours_available - :h, "
                        "hours_pending = hours_pending + :h, version = version + :one",
                        "ConditionExpression": "hours_available >= :h",
                        "ExpressionAttributeValues": {":h": decision.hours, ":one": 1},
                    }
                },
                {
                    "Put": {
                        "TableName": name,
                        "Item": idempotency_item(identity, key, result, now),
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": name,
                        "Item": _audit_item(identity, inputs, result, now, session_id),
                    }
                },
                consume_item(name, identity, action, now),
            ]
        )
    except ClientError as exc:
        failed = failed_conditions(exc)
        if len(failed) > 2 and failed[2]:
            # The same call won a moment ago: return what it booked.
            won = stored_result(table, identity, key) or result
            return _replay(table, identity, inputs, won, now, session_id)
        if len(failed) > 4 and failed[4]:
            # The confirmation expired or was spent since the check: nothing was booked.
            return _propose(table, identity, params, inputs, now, session_id)
        if len(failed) > 1 and failed[1]:
            refused = _refused(
                Decision(
                    decision.hours,
                    (
                        Violation(
                            "INSUFFICIENT_BALANCE",
                            "another request used these hours first; check your balance",
                        ),
                    ),
                )
            )
            _audit(table, identity, inputs, refused, now, session_id)
            return refused
        raise
    return result


def _propose(
    table: Any,
    identity: Identity,
    params: Mapping[str, Any],
    inputs: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    reply = {"status": "NEEDS_CONFIRMATION", "action_id": action_id(TOOL, params)}
    audit = _audit_item(identity, inputs, reply, now, session_id)
    return propose(table, identity, TOOL, params, now, audit)


def _parse(args: Mapping[str, Any]) -> tuple[date, date, str, str]:
    start = _date(args, "start")
    end = _date(args, "end")
    leave_type = args.get("leave_type")
    if not isinstance(leave_type, str) or leave_type.upper() not in LEAVE_TYPES:
        raise InvalidInput(f"leave_type must be one of {', '.join(LEAVE_TYPES)}")
    note = args.get("note") or ""
    if not isinstance(note, str):
        raise InvalidInput("note must be text")
    if len(note) > MAX_NOTE:
        raise InvalidInput(f"note must be at most {MAX_NOTE} characters")
    return start, end, leave_type.upper(), note.strip()


def _date(args: Mapping[str, Any], name: str) -> date:
    value = args.get(name)
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise InvalidInput(f"{name} must be a date in YYYY-MM-DD form") from None


def _get(table: Any, pk: str, sk: str) -> dict[str, Any] | None:
    item = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
    return dict(item) if item else None


def _refused(decision: Decision) -> dict[str, Any]:
    return {
        "status": "REFUSED",
        "hours": hours(decision.hours),
        "violations": [{"code": v.code, "message": v.message} for v in decision.violations],
    }


def _audit_item(
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    summary = {
        k: v
        for k, v in result.items()
        if k in ("status", "request_id", "hours", "replay", "action_id")
    }
    if "violations" in result:
        summary["codes"] = [v["code"] for v in result["violations"]]
    return audit_item(identity, TOOL, inputs, summary, now, new_event_id(), session_id)


def _replay(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    stored: dict[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    """A repeat of a call that already ran: audit it as its own call, return the stored reply."""
    _audit(table, identity, inputs, {**stored, "replay": True}, now, session_id)
    return stored


def _audit(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> None:
    table.put_item(Item=_audit_item(identity, inputs, result, now, session_id))


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = submit(identity, event, table, utc_now(), session_id)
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
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="submit_pto_request"),
        run,
    )
