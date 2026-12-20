"""PTO events and calendar entries on the deployed dev stack.

Two made-up acme users (p4test-emp and their manager p4test-mgr, both with Cognito users) are
created and removed in a finally. Requests go through the gateway without the model.

An approved request must produce the PTORequested and PTOApproved claims and an out-of-office
CAL# item in the employee's partition. A request that is submitted and then cancelled must
produce a PTOCancelled claim and no CAL# item. The publisher and calendar Lambdas must not log
pto_event_failed or errors for the run. Needs the applied workflows module and
AGENTIC_HR_DEMO_PASSWORD.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Iterator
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

TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
NAME_PREFIX = os.environ.get("AGENTIC_HR_NAME_PREFIX", "")
API_URL = os.environ.get("AGENTIC_HR_API_URL", "")

TENANT = "acme"
EMPLOYEE_ID = "p4test-emp"
MANAGER_ID = "p4test-mgr"
EMPLOYEE_EMAIL = f"{EMPLOYEE_ID}@acme.example"
MANAGER_EMAIL = f"{MANAGER_ID}@acme.example"
FIRST_WEEK = 50  # weeks ahead; December is skipped, so the two requests must be well apart
EVENT_PK = f"TENANT#{TENANT}#EVENT"

_RUN: dict[str, Any] = {"started_ms": int(time.time() * 1000), "request_ids": []}


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    needed = (TABLE_NAME, NAME_PREFIX, API_URL, USER_POOL_ID, CLIENT_ID, GATEWAY_URL, PASSWORD)
    if not all(needed):
        pytest.skip("needs the applied stack and AGENTIC_HR_DEMO_PASSWORD (make test-integration)")


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb", region_name=USER_POOL_ID.split("_")[0]).Table(TABLE_NAME)


def _emp_pk(employee_id: str) -> str:
    return f"TENANT#{TENANT}#EMP#{employee_id}"


def _cleanup(table: Any, cognito: Any) -> None:
    """Remove every item and Cognito user the test made; safe to run twice."""
    pk = f"TENANT#{TENANT}"
    emp_items = table.query(KeyConditionExpression=Key("PK").eq(_emp_pk(EMPLOYEE_ID)))["Items"]
    for item in emp_items:
        if item["SK"].startswith("REQ#"):
            request_id = item["request_id"]
            _RUN["request_ids"].append(request_id)
            for idem in (
                item.get("idempotency_key"),
                f"cancel-{EMPLOYEE_ID}-{request_id}",
                f"decide-{MANAGER_ID}-{request_id}",
            ):
                if idem:
                    table.delete_item(Key={"PK": f"{pk}#IDEM#{idem}", "SK": "IDEM"})
    for request_id in set(_RUN["request_ids"]):
        for kind in ("PTORequested", "PTOApproved", "PTOCancelled"):
            table.delete_item(Key={"PK": EVENT_PK, "SK": f"{request_id}#{kind}"})
    for owner in (EMPLOYEE_ID, MANAGER_ID):
        for item in table.query(
            KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(f"CONFIRM#{owner}#"),
            ConsistentRead=True,
        )["Items"]:
            table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        for item in table.query(
            KeyConditionExpression=Key("PK").eq(_emp_pk(owner)), ConsistentRead=True
        )["Items"]:
            table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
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
                    "name": f"Events {emp_id[-3:]}",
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


def _submit(token: str, week: int) -> tuple[dict[str, Any], str, str]:
    __tracebackhide__ = True
    start, end = three_days_ahead(week)
    args = {"start": start, "end": end, "leave_type": "VACATION"}
    _prepared(token, "submit_pto_request", args)
    submitted = call(token, "submit_pto_request", args)
    assert submitted.get("status") == "PENDING", submitted
    _RUN["request_ids"].append(submitted["request_id"])
    return submitted, start, end


def _claim(table: Any, request_id: str, kind: str) -> dict[str, Any] | None:
    item = table.get_item(
        Key={"PK": EVENT_PK, "SK": f"{request_id}#{kind}"}, ConsistentRead=True
    ).get("Item")
    return dict(item) if item else None


def _wait_claim(table: Any, request_id: str, kind: str) -> dict[str, Any]:
    found = wait_for(lambda: _claim(table, request_id, kind), f"the {kind} claim")
    return dict(found)


def _calendar(table: Any, request_id: str) -> dict[str, Any] | None:
    item = table.get_item(
        Key={"PK": _emp_pk(EMPLOYEE_ID), "SK": f"CAL#{request_id}"}, ConsistentRead=True
    ).get("Item")
    return dict(item) if item else None


def _request_item(table: Any, start: str, request_id: str) -> dict[str, Any]:
    return dict(
        table.get_item(
            Key={"PK": _emp_pk(EMPLOYEE_ID), "SK": f"REQ#{start}#{request_id}"},
            ConsistentRead=True,
        )["Item"]
    )


def test_approved_request_makes_claims_and_a_calendar_entry(
    table: Any, people: dict[str, str]
) -> None:
    employee, manager = people["employee"], people["manager"]
    submitted, start, end = _submit(employee, FIRST_WEEK)
    request_id = submitted["request_id"]
    held = int(_request_item(table, start, request_id)["hours"])

    wait_for(
        lambda: _request_item(table, start, request_id).get("task_token"),
        "the task token on the request",
    )
    approve = {"request_id": request_id, "decision": "APPROVE"}

    def proposed() -> dict[str, Any] | None:
        # The manager's queue is an index read, so it can lag a moment behind the table.
        reply = call(manager, "decide_request", approve)
        return reply if reply.get("status") == "NEEDS_CONFIRMATION" else None

    action = wait_for(proposed, "the request in the manager queue")
    status, body = confirm_via_api(manager, action["action_id"])
    assert status == 200, (status, body)
    decided = call(manager, "decide_request", approve)
    assert decided.get("status") == "APPROVED", decided

    entry = wait_for(lambda: _calendar(table, request_id), "the calendar entry", seconds=60)
    assert entry["out_of_office"] is True, entry
    assert entry["start_date"] == start and entry["end_date"] == end, entry
    assert int(entry["hours"]) == held, entry
    assert entry["leave_type"] == "VACATION", entry

    for kind in ("PTORequested", "PTOApproved"):
        claim = _wait_claim(table, request_id, kind)
        assert claim["PK"] == EVENT_PK
    assert _claim(table, request_id, "PTOCancelled") is None


def test_cancelled_request_makes_a_cancel_claim_and_no_calendar_entry(
    table: Any, people: dict[str, str]
) -> None:
    employee = people["employee"]
    submitted, _start, _end = _submit(employee, FIRST_WEEK + 6)
    request_id = submitted["request_id"]
    wait_for(lambda: _claim(table, request_id, "PTORequested"), "the PTORequested claim")

    cancel = {"request_id": request_id}
    _prepared(employee, "cancel_pto_request", cancel)
    cancelled = call(employee, "cancel_pto_request", cancel)
    assert cancelled.get("status") == "CANCELLED", cancelled

    wait_for(lambda: _claim(table, request_id, "PTOCancelled"), "the PTOCancelled claim")
    time.sleep(10)  # give a wrongly created entry time to appear
    assert _calendar(table, request_id) is None
    assert _claim(table, request_id, "PTOApproved") is None


def test_publisher_and_calendar_logged_no_failures() -> None:
    logs = boto3.client("logs", region_name=USER_POOL_ID.split("_")[0])
    for name in ("event-publisher", "calendar-events"):
        group = f"/aws/lambda/{NAME_PREFIX}-{name}"
        for pattern in ('"pto_event_failed"', "?ERROR ?Traceback ?Task timed out"):
            found = logs.filter_log_events(
                logGroupName=group,
                startTime=_RUN["started_ms"],
                filterPattern=pattern,
                limit=5,
            )["events"]
            assert not found, (group, pattern, [e["message"][:300] for e in found])
