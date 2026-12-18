"""hold_for_decision: the approval workflow's wait step.

Step Functions invokes this with a task token (waitForTaskToken). The step
stores the token on the request, so a later decision or cancel can resume the
workflow, and tells the approver. The workflow then waits until someone calls
SendTaskSuccess with that token.

A request that is missing or no longer PENDING cannot be waited on: the task is
closed at once. Keys come only from the event's pk and sk; nothing is built
from other input.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Final

import boto3
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.shared.audit import audit_item
from tools.shared.hours import hours
from tools.shared.logs import log_event
from tools.shared.requests import PENDING, new_event_id

MANAGER: Final = "MANAGER"
ESCALATED: Final = "ESCALATED"
STAGES: Final = (MANAGER, ESCALATED)


def utc_now() -> datetime:
    return datetime.now(UTC)


def hold(table: Any, sns: Any, sfn: Any, event: dict[str, Any], now: datetime) -> dict[str, Any]:
    pk, sk, stage, token = _parse(event)
    tenant_id = pk.split("#")[1]

    item = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
    if item is None or item.get("status") != PENDING:
        return _close(sfn, token, stage, item)

    names = "SET task_token = :t"
    values: dict[str, Any] = {":t": token, ":p": PENDING}
    if stage == ESCALATED:
        names += ", escalated_at = :now"
        values[":now"] = now.isoformat(timespec="milliseconds")
    try:
        table.update_item(
            Key={"PK": pk, "SK": sk},
            UpdateExpression=names,
            ConditionExpression="#s = :p",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        current = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
        return _close(sfn, token, stage, current)

    recipient = item["approver_id"]
    if stage == ESCALATED:
        meta = table.get_item(Key={"PK": f"TENANT#{tenant_id}", "SK": "META"}, ConsistentRead=True)
        recipient = meta["Item"]["top_approver_id"]
    employee_id = pk.split("#EMP#", 1)[-1]
    employee = table.get_item(
        Key={"PK": f"TENANT#{tenant_id}", "SK": f"EMP#{employee_id}"}, ConsistentRead=True
    ).get("Item")
    sns.publish(
        TopicArn=os.environ["TOPIC_ARN"],
        Message=json.dumps(
            {
                "request_id": item["request_id"],
                "employee_name": (employee or {}).get("name", ""),
                "leave_type": item["leave_type"],
                "start": item["start"],
                "end": item["end"],
                "hours": hours(int(item["hours"])),
            }
        ),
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


def _parse(event: dict[str, Any]) -> tuple[str, str, str, str]:
    values = []
    for key in ("pk", "sk", "stage", "task_token"):
        value = event.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} is required")
        values.append(value)
    pk, sk, stage, token = values
    if stage not in STAGES:
        raise ValueError("stage must be MANAGER or ESCALATED")
    parts = pk.split("#")
    if len(parts) < 2 or parts[0] != "TENANT" or not parts[1]:
        raise ValueError("pk must start with TENANT#<tenant_id>")
    return pk, sk, stage, token


def _close(sfn: Any, token: str, stage: str, item: dict[str, Any] | None) -> dict[str, Any]:
    status = item["status"] if item else "MISSING"
    sfn.send_task_success(
        taskToken=token, output=json.dumps({"outcome": "CLOSED", "status": status})
    )
    log_event("approval_hold", stage=stage, held=False, status=status)
    return {"held": False, "stage": stage, "request_id": item["request_id"] if item else None}


def _text(value: str) -> dict[str, str]:
    return {"DataType": "String", "StringValue": value}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return hold(table, boto3.client("sns"), boto3.client("stepfunctions"), event, utc_now())
