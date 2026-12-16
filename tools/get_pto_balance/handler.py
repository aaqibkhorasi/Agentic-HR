"""get_pto_balance tool: the caller's own leave balances.

Takes no arguments. Whose balance it returns comes only from the identity
headers the gateway interceptor set from the verified token; anything in the
event is ignored. Balances are stored as hours x 100 and returned as exact
decimal strings, never floats.
"""

from __future__ import annotations

import os
import time
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from auth.pre_token import Identity
from tools.shared.identity import identity_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name


def hours(value: int) -> str:
    sign = "-" if value < 0 else ""
    whole, cents = divmod(abs(value), 100)
    return f"{sign}{whole}.{cents:02d}"


def balances(identity: Identity, table: Any) -> dict[str, Any]:
    pk = f"TENANT#{identity.tenant_id}#EMP#{identity.employee_id}"
    items = table.query(
        KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with("BAL#"),
        ConsistentRead=True,
    )["Items"]
    if not items:
        return {"balances": [], "message": "No leave balances found. Please contact HR."}
    return {
        "balances": [
            {
                "leave_type": item["leave_type"],
                "available_hours": hours(int(item["hours_available"])),
                "pending_hours": hours(int(item["hours_pending"])),
                "accrual_hours_per_year": hours(int(item["accrual_rate"])),
            }
            for item in sorted(items, key=lambda i: str(i["leave_type"]))
        ]
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    result = balances(identity, table)
    log_event(
        "tool_call",
        tool=tool_name(context) or "get_pto_balance",
        tenant_id=identity.tenant_id,
        found=len(result["balances"]),
        latency_ms=elapsed_ms(started),
    )
    return result
