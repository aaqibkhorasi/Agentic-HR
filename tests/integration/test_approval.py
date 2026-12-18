"""A pending request starts the approval workflow, and cancelling it ends the workflow.

Books a request as a seeded Acme user, waits for the hold step to store the task token,
cancels, and waits for the execution to succeed. Needs the applied workflows module.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

import boto3
import pytest

from tests.integration.confirm import confirm_and_call
from tests.integration.test_requests import (
    CLIENT_ID,
    GATEWAY_URL,
    LIAM,
    PASSWORD,
    USER_POOL_ID,
    booked,
    three_days_ahead,
    token,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.integration

STATE_MACHINE_ARN = os.environ.get("AGENTIC_HR_STATE_MACHINE_ARN", "")
TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
LIAM_ID = "e005"
TENANT = "acme"


@pytest.fixture(scope="module", autouse=True)
def _require_workflow_stack() -> None:
    if not (
        STATE_MACHINE_ARN and TABLE_NAME and USER_POOL_ID and CLIENT_ID and GATEWAY_URL and PASSWORD
    ):
        pytest.skip("needs the applied workflows module and AGENTIC_HR_DEMO_PASSWORD")


def wait_for(check: Callable[[], Any], what: str, seconds: int = 60) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = check()
        if found:
            return found
        time.sleep(2)
    raise AssertionError(f"timed out waiting for {what}")


def test_cancel_resumes_the_waiting_workflow(token: Callable[[str], str]) -> None:  # noqa: F811
    region = STATE_MACHINE_ARN.split(":")[3]
    table = boto3.resource("dynamodb", region_name=region).Table(TABLE_NAME)
    sfn = boto3.client("stepfunctions", region_name=region)
    liam = token(LIAM)
    start, end = three_days_ahead(12)

    with booked(liam, start, end) as result:
        assert result["status"] == "PENDING", result
        key = {
            "PK": f"TENANT#{TENANT}#EMP#{LIAM_ID}",
            "SK": f"REQ#{start}#{result['request_id']}",
        }

        def token_stored() -> dict[str, Any] | None:
            item = table.get_item(Key=key, ConsistentRead=True).get("Item")
            return item if item and item.get("task_token") else None

        wait_for(token_stored, "the task token on the request")

        def execution_for_request() -> dict[str, Any] | None:
            for ex in sfn.list_executions(stateMachineArn=STATE_MACHINE_ARN, maxResults=50)[
                "executions"
            ]:
                described = sfn.describe_execution(executionArn=ex["executionArn"])
                if result["request_id"] in described.get("input", ""):
                    return dict(described)
            return None

        execution = wait_for(execution_for_request, "the execution for the request")
        assert execution["status"] == "RUNNING", execution

        cancelled = confirm_and_call(
            liam, "cancel_pto_request", {"request_id": result["request_id"]}
        )
        assert cancelled["status"] == "CANCELLED"

        def finished() -> dict[str, Any] | None:
            described = sfn.describe_execution(executionArn=execution["executionArn"])
            return dict(described) if described["status"] != "RUNNING" else None

        final = wait_for(finished, "the execution to finish")
        assert final["status"] == "SUCCEEDED", final
