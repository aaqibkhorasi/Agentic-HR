"""cancel_pto_request tool: cancel one of the caller's own pending requests.

Identity comes only from the interceptor's headers. The request is looked up
among the caller's own requests, so another employee's id is simply not found.

One transaction sets the status to CANCELLED (only if still PENDING) and takes
it out of the manager's queue, moves its hours from pending back to
available, deletes the submit's idempotency record so the same dates can be
booked again, and puts this cancel's idempotency and audit records.
Approved requests are cancelled by the manager (handbook: ask your manager).
"""

from __future__ import annotations

import json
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
from tools.shared.hours import hours
from tools.shared.identity import identity_from_context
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
    stored_result,
)

TOOL: Final = "cancel_pto_request"
_REQUEST_ID: Final = re.compile(r"r_[0-9a-f]{12}")


def utc_now() -> datetime:
    return datetime.now(UTC)


def cancel(
    identity: Identity, args: Mapping[str, Any], table: Any, now: datetime
) -> dict[str, Any]:
    request_id = args.get("request_id")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        return {"status": "INVALID_INPUT", "message": "request_id must look like r_0123456789ab"}

    key = cancel_key(identity, request_id)
    previous = stored_result(table, identity, key)
    if previous is not None:
        return previous

    inputs = {"request_id": request_id}
    item = next((i for i in own_requests(table, identity) if i["request_id"] == request_id), None)
    if item is None:
        result = {"status": "NOT_FOUND", "message": "You have no request with that id."}
        _audit(table, identity, inputs, result, now)
        return result
    if item["status"] != PENDING:
        result = _not_pending(str(item["status"]))
        _audit(table, identity, inputs, result, now)
        return result

    held = int(item["hours"])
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
                {"Put": {"TableName": name, "Item": _audit_item(identity, inputs, result, now)}},
            ]
        )
    except ClientError as exc:
        failed = failed_conditions(exc)
        if len(failed) > 3 and failed[3]:
            return stored_result(table, identity, key) or result
        if failed and failed[0]:
            # Decided or cancelled after we read it.
            current = next(
                (i for i in own_requests(table, identity) if i["request_id"] == request_id), item
            )
            refused = _not_pending(str(current["status"]))
            _audit(table, identity, inputs, refused, now)
            return refused
        raise
    _resume_workflow(table, item)
    return result


def _sfn_client() -> Any:
    return boto3.client("stepfunctions")


def _resume_workflow(table: Any, item: Mapping[str, Any]) -> None:
    """Tell the waiting approval workflow the request was cancelled.

    The token is taken off the item only now, after the cancel committed, so a
    hold that stored its token after this call's read is not lost; a hold that
    runs later fails its status = PENDING condition and closes the task itself.
    The cancel is already committed, so nothing here may change the reply. The
    token is a credential for the execution and is never logged.
    """
    try:
        old = table.update_item(
            Key={"PK": item["PK"], "SK": item["SK"]},
            UpdateExpression="REMOVE task_token",
            ReturnValues="UPDATED_OLD",
        ).get("Attributes", {})
        token = old.get("task_token")
        if isinstance(token, str) and token:
            _sfn_client().send_task_success(
                taskToken=token, output=json.dumps({"outcome": CANCELLED})
            )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        log_event("workflow_resume_failed", tool=TOOL, error_code=code)
    except Exception as exc:  # the cancel stands whatever happens here
        log_event("workflow_resume_failed", tool=TOOL, error_code=type(exc).__name__)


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
    identity: Identity, inputs: Mapping[str, Any], result: Mapping[str, Any], now: datetime
) -> dict[str, Any]:
    summary = {k: v for k, v in result.items() if k in ("status", "request_id", "hours_returned")}
    return audit_item(identity, TOOL, inputs, summary, now, new_event_id())


def _audit(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
) -> None:
    table.put_item(Item=_audit_item(identity, inputs, result, now))


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    result = cancel(identity, event, table, utc_now())
    log_event(
        "tool_call",
        tool=tool_name(context) or TOOL,
        tenant_id=identity.tenant_id,
        status=result["status"],
        latency_ms=elapsed_ms(started),
    )
    return result
