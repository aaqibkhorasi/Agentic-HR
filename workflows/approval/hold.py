"""hold_for_decision: the approval workflow's wait step.

Step Functions invokes this with a task token (waitForTaskToken). The step
stores the token on the request, so a later decision or cancel can resume the
workflow, and tells the approver. The workflow then waits until someone calls
SendTaskSuccess with that token.

A request that is missing or no longer PENDING cannot be waited on: the task is
closed at once. A request already approved or rejected closes with that outcome
when this run owns it (or no run does yet), so the employee is still told; a
duplicate run closes without a notice. Keys come only from the event's pk and
sk; nothing is built from other input.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Final

import boto3
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from rules.briefing import stored_lines
from tools.shared.audit import audit_item
from tools.shared.hours import hours
from tools.shared.logs import log_event
from tools.shared.requests import APPROVED, PENDING, REJECTED, new_event_id

MANAGER: Final = "MANAGER"
ESCALATED: Final = "ESCALATED"
STAGES: Final = (MANAGER, ESCALATED)


def utc_now() -> datetime:
    return datetime.now(UTC)


def hold(table: Any, sns: Any, sfn: Any, event: dict[str, Any], now: datetime) -> dict[str, Any]:
    pk, sk, stage, token, execution_id = _parse(event)
    tenant_id = pk.split("#")[1]

    item = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
    if item is None or item.get("status") != PENDING:
        return _close(sfn, token, stage, item, tenant_id, execution_id)
    owner = item.get("execution_id")
    if owner not in (None, execution_id):
        return _close_duplicate(sfn, token, stage, item, tenant_id)

    recipient = item["approver_id"]
    if stage == ESCALATED:
        meta = table.get_item(Key={"PK": f"TENANT#{tenant_id}", "SK": "META"}, ConsistentRead=True)
        top = meta.get("Item", {}).get("top_approver_id")
        if not isinstance(top, str) or not top:
            raise RuntimeError(f"tenant {tenant_id} has no top_approver_id for escalation")
        recipient = top

    names = "SET task_token = :t, execution_id = :eid"
    values: dict[str, Any] = {":t": token, ":p": PENDING, ":eid": execution_id}
    if stage == ESCALATED:
        names += ", escalated_at = :now"
        values[":now"] = now.isoformat(timespec="milliseconds")
    try:
        table.update_item(
            Key={"PK": pk, "SK": sk},
            UpdateExpression=names,
            ConditionExpression=(
                "#s = :p AND (attribute_not_exists(execution_id) OR execution_id = :eid)"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        current = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
        if current and current.get("status") == PENDING:
            return _close_duplicate(sfn, token, stage, current, tenant_id)
        return _close(sfn, token, stage, current, tenant_id, execution_id)

    employee_id = pk.split("#EMP#", 1)[-1]
    employee = table.get_item(
        Key={"PK": f"TENANT#{tenant_id}", "SK": f"EMP#{employee_id}"}, ConsistentRead=True
    ).get("Item")
    message: dict[str, Any] = {
        "request_id": item["request_id"],
        "employee_name": (employee or {}).get("name", ""),
        "leave_type": item["leave_type"],
        "start": item["start"],
        "end": item["end"],
        "hours": hours(int(item["hours"])),
    }
    # The briefing step may have failed or not run: then the message has no lines.
    briefing = item.get("briefing")
    if briefing is not None:
        try:
            message["briefing_lines"] = stored_lines(briefing)
        except Exception:  # noqa: BLE001 - a bad briefing must never stop the notice
            log_event("briefing_lines_failed", tenant_id=tenant_id, request_id=item["request_id"])
    sns.publish(
        TopicArn=os.environ["TOPIC_ARN"],
        Message=json.dumps(message),
        MessageAttributes={
            "kind": _text("APPROVAL_NEEDED" if stage == MANAGER else ESCALATED),
            "tenant_id": _text(tenant_id),
            "recipient_id": _text(recipient),
        },
    )
    if stage == ESCALATED:
        table.put_item(
            Item=audit_item(
                Identity(tenant_id, "workflow", "system"),
                "escalate",
                {"request_id": item["request_id"]},
                {"status": PENDING, "notified": recipient},
                now,
                new_event_id(),
            )
        )
    log_event("approval_hold", tenant_id=tenant_id, stage=stage, held=True)
    return {"held": True, "stage": stage, "request_id": item["request_id"]}


def _parse(event: dict[str, Any]) -> tuple[str, str, str, str, str]:
    values = []
    for key in ("pk", "sk", "stage", "task_token", "execution_id"):
        value = event.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} is required")
        values.append(value)
    pk, sk, stage, token, execution_id = values
    if stage not in STAGES:
        raise ValueError("stage must be MANAGER or ESCALATED")
    parts = pk.split("#")
    if len(parts) < 2 or parts[0] != "TENANT" or not parts[1]:
        raise ValueError("pk must start with TENANT#<tenant_id>")
    return pk, sk, stage, token, execution_id


def _close_duplicate(
    sfn: Any, token: str, stage: str, item: dict[str, Any], tenant_id: str
) -> dict[str, Any]:
    """Another execution already holds this request: close this one, notify nobody."""
    return _close(sfn, token, stage, item, tenant_id, status="DUPLICATE")


def _close(
    sfn: Any,
    token: str,
    stage: str,
    item: dict[str, Any] | None,
    tenant_id: str,
    execution_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    status = status or (item["status"] if item else "MISSING")
    # A decision made before this step stored its token had no one to resume, so
    # route it to the decision notice instead of closing silently. Only the run
    # that owns the request does so; another run closes without a notice.
    owner = item.get("execution_id") if item else None
    owned = owner in (None, execution_id)
    outcome = status if status in (APPROVED, REJECTED) and owned else "CLOSED"
    sfn.send_task_success(
        taskToken=token, output=json.dumps({"outcome": outcome, "status": status})
    )
    log_event("approval_hold", tenant_id=tenant_id, stage=stage, held=False, status=status)
    return {"held": False, "stage": stage, "request_id": item["request_id"] if item else None}


def _text(value: str) -> dict[str, str]:
    return {"DataType": "String", "StringValue": value}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return hold(table, boto3.client("sns"), boto3.client("stepfunctions"), event, utc_now())
