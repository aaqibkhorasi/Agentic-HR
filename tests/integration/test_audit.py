"""Every tool call leaves one audit record on the deployed stack.

Calls tools through the gateway as a seeded Acme user, then reads today's audit partition.
Needs the applied agent module and `make seed TENANT=acme`.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key

from tests.integration.test_requests import (
    CLIENT_ID,
    GATEWAY_URL,
    LIAM,
    PASSWORD,
    USER_POOL_ID,
    call,
    token,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.integration

TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
LIAM_ID = "e005"
TENANT = "acme"


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    if not (TABLE_NAME and USER_POOL_ID and CLIENT_ID and GATEWAY_URL and PASSWORD):
        pytest.skip("needs the applied agent module and AGENTIC_HR_DEMO_PASSWORD")


def audit_records(day: str) -> list[dict[str, Any]]:
    table = boto3.resource("dynamodb").Table(TABLE_NAME)
    condition = Key("PK").eq(f"TENANT#{TENANT}#AUDIT#{day}")
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"KeyConditionExpression": condition, "ConsistentRead": True}
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def wait_for(find: Callable[[], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    found = find()
    for _ in range(5):
        if found:
            break
        time.sleep(1)
        found = find()
    return found


def test_session_id_lands_on_the_record_of_a_read_call(token: Callable[[str], str]) -> None:  # noqa: F811
    session = f"it-{uuid.uuid4().hex}"
    day = datetime.now(UTC).date().isoformat()
    call(token(LIAM), "get_pto_balance", {}, **{"x-session-id": session})

    def find() -> list[dict[str, Any]]:
        return [r for r in audit_records(day) if r.get("session_id") == session]

    records = wait_for(find)
    assert len(records) == 1, records
    record = records[0]
    assert record["tool"] == "get_pto_balance"
    assert record["actor_id"] == LIAM_ID
    assert "hours" not in str(record["result"]).lower()


@pytest.mark.parametrize("bad", ["bad id with spaces", "bad;id", "x" * 200])
def test_a_malformed_session_id_never_reaches_the_record(
    token: Callable[[str], str],  # noqa: F811
    bad: str,
) -> None:
    started = datetime.now(UTC).isoformat(timespec="milliseconds")
    day = started[:10]
    call(token(LIAM), "get_my_requests", {}, **{"x-session-id": bad})

    def find() -> list[dict[str, Any]]:
        mine = [
            r
            for r in audit_records(day)
            if r["tool"] == "get_my_requests"
            and r["actor_id"] == LIAM_ID
            and str(r["SK"]).split("#")[1] >= started
        ]
        return sorted(mine, key=lambda r: str(r["SK"]))[-1:]

    records = wait_for(find)
    assert records, "no audit record for the call"
    assert "session_id" not in records[0]
