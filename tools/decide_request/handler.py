"""decide_request tool: the named approver approves or rejects a pending request.

Identity comes only from the interceptor's headers. The request is found in
the caller's own approval queue, so another approver's request is simply not
found. The employee is never the approver of their own request.

One transaction sets the status (only if still PENDING and still waiting on
the caller), takes the request out of the queue, settles the held hours
(approve: they are used; reject: they go back to available) and puts this
call's idempotency and audit records. The reason is stored on the request but
never in the audit record, only its length. After the commit the waiting
approval workflow is resumed with the outcome. Only managers and HR may call it.
The idempotency key ignores the decision, so a repeated call returns the first
decision's stored reply (the first decision stands).

The agent tool needs the approver's confirmation: without it the call only stores
a proposal (keyed to this approver) and answers NEEDS_CONFIRMATION, see
tools/shared/confirm.py. With it, the same transaction spends the confirmation.
The inbox page is a direct human click, so it calls decide(require_confirmation=False).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

import boto3
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.shared.audit import audit_item
from tools.shared.confirm import action_id, consume_item, is_confirmed, propose
from tools.shared.errors import guarded
from tools.shared.hours import hours
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import (
    APPROVED,
    PENDING,
    REJECTED,
    failed_conditions,
    idempotency_item,
    idempotency_key_item,
    new_event_id,
    pending_for_approver,
    retry_on_conflict,
    stored_result,
    tenant_pk,
)
from tools.shared.roles import APPROVER_ROLES, not_allowed
from tools.shared.tenant_data import tenant_table
from tools.shared.workflow import resume_workflow

TOOL: Final = "decide_request"
MAX_REASON: Final = 500
_REQUEST_ID: Final = re.compile(r"r_[0-9a-f]{12}")
_OUTCOMES: Final = {"APPROVE": APPROVED, "REJECT": REJECTED}


def utc_now() -> datetime:
    return datetime.now(UTC)


def decide_key(identity: Identity, request_id: str) -> str:
    """Per approver, so one person never gets another's stored reply."""
    return f"decide-{identity.employee_id}-{request_id}"


def _sfn_client() -> Any:
    return boto3.client("stepfunctions")


def _invalid(message: str) -> dict[str, Any]:
    return {"status": "INVALID_INPUT", "message": message}


def decide(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
    require_confirmation: bool = True,
) -> dict[str, Any]:
    return retry_on_conflict(
        TOOL,
        identity.tenant_id,
        lambda: _decide_once(identity, args, table, now, session_id, require_confirmation),
    )


def _decide_once(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
    require_confirmation: bool = True,
) -> dict[str, Any]:
    if identity.role not in APPROVER_ROLES:
        refusal = not_allowed()
        _refuse(table, identity, {}, refusal, now, session_id)
        return refusal
    request_id = args.get("request_id")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        return _refuse(
            table,
            identity,
            {},
            _invalid("request_id must look like r_0123456789ab"),
            now,
            session_id,
        )
    decision = args.get("decision")
    if isinstance(decision, str):
        decision = decision.strip().upper()
    if not isinstance(decision, str) or decision not in _OUTCOMES:
        return _refuse(
            table, identity, {}, _invalid("decision must be APPROVE or REJECT"), now, session_id
        )
    reason = args.get("reason")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        return _refuse(table, identity, {}, _invalid("reason must be text"), now, session_id)
    reason = reason.strip()
    if len(reason) > MAX_REASON:
        return _refuse(
            table,
            identity,
            {},
            _invalid(f"reason must be at most {MAX_REASON} characters"),
            now,
            session_id,
        )
    outcome = _OUTCOMES[decision]

    key = decide_key(identity, request_id)
    inputs = {"request_id": request_id, "decision": decision, "reason_chars": len(reason)}
    previous = stored_result(table, identity, key)
    if previous is not None:
        _refuse(table, identity, inputs, {**previous, "replay": True}, now, session_id)
        return previous
    queued = next(
        (i for i in pending_for_approver(table, identity) if i["request_id"] == request_id), None
    )
    if queued is None:
        return _refuse(table, identity, inputs, _not_found(), now, session_id)
    item = table.get_item(Key={"PK": queued["PK"], "SK": queued["SK"]}, ConsistentRead=True).get(
        "Item"
    )
    if item is None or item.get("approver_id") != identity.employee_id:
        return _refuse(table, identity, inputs, _not_found(), now, session_id)
    employee_id = str(item["PK"]).rsplit("#EMP#", 1)[1]
    if employee_id == identity.employee_id:
        refused = {
            "status": "NOT_ALLOWED",
            "message": "You cannot decide your own request. It needs another approver.",
        }
        return _refuse(table, identity, inputs, refused, now, session_id)
    if item["status"] != PENDING:
        return _refuse(table, identity, inputs, _not_pending(str(item["status"])), now, session_id)

    held = int(item["hours"])
    name = _employee_name(table, identity, employee_id)
    # The reason is shown to the employee, so it is part of the confirmed action, with the
    # request's own values that tell the approver what they are deciding.
    params = {
        "request_id": request_id,
        "decision": decision,
        "reason": reason,
        "employee": name,
        "leave_type": item["leave_type"],
        "start": item["start"],
        "end": item["end"],
        "hours": held,
    }
    action = action_id(TOOL, params)
    if require_confirmation and not is_confirmed(table, identity, action, now):
        return _propose(table, identity, params, inputs, now, session_id)
    verb = "Approved" if outcome == APPROVED else "Rejected"
    result = {
        "status": outcome,
        "request_id": request_id,
        "employee": name,
        "leave_type": item["leave_type"],
        "start": item["start"],
        "end": item["end"],
        "hours": hours(held),
        "message": f"{verb}. {name} will be told.",
    }
    stamp = now.isoformat(timespec="milliseconds")
    set_parts = ["#s = :outcome", "decided_at = :now", "decided_by = :me"]
    values: dict[str, Any] = {
        ":outcome": outcome,
        ":pending": PENDING,
        ":now": stamp,
        ":me": identity.employee_id,
    }
    if reason:
        set_parts.append("decision_reason = :reason")
        values[":reason"] = reason
    balance_update = "SET hours_pending = hours_pending - :h, version = version + :one"
    if outcome == REJECTED:
        balance_update += ", hours_available = hours_available + :h"
    table_name = table.name
    release: list[dict[str, Any]] = []
    if outcome == REJECTED and item.get("idempotency_key"):
        # Free the dates: the employee's submit reply must not be replayed.
        release.append(
            {
                "Delete": {
                    "TableName": table_name,
                    "Key": idempotency_key_item(identity, str(item["idempotency_key"])),
                }
            }
        )
    idem_index = 2 + len(release)
    consume_index = idem_index + 2
    spend = [consume_item(table_name, identity, action, now)] if require_confirmation else []
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {"PK": item["PK"], "SK": item["SK"]},
                        "UpdateExpression": f"SET {', '.join(set_parts)} REMOVE GSI1PK, GSI1SK",
                        "ConditionExpression": "#s = :pending AND approver_id = :me",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": values,
                    }
                },
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {"PK": item["PK"], "SK": f"BAL#{item['leave_type']}"},
                        "UpdateExpression": balance_update,
                        "ConditionExpression": "hours_pending >= :h",
                        "ExpressionAttributeValues": {":h": held, ":one": 1},
                    }
                },
                *release,
                {
                    "Put": {
                        "TableName": table_name,
                        "Item": idempotency_item(identity, key, result, now),
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": table_name,
                        "Item": _audit_item(identity, inputs, result, now, session_id),
                    }
                },
                *spend,
            ]
        )
    except ClientError as exc:
        failed = failed_conditions(exc)
        if len(failed) > idem_index and failed[idem_index]:
            won = stored_result(table, identity, key) or result
            _refuse(table, identity, inputs, {**won, "replay": True}, now, session_id)
            return won
        if (
            require_confirmation
            and len(failed) > consume_index
            and failed[consume_index]
            and not failed[0]
        ):
            # The confirmation expired or was spent since the check: nothing was decided.
            return _propose(table, identity, params, inputs, now, session_id)
        if failed and failed[0]:
            # Cancelled or decided after we read it.
            current = table.get_item(Key={"PK": item["PK"], "SK": item["SK"]}, ConsistentRead=True)
            status = str(current.get("Item", item)["status"])
            return _refuse(table, identity, inputs, _not_pending(status), now, session_id)
        raise
    resume_workflow(table, item, {"outcome": outcome}, TOOL, _sfn_client)
    return result


def _propose(
    table: Any,
    identity: Identity,
    params: Mapping[str, Any],
    inputs: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    reply = {
        "status": "NEEDS_CONFIRMATION",
        "action_id": action_id(TOOL, params),
        "request_id": params["request_id"],
    }
    audit = _audit_item(identity, inputs, reply, now, session_id)
    return propose(table, identity, TOOL, params, now, audit)


def _employee_name(table: Any, identity: Identity, employee_id: str) -> str:
    item = table.get_item(
        Key={"PK": tenant_pk(identity), "SK": f"EMP#{employee_id}"}, ConsistentRead=True
    ).get("Item")
    return str(item["name"]) if item else employee_id


def _not_found() -> dict[str, Any]:
    return {
        "status": "NOT_FOUND",
        "message": "No pending request with that id is waiting on you.",
    }


def _not_pending(status: str) -> dict[str, Any]:
    return {
        "status": "NOT_PENDING",
        "request_status": status,
        "message": f"This request is {status.lower()}, so it cannot be decided now.",
    }


def _refuse(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    result: dict[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    table.put_item(Item=_audit_item(identity, inputs, result, now, session_id))
    return result


def _audit_item(
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    summary = {
        k: v for k, v in result.items() if k in ("status", "request_id", "replay", "action_id")
    }
    return audit_item(identity, TOOL, inputs, summary, now, new_event_id(), session_id)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = decide(identity, event, table, utc_now(), session_id)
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
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="decide_request"),
        run,
    )
