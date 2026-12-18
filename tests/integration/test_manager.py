"""Manager tools on the deployed gateway: inbox, decisions and the team calendar.

Liam (e005) books time off, his manager Sofia (e004) lists, approves or rejects it, and
another manager, Grace (e012), is refused. Calls go through the gateway, as in
test_requests; the workflow and the table are read with boto3, as in test_approval.
Cleanup is test-only: it restores Liam's balance and removes the approved request.
Needs the applied workflows module and `make seed TENANT=acme`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import boto3
import pytest

from tests.integration.confirm import confirm_and_call
from tests.integration.test_approval import (
    LIAM_ID,
    STATE_MACHINE_ARN,
    TABLE_NAME,
    TENANT,
    _require_workflow_stack,  # noqa: F401  (autouse fixture)
    wait_for,
)
from tests.integration.test_requests import (
    LIAM,
    booked,
    call,
    three_days_ahead,
    token,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.integration

SOFIA = "sofia.marquez@acme.example"
GRACE = "grace.whitfield@acme.example"


def _table() -> Any:
    region = STATE_MACHINE_ARN.split(":")[3]
    return boto3.resource("dynamodb", region_name=region).Table(TABLE_NAME)


def _balance_key() -> dict[str, str]:
    return {"PK": f"TENANT#{TENANT}#EMP#{LIAM_ID}", "SK": "BAL#VACATION"}


def _balance() -> tuple[int, int]:
    item = _table().get_item(Key=_balance_key(), ConsistentRead=True)["Item"]
    return int(item["hours_available"]), int(item["hours_pending"])


def _request_key(start: str, request_id: str) -> dict[str, str]:
    return {"PK": f"TENANT#{TENANT}#EMP#{LIAM_ID}", "SK": f"REQ#{start}#{request_id}"}


def _wait_for_token(start: str, request_id: str) -> None:
    def stored() -> bool:
        item = _table().get_item(Key=_request_key(start, request_id), ConsistentRead=True)
        return bool(item.get("Item", {}).get("task_token"))

    wait_for(stored, "the task token on the request")


def _execution_succeeds(request_id: str) -> None:
    sfn = boto3.client("stepfunctions", region_name=STATE_MACHINE_ARN.split(":")[3])

    def execution() -> dict[str, Any] | None:
        for ex in sfn.list_executions(stateMachineArn=STATE_MACHINE_ARN, maxResults=50)[
            "executions"
        ]:
            described = sfn.describe_execution(executionArn=ex["executionArn"])
            if request_id in described.get("input", ""):
                return dict(described)
        return None

    found = wait_for(execution, "the execution for the request")

    def finished() -> dict[str, Any] | None:
        described = sfn.describe_execution(executionArn=found["executionArn"])
        return dict(described) if described["status"] != "RUNNING" else None

    final = wait_for(finished, "the execution to finish", seconds=90)
    assert final["status"] == "SUCCEEDED", final


@contextmanager
def restored_after(start: str) -> Iterator[list[str]]:
    """Test-only cleanup: put Liam's balance back and delete the approved request."""
    available, pending = _balance()
    request_ids: list[str] = []
    try:
        yield request_ids
    finally:
        table = _table()
        for request_id in request_ids:
            key = _request_key(start, request_id)
            item = table.get_item(Key=key, ConsistentRead=True).get("Item")
            if item and item.get("idempotency_key"):
                table.delete_item(
                    Key={
                        "PK": f"TENANT#{TENANT}#IDEM#{item['idempotency_key']}",
                        "SK": "IDEM",
                    }
                )
            table.delete_item(Key=key)
        table.update_item(
            Key=_balance_key(),
            UpdateExpression="SET hours_available = :a, hours_pending = :p",
            ExpressionAttributeValues={":a": available, ":p": pending},
        )


def test_reject_frees_the_hours_and_only_the_approver_can_decide(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam, sofia, grace = token(LIAM), token(SOFIA), token(GRACE)
    start, end = three_days_ahead(14)
    before = _balance()

    with booked(liam, start, end) as result:
        assert result["status"] == "PENDING", result
        request_id = result["request_id"]
        _wait_for_token(start, request_id)

        mine = call(sofia, "list_pending_approvals", {})["requests"]
        assert request_id in [r["request_id"] for r in mine]
        theirs = call(grace, "list_pending_approvals", {})["requests"]
        assert request_id not in [r["request_id"] for r in theirs]

        refused = confirm_and_call(
            grace, "decide_request", {"request_id": request_id, "decision": "APPROVE"}
        )
        assert refused["status"] == "NOT_FOUND", refused

        decided = confirm_and_call(
            sofia,
            "decide_request",
            {"request_id": request_id, "decision": "REJECT", "reason": "Release week"},
        )
        assert decided["status"] == "REJECTED", decided
        assert _balance() == before

    _execution_succeeds(request_id)


def test_approve_keeps_the_hours_and_shows_on_the_team_calendar(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam, sofia = token(LIAM), token(SOFIA)
    start, end = three_days_ahead(16)

    with restored_after(start) as created:
        before_available, before_pending = _balance()
        with booked(liam, start, end) as result:
            assert result["status"] == "PENDING", result
            request_id = result["request_id"]
            created.append(request_id)
            _wait_for_token(start, request_id)

            decided = confirm_and_call(
                sofia, "decide_request", {"request_id": request_id, "decision": "APPROVE"}
            )
            assert decided["status"] == "APPROVED", decided

            available, pending = _balance()
            assert available < before_available
            assert pending == before_pending

            entries = call(sofia, "get_team_calendar", {"start": start, "end": end})["entries"]
            assert any(
                e["start"] == start and e["end"] == end and e["employee"] == "Liam Chen"
                for e in entries
            ), entries

        _execution_succeeds(request_id)
