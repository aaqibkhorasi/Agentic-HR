"""cancel_pto_request tool: cancel one of the caller's own pending requests.

Identity comes only from the interceptor's headers. The request is looked up
among the caller's own requests, so another employee's id is simply not found.

One transaction sets the status to CANCELLED (only if still PENDING) and takes
it out of the manager's queue, moves its hours from pending back to
available, deletes the submit's idempotency record so the same dates can be
booked again, and puts this cancel's idempotency and audit records.
Approved requests are cancelled by the manager (handbook: ask your manager).

Without the employee's confirmation the call only stores a proposal and answers
NEEDS_CONFIRMATION (see tools/shared/confirm.py); nothing is cancelled. With it,
the same transaction also spends the confirmation.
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
    CANCELLED,
    PENDING,
    cancel_key,
    employee_pk,
    failed_conditions,
    idempotency_item,
    idempotency_key_item,
    new_event_id,
    own_requests,
    retry_on_conflict,
    stored_result,
)
from tools.shared.tenant_data import tenant_table
from tools.shared.workflow import resume_workflow

TOOL: Final = "cancel_pto_request"
_REQUEST_ID: Final = re.compile(r"r_[0-9a-f]{12}")


def utc_now() -> datetime:
    return datetime.now(UTC)


def cancel(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    return retry_on_conflict(
        TOOL, identity.tenant_id, lambda: _cancel_once(identity, args, table, now, session_id)
    )


def _cancel_once(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    request_id = args.get("request_id")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        invalid = {"status": "INVALID_INPUT", "message": "request_id must look like r_0123456789ab"}
        _audit(table, identity, {}, invalid, now, session_id)
        return invalid

    key = cancel_key(identity, request_id)
    inputs = {"request_id": request_id}
    previous = stored_result(table, identity, key)
    if previous is not None:
        return _replay(table, identity, inputs, previous, now, session_id)
    item = next((i for i in own_requests(table, identity) if i["request_id"] == request_id), None)
    if item is None:
        result = {"status": "NOT_FOUND", "message": "You have no request with that id."}
        _audit(table, identity, inputs, result, now, session_id)
        return result
    if item["status"] != PENDING:
        result = _not_pending(str(item["status"]))
        _audit(table, identity, inputs, result, now, session_id)
        return result

    held = int(item["hours"])
    # The request's own values are fixed once booked; they are shown so the employee sees
    # exactly which request goes.
    params = {
        "request_id": request_id,
        "leave_type": item["leave_type"],
        "start": item["start"],
        "end": item["end"],
        "hours": held,
    }
    action = action_id(TOOL, params)
    if not is_confirmed(table, identity, action, now):
        return _propose(table, identity, params, inputs, now, session_id)
    result = {
        "status": CANCELLED,
        "request_id": request_id,
        "hours_returned": hours(held),
        "message": "Cancelled. The hours are back in your balance.",
    }
    name = table.name
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": name,
                        "Key": {"PK": item["PK"], "SK": item["SK"]},
                        "UpdateExpression": "SET #s = :cancelled, cancelled_at = :now "
                        "REMOVE GSI1PK, GSI1SK",
                        "ConditionExpression": "#s = :pending",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":cancelled": CANCELLED,
                            ":pending": PENDING,
                            ":now": now.isoformat(timespec="milliseconds"),
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": name,
                        "Key": {"PK": employee_pk(identity), "SK": f"BAL#{item['leave_type']}"},
                        "UpdateExpression": "SET hours_available = hours_available + :h, "
                        "hours_pending = hours_pending - :h, version = version + :one",
                        "ConditionExpression": "hours_pending >= :h",
                        "ExpressionAttributeValues": {":h": held, ":one": 1},
                    }
                },
                {
                    "Delete": {
                        "TableName": name,
                        "Key": idempotency_key_item(identity, str(item["idempotency_key"])),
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
        if len(failed) > 3 and failed[3]:
            won = stored_result(table, identity, key) or result
            return _replay(table, identity, inputs, won, now, session_id)
        if len(failed) > 5 and failed[5] and not failed[0]:
            # The confirmation expired or was spent since the check: nothing was cancelled.
            return _propose(table, identity, params, inputs, now, session_id)
        if failed and failed[0]:
            # Decided or cancelled after we read it.
            current = next(
                (i for i in own_requests(table, identity) if i["request_id"] == request_id), item
            )
            refused = _not_pending(str(current["status"]))
            _audit(table, identity, inputs, refused, now, session_id)
            return refused
        raise
    resume_workflow(table, item, {"outcome": CANCELLED}, TOOL, _sfn_client)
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


def _sfn_client() -> Any:
    return boto3.client("stepfunctions")


def _not_pending(status: str) -> dict[str, Any]:
    return {
        "status": "NOT_PENDING",
        "request_status": status,
        "message": f"This request is {status.lower()}, so it cannot be cancelled here. "
        "To cancel approved time off, ask your manager before the first day off.",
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
        if k in ("status", "request_id", "hours_returned", "replay", "action_id")
    }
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
        result = cancel(identity, event, table, utc_now(), session_id)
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
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="cancel_pto_request"),
        run,
    )
