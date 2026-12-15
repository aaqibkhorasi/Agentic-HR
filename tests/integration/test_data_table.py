"""Checks the deployed dev table: key design, manager queue, balance and idempotency guards.

Run with `make test-integration`. Each test writes synthetic items under a fresh
tenant id and deletes everything it wrote afterwards.
"""

import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

pytestmark = pytest.mark.integration

TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
MANAGER_ID = "mgr-1"
EMPLOYEE_ID = "emp-1"
IDEMPOTENCY_KEYS = ("k1",)  # every key the tests use, so cleanup needs no scan


@pytest.fixture(scope="module", autouse=True)
def _require_dev_stack() -> None:
    if not TABLE_NAME:
        pytest.skip("set AGENTIC_HR_TABLE_NAME (make test-integration)")


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb").Table(TABLE_NAME)


@pytest.fixture
def tenant(table: Any) -> Iterator[str]:
    """A fresh synthetic tenant. Deletes every item under its keys afterwards."""
    tenant_id = f"it-{uuid.uuid4().hex[:10]}"
    yield tenant_id

    partitions = [
        f"TENANT#{tenant_id}",
        f"TENANT#{tenant_id}#EMP#{EMPLOYEE_ID}",
    ]
    for pk in partitions:
        items = table.query(KeyConditionExpression=Key("PK").eq(pk))["Items"]
        for item in items:
            table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
    for key in IDEMPOTENCY_KEYS:
        table.delete_item(Key={"PK": f"TENANT#{tenant_id}#IDEM#{key}", "SK": "IDEM"})


def seed(table: Any, tenant_id: str, hours_available: int = 8000) -> None:
    """Tenant, one employee and one vacation balance (hours x 100)."""
    with table.batch_writer() as batch:
        batch.put_item(Item={"PK": f"TENANT#{tenant_id}", "SK": "META", "name": "Test Co"})
        batch.put_item(
            Item={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"EMP#{EMPLOYEE_ID}",
                "name": "Test Employee",
                "role": "employee",
                "manager_id": MANAGER_ID,
            }
        )
        batch.put_item(
            Item={
                "PK": f"TENANT#{tenant_id}#EMP#{EMPLOYEE_ID}",
                "SK": "BAL#VACATION",
                "hours_available": hours_available,
                "hours_pending": 0,
                "version": 1,
            }
        )


def request_item(tenant_id: str, request_id: str, hours: int) -> dict[str, Any]:
    return {
        "PK": f"TENANT#{tenant_id}#EMP#{EMPLOYEE_ID}",
        "SK": f"REQ#2027-01-10#{request_id}",
        "type": "VACATION",
        "hours": hours,
        "status": "PENDING",
        "approver_id": MANAGER_ID,
        "GSI1PK": f"TENANT#{tenant_id}#APPROVER#{MANAGER_ID}",
        "GSI1SK": "STATUS#PENDING#2026-12-15T10:00:00Z",
    }


def submit(table: Any, tenant_id: str, idempotency_key: str, hours: int) -> str:
    """The submit pattern from the data model, in one transaction:
    idempotency record + request + move hours from available to pending."""
    request_id = f"r_{uuid.uuid4().hex[:6]}"
    client = table.meta.client
    client.transact_write_items(
        TransactItems=[
            {
                "Put": {
                    "TableName": TABLE_NAME,
                    "Item": {
                        "PK": f"TENANT#{tenant_id}#IDEM#{idempotency_key}",
                        "SK": "IDEM",
                        "request_id": request_id,
                        "expires_at": int(time.time()) + 7 * 24 * 3600,
                    },
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {
                "Put": {
                    "TableName": TABLE_NAME,
                    "Item": request_item(tenant_id, request_id, hours),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {
                "Update": {
                    "TableName": TABLE_NAME,
                    "Key": {
                        "PK": f"TENANT#{tenant_id}#EMP#{EMPLOYEE_ID}",
                        "SK": "BAL#VACATION",
                    },
                    "UpdateExpression": (
                        "SET hours_available = hours_available - :h, "
                        "hours_pending = hours_pending + :h, version = version + :one"
                    ),
                    "ConditionExpression": "hours_available >= :h",
                    "ExpressionAttributeValues": {":h": hours, ":one": 1},
                }
            },
        ]
    )
    return request_id


def balance(table: Any, tenant_id: str) -> dict[str, Any]:
    item: dict[str, Any] = table.get_item(
        Key={"PK": f"TENANT#{tenant_id}#EMP#{EMPLOYEE_ID}", "SK": "BAL#VACATION"},
        ConsistentRead=True,
    )["Item"]
    return item


def cancel_reasons(exc: ClientError) -> list[str]:
    return [r.get("Code", "None") for r in exc.response.get("CancellationReasons", [])]


def test_items_round_trip_under_tenant_keys(table: Any, tenant: str) -> None:
    seed(table, tenant)

    employees = table.query(
        KeyConditionExpression=Key("PK").eq(f"TENANT#{tenant}") & Key("SK").begins_with("EMP#"),
        ConsistentRead=True,
    )["Items"]

    assert [e["SK"] for e in employees] == [f"EMP#{EMPLOYEE_ID}"]
    assert balance(table, tenant)["hours_available"] == 8000


def test_submit_moves_hours_and_appears_in_manager_queue(table: Any, tenant: str) -> None:
    seed(table, tenant)

    request_id = submit(table, tenant, idempotency_key="k1", hours=1600)

    bal = balance(table, tenant)
    assert (bal["hours_available"], bal["hours_pending"], bal["version"]) == (6400, 1600, 2)

    # GSI reads are eventually consistent: poll briefly.
    queue: list[dict[str, Any]] = []
    for _ in range(20):
        queue = table.query(
            IndexName="GSI1",
            KeyConditionExpression=Key("GSI1PK").eq(f"TENANT#{tenant}#APPROVER#{MANAGER_ID}")
            & Key("GSI1SK").begins_with("STATUS#PENDING#"),
        )["Items"]
        if queue:
            break
        time.sleep(0.5)
    assert [q["SK"] for q in queue] == [f"REQ#2027-01-10#{request_id}"]


def test_retry_with_same_idempotency_key_is_rejected(table: Any, tenant: str) -> None:
    seed(table, tenant)
    submit(table, tenant, idempotency_key="k1", hours=800)

    with pytest.raises(ClientError) as exc_info:
        submit(table, tenant, idempotency_key="k1", hours=800)

    assert exc_info.value.response["Error"]["Code"] == "TransactionCanceledException"
    assert cancel_reasons(exc_info.value)[0] == "ConditionalCheckFailed"
    bal = balance(table, tenant)
    assert (bal["hours_available"], bal["hours_pending"]) == (7200, 800)


def test_balance_cannot_go_negative(table: Any, tenant: str) -> None:
    seed(table, tenant, hours_available=800)

    with pytest.raises(ClientError) as exc_info:
        submit(table, tenant, idempotency_key="k1", hours=1600)

    assert exc_info.value.response["Error"]["Code"] == "TransactionCanceledException"
    assert cancel_reasons(exc_info.value)[2] == "ConditionalCheckFailed"
    bal = balance(table, tenant)
    assert (bal["hours_available"], bal["hours_pending"], bal["version"]) == (800, 0, 1)
