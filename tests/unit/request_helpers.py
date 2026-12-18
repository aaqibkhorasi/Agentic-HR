"""A moto table shaped like the real one (with GSI1), seeded with Acme, for the request tools."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

from auth.pre_token import Identity
from seed.load import seed_table
from seed.model import load_seed

LIAM = Identity("acme", "e005", "employee")  # Engineering, manager e004, 240 h vacation
AVA = Identity("acme", "e006", "employee")  # Engineering, manager e004
MORGAN = Identity("acme", "e001", "manager")  # CEO, no manager
NOW = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)  # a Monday


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("TABLE_NAME", "hr-agent")
    with mock_aws():
        created = boto3.resource("dynamodb").create_table(
            TableName="hr-agent",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK", "GSI1PK", "GSI1SK")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "GSI1",
                    "KeySchema": [
                        {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                        {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        seed_table(created, load_seed("acme"))
        yield created


def balance(table: Any, who: Identity, leave_type: str = "VACATION") -> tuple[int, int]:
    item = table.get_item(
        Key={"PK": f"TENANT#{who.tenant_id}#EMP#{who.employee_id}", "SK": f"BAL#{leave_type}"},
        ConsistentRead=True,
    )["Item"]
    return int(item["hours_available"]), int(item["hours_pending"])


def items_with_prefix(table: Any, prefix: str) -> list[dict[str, Any]]:
    return [i for i in table.scan()["Items"] if str(i["PK"]).startswith(prefix)]


def audit_items(table: Any) -> list[dict[str, Any]]:
    return items_with_prefix(table, "TENANT#acme#AUDIT#")


def requests_of(table: Any, who: Identity) -> list[dict[str, Any]]:
    pk = f"TENANT#{who.tenant_id}#EMP#{who.employee_id}"
    return table.query(KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with("REQ#"))[
        "Items"
    ]


def confirm_action(table: Any, who: Identity, action_id: str) -> None:
    """What the confirm route does after the employee clicks Confirm."""
    table.update_item(
        Key={"PK": f"TENANT#{who.tenant_id}", "SK": f"CONFIRM#{who.employee_id}#{action_id}"},
        UpdateExpression="SET #s = :c, confirmed_at = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":c": "CONFIRMED", ":t": "2027-03-01T09:30:00.000+00:00"},
    )


def act_confirmed(
    call: Callable[..., dict[str, Any]],
    who: Identity,
    args: dict[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Propose, confirm and call again, so a test can act as the employee would."""
    first = call(who, args, table, now, session_id)
    if first["status"] != "NEEDS_CONFIRMATION":
        return first
    confirm_action(table, who, first["action_id"])
    return call(who, args, table, now, session_id)


def submit_confirmed(
    who: Identity,
    args: dict[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Book time off as the employee would: propose, confirm, submit."""
    from tools.submit_pto_request.handler import submit

    return act_confirmed(submit, who, args, table, now, session_id)


def cancel_confirmed(
    who: Identity,
    args: dict[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    from tools.cancel_pto_request.handler import cancel

    return act_confirmed(cancel, who, args, table, now, session_id)


def decide_confirmed(
    who: Identity,
    args: dict[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    from tools.decide_request.handler import decide

    return act_confirmed(decide, who, args, table, now, session_id)


def escalate_confirmed(
    who: Identity,
    args: dict[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    from tools.escalate_to_hr.handler import escalate

    return act_confirmed(escalate, who, args, table, now, session_id)


def confirmation_items(table: Any) -> list[dict[str, Any]]:
    return [
        i for i in items_with_prefix(table, "TENANT#acme") if str(i["SK"]).startswith("CONFIRM#")
    ]
