"""Approve and cancel racing on one pending request, on the deployed dev stack.

Two made-up acme users (p3test-emp and their manager p3test-mgr, both with Cognito users) are
created for the test and removed in a finally. For three rounds the employee submits a request,
the approval workflow holds its task token, the manager's approve and the employee's cancel
are both proposed and confirmed first, and then both are called at the same moment from two
threads, through the gateway and without the model. Exactly one must win, the loser must be
told the request is no longer pending (never ERROR), the hours must add up, the approval
execution must end SUCCEEDED and no task token may be left.

Also checks that the async dead-letter queue alarm exists and that the queue is empty.
Needs the applied workflows and observability modules and AGENTIC_HR_DEMO_PASSWORD.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key

from agent.chat import sign_in
from tests.integration.confirm import confirm_via_api
from tests.integration.test_approval import wait_for
from tests.integration.test_requests import (
    CLIENT_ID,
    GATEWAY_URL,
    PASSWORD,
    USER_POOL_ID,
    call,
    three_days_ahead,
)

pytestmark = pytest.mark.integration

STATE_MACHINE_ARN = os.environ.get("AGENTIC_HR_STATE_MACHINE_ARN", "")
TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
NAME_PREFIX = os.environ.get("AGENTIC_HR_NAME_PREFIX", "")
API_URL = os.environ.get("AGENTIC_HR_API_URL", "")

TENANT = "acme"
EMPLOYEE_ID = "p3test-emp"
MANAGER_ID = "p3test-mgr"
EMPLOYEE_EMAIL = f"{EMPLOYEE_ID}@acme.example"
MANAGER_EMAIL = f"{MANAGER_ID}@acme.example"
ROUNDS = 3
FIRST_WEEK = 30  # weeks ahead; each round uses its own week so requests never overlap


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    needed = (
        STATE_MACHINE_ARN,
        TABLE_NAME,
        NAME_PREFIX,
        API_URL,
        USER_POOL_ID,
        CLIENT_ID,
        GATEWAY_URL,
        PASSWORD,
    )
    if not all(needed):
        pytest.skip("needs the applied stack and AGENTIC_HR_DEMO_PASSWORD (make test-integration)")


def _region() -> str:
    return STATE_MACHINE_ARN.split(":")[3]


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb", region_name=_region()).Table(TABLE_NAME)


def _emp_pk(employee_id: str) -> str:
    return f"TENANT#{TENANT}#EMP#{employee_id}"


def _delete_partition(table: Any, pk: str) -> None:
    for item in table.query(KeyConditionExpression=Key("PK").eq(pk), ConsistentRead=True)["Items"]:
        table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})


def _cleanup(table: Any, cognito: Any) -> None:
    """Remove every item and Cognito user the test made; safe to run twice."""
    pk = f"TENANT#{TENANT}"
    emp_pk = _emp_pk(EMPLOYEE_ID)
    for item in table.query(KeyConditionExpression=Key("PK").eq(emp_pk), ConsistentRead=True)[
        "Items"
    ]:
        if item["SK"].startswith("REQ#"):
            request_id = item["request_id"]
            for idem in (
                item.get("idempotency_key"),
                f"cancel-{EMPLOYEE_ID}-{request_id}",
                f"decide-{MANAGER_ID}-{request_id}",
            ):
                if idem:
                    table.delete_item(Key={"PK": f"{pk}#IDEM#{idem}", "SK": "IDEM"})
    for owner in (EMPLOYEE_ID, MANAGER_ID):
        for item in table.query(
            KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(f"CONFIRM#{owner}#"),
            ConsistentRead=True,
        )["Items"]:
            table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        _delete_partition(table, _emp_pk(owner))
        table.delete_item(Key={"PK": pk, "SK": f"EMP#{owner}"})
    for email in (EMPLOYEE_EMAIL, MANAGER_EMAIL):
        with contextlib.suppress(cognito.exceptions.UserNotFoundException):
            cognito.admin_delete_user(UserPoolId=USER_POOL_ID, Username=email)


@pytest.fixture(scope="module")
def people(table: Any) -> Iterator[dict[str, str]]:
    """The fixture employee and manager (items and Cognito users); removed afterwards."""
    cognito = boto3.client("cognito-idp", region_name=USER_POOL_ID.split("_")[0])
    pk = f"TENANT#{TENANT}"
    meta = table.get_item(Key={"PK": pk, "SK": "META"}, ConsistentRead=True)["Item"]
    boss = str(meta["top_approver_id"])
    today = datetime.now(UTC).date().isoformat()
    try:
        for emp_id, role, manager_id, email in (
            (MANAGER_ID, "manager", boss, MANAGER_EMAIL),
            (EMPLOYEE_ID, "employee", MANAGER_ID, EMPLOYEE_EMAIL),
        ):
            table.put_item(
                Item={
                    "PK": pk,
                    "SK": f"EMP#{emp_id}",
                    "name": f"Racer {emp_id[-3:]}",
                    "email": email,
                    "role": role,
                    "department": "Engineering",
                    "title": "Fixture",
                    "start_date": today,
                    "manager_id": manager_id,
                }
            )
            table.put_item(
                Item={
                    "PK": _emp_pk(emp_id),
                    "SK": "BAL#VACATION",
                    "leave_type": "VACATION",
                    "hours_available": 20000,
                    "hours_pending": 0,
                    "accrual_rate": 12000,
                    "version": 1,
                }
            )
            cognito.admin_create_user(
                UserPoolId=USER_POOL_ID,
                Username=email,
                MessageAction="SUPPRESS",
                UserAttributes=[
                    {"Name": "email", "Value": email},
                    {"Name": "email_verified", "Value": "true"},
                    {"Name": "custom:tenant_id", "Value": TENANT},
                    {"Name": "custom:employee_id", "Value": emp_id},
                    {"Name": "custom:role", "Value": role},
                ],
            )
            cognito.admin_set_user_password(
                UserPoolId=USER_POOL_ID, Username=email, Password=PASSWORD, Permanent=True
            )
        yield {
            "employee": sign_in(USER_POOL_ID, CLIENT_ID, EMPLOYEE_EMAIL, PASSWORD),
            "manager": sign_in(USER_POOL_ID, CLIENT_ID, MANAGER_EMAIL, PASSWORD),
        }
    finally:
        _cleanup(table, cognito)


def _prepared(token: str, tool: str, args: dict[str, Any]) -> None:
    """Propose the action and press Confirm, so the next call acts."""
    __tracebackhide__ = True  # keep the access token out of failure output
    proposal = call(token, tool, args)
    assert proposal.get("status") == "NEEDS_CONFIRMATION", proposal
    status, body = confirm_via_api(token, proposal["action_id"])
    assert status == 200, (status, body)


def _confirmed_submit(token: str, args: dict[str, Any]) -> dict[str, Any]:
    __tracebackhide__ = True
    _prepared(token, "submit_pto_request", args)
    return call(token, "submit_pto_request", args)


def _balance(table: Any) -> tuple[int, int]:
    item = table.get_item(
        Key={"PK": _emp_pk(EMPLOYEE_ID), "SK": "BAL#VACATION"}, ConsistentRead=True
    )["Item"]
    return int(item["hours_available"]), int(item["hours_pending"])


def _request_item(table: Any, start: str, request_id: str) -> dict[str, Any]:
    item = table.get_item(
        Key={"PK": _emp_pk(EMPLOYEE_ID), "SK": f"REQ#{start}#{request_id}"}, ConsistentRead=True
    )["Item"]
    return dict(item)


def _execution_for(request_id: str) -> dict[str, Any] | None:
    sfn = boto3.client("stepfunctions", region_name=_region())
    for ex in sfn.list_executions(stateMachineArn=STATE_MACHINE_ARN, maxResults=50)["executions"]:
        described = sfn.describe_execution(executionArn=ex["executionArn"])
        if request_id in described.get("input", ""):
            return dict(described)
    return None


def _race(approve: Callable[[], dict[str, Any]], cancel: Callable[[], dict[str, Any]]) -> list[Any]:
    """Run both calls at the same moment; a thread that raises leaves the exception."""
    results: list[Any] = [None, None]
    gate = threading.Barrier(2)

    def run(index: int, fn: Callable[[], dict[str, Any]]) -> None:
        try:
            gate.wait(timeout=30)
            results[index] = fn()
        except Exception as err:  # noqa: BLE001 - reported by the assertions
            results[index] = err

    threads = [
        threading.Thread(target=run, args=(0, approve)),
        threading.Thread(target=run, args=(1, cancel)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    return results


@pytest.mark.parametrize("round_number", range(1, ROUNDS + 1))
def test_concurrent_approve_and_cancel_settle_on_one_outcome(
    table: Any, people: dict[str, str], round_number: int
) -> None:
    employee, manager = people["employee"], people["manager"]
    start, end = three_days_ahead(FIRST_WEEK + 2 * round_number)
    before_available, before_pending = _balance(table)

    submitted = _confirmed_submit(employee, {"start": start, "end": end, "leave_type": "VACATION"})
    assert submitted["status"] == "PENDING", submitted
    request_id = submitted["request_id"]
    held = _request_item(table, start, request_id)["hours"]
    assert (_balance(table)) == (before_available - held, before_pending + held)

    def token_stored() -> bool:
        return bool(_request_item(table, start, request_id).get("task_token"))

    wait_for(token_stored, "the task token on the request")

    approve_args = {"request_id": request_id, "decision": "APPROVE"}
    cancel_args = {"request_id": request_id}

    def proposed() -> dict[str, Any] | None:
        # The manager's queue is an index read, so it can lag a moment behind the table.
        reply = call(manager, "decide_request", approve_args)
        return reply if reply.get("status") == "NEEDS_CONFIRMATION" else None

    action = wait_for(proposed, "the request in the manager queue")
    status, body = confirm_via_api(manager, action["action_id"])
    assert status == 200, (status, body)
    _prepared(employee, "cancel_pto_request", cancel_args)

    approved, cancelled = _race(
        lambda: call(manager, "decide_request", approve_args),
        lambda: call(employee, "cancel_pto_request", cancel_args),
    )
    for outcome in (approved, cancelled):
        assert isinstance(outcome, dict), outcome
        assert outcome.get("status") != "ERROR", outcome

    wins = {
        "APPROVED": approved["status"] == "APPROVED",
        "CANCELLED": cancelled["status"] == "CANCELLED",
    }
    assert sum(wins.values()) == 1, (approved, cancelled)
    if wins["APPROVED"]:
        assert cancelled["status"] == "NOT_PENDING", cancelled
        final_status = "APPROVED"
    else:
        # The manager's queue entry is gone once the cancel commits, so the loser may be told
        # the request is not waiting on them rather than that it is no longer pending.
        assert approved["status"] in {"NOT_PENDING", "NOT_FOUND"}, approved
        final_status = "CANCELLED"

    item = _request_item(table, start, request_id)
    assert item["status"] == final_status, item
    assert "task_token" not in item, "a task token was left on the request"

    available, pending = _balance(table)
    assert pending == before_pending
    if final_status == "APPROVED":
        assert available == before_available - held  # the hours moved from pending to used
    else:
        assert available == before_available

    execution = wait_for(lambda: _execution_for(request_id), "the execution for the request")
    sfn = boto3.client("stepfunctions", region_name=_region())

    def finished() -> dict[str, Any] | None:
        described = sfn.describe_execution(executionArn=execution["executionArn"])
        return dict(described) if described["status"] != "RUNNING" else None

    final = wait_for(finished, "the execution to finish", seconds=90)
    assert final["status"] == "SUCCEEDED", final


def test_async_dead_letter_queue_alarm_exists_and_the_queue_is_empty() -> None:
    region = _region()
    alarm_name = f"{NAME_PREFIX}-async-dlq-not-empty"
    alarms = boto3.client("cloudwatch", region_name=region).describe_alarms(
        AlarmNames=[alarm_name]
    )["MetricAlarms"]
    assert [a["AlarmName"] for a in alarms] == [alarm_name]
    assert alarms[0]["MetricName"] == "ApproximateNumberOfMessagesVisible"

    sqs = boto3.client("sqs", region_name=region)
    url = sqs.get_queue_url(QueueName=f"{NAME_PREFIX}-async-dlq")["QueueUrl"]
    attrs = sqs.get_queue_attributes(
        QueueUrl=url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    assert int(attrs["ApproximateNumberOfMessages"]) == 0, attrs
    assert int(attrs["ApproximateNumberOfMessagesNotVisible"]) == 0, attrs
