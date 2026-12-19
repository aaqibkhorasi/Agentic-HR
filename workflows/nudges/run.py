"""nightly nudges runner: one tenant per invocation.

The state machine invokes this once per tenant with {"tenant_id": "acme"}. The step
assumes the nudge data role for that tenant only (tenant_table), reads META, the employees
and each employee's own partition (one Query gives their REQ# and BAL# items; no Scan),
runs the checks in rules/nudges.py and sends the nudges. It returns
{"tenant_id", "checked" (employees read), "sent", "rate_limited"}.

An item that cannot be read (a bad date, a missing field) is skipped and logged, so one
bad item does not stop the tenant's run.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Key

from auth.pre_token import Identity
from rules.nudges import Balance, Employee, LeaveRequest, find_nudges
from rules.policy import policy_from_dict
from tools.shared.logs import log_event
from tools.shared.tenant_data import tenant_table, valid_tenant_id
from workflows.nudges.send import RATE_LIMITED, SENT, send_nudge

TOOL: Final = "nudges"


def utc_now() -> datetime:
    return datetime.now(UTC)


def _query(table: Any, pk: str, prefix: str | None) -> list[dict[str, Any]]:
    condition = Key("PK").eq(pk)
    if prefix is not None:
        condition = condition & Key("SK").begins_with(prefix)
    kwargs: dict[str, Any] = {"KeyConditionExpression": condition, "ConsistentRead": True}
    items: list[dict[str, Any]] = []
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def run(table: Any, sns: Any, topic_arn: str, tenant_id: str, now: datetime) -> dict[str, Any]:
    tenant_key = f"TENANT#{tenant_id}"
    meta = table.get_item(Key={"PK": tenant_key, "SK": "META"}, ConsistentRead=True)["Item"]
    policy = policy_from_dict(meta["policy"])

    employees: list[Employee] = []
    for i in _query(table, tenant_key, "EMP#"):
        manager = i.get("manager_id") or None
        if manager is not None and not isinstance(manager, str):
            log_event("nudge_item_skipped", tenant_id=tenant_id, kind="EMP")
            continue
        employees.append(Employee(str(i["SK"]).removeprefix("EMP#"), manager))
    requests: list[LeaveRequest] = []
    balances: list[Balance] = []
    for emp in employees:
        for item in _query(table, f"{tenant_key}#EMP#{emp.employee_id}", None):
            sk = str(item["SK"])
            try:
                if sk.startswith("REQ#"):
                    requests.append(
                        LeaveRequest(
                            emp.employee_id,
                            str(item["approver_id"]),
                            date.fromisoformat(item["start"]),
                            date.fromisoformat(item["end"]),
                            str(item["status"]),
                            str(item["created_at"]),
                            int(item["hours"]),
                        )
                    )
                elif sk.startswith("BAL#"):
                    balances.append(
                        Balance(
                            emp.employee_id,
                            sk.removeprefix("BAL#"),
                            int(item["hours_available"]),
                            int(item["hours_pending"]),
                        )
                    )
            except (KeyError, ValueError, TypeError):
                log_event("nudge_item_skipped", tenant_id=tenant_id, kind=sk.split("#")[0])

    sent = 0
    limited = 0
    for nudge in find_nudges(now, policy, employees, requests, balances):
        outcome = send_nudge(table, sns, topic_arn, tenant_id, nudge, now)
        if outcome == SENT:
            sent += 1
        elif outcome == RATE_LIMITED:
            limited += 1
    log_event("nightly_nudges", tenant_id=tenant_id, sent=sent, rate_limited=limited)
    return {
        "tenant_id": tenant_id,
        "checked": len(employees),
        "sent": sent,
        "rate_limited": limited,
    }


def _tenant(event: dict[str, Any]) -> str:
    tenant_id = event.get("tenant_id")
    if not isinstance(tenant_id, str) or not valid_tenant_id(tenant_id):
        raise ValueError("tenant_id is required and must be a valid tenant id")
    return tenant_id


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    tenant_id = _tenant(event)
    identity = Identity(tenant_id, "workflow", "system")
    table = tenant_table(identity, os.environ["TABLE_NAME"], tool=TOOL)
    return run(table, boto3.client("sns"), os.environ["TOPIC_ARN"], tenant_id, utc_now())
