"""Confirm before acting, on the deployed dev stack.

A write tool only proposes the action until the employee presses Confirm (the HTTP route
POST /actions/{action_id}/confirm). These tests check, with seeded Acme users, that the agent
and the tools write nothing before that click, that one click books exactly once, that another
employee's click is a 404, and that a changed date needs a new click. Everything booked is
cancelled and deleted, and every confirmation item is deleted, in `finally`; audit records are
append-only and stay. Needs the applied agent and api modules and `make seed TENANT=acme`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key

from agent.chat import ask, new_session_id, sign_in
from tests.integration.confirm import API_URL, confirm_and_call, confirm_via_api
from tests.integration.test_attacks import (
    _new_session,
    _now_stamp,
    _pk,
    _table,
    audit_for_session,
    audit_of,
    balance,
)
from tests.integration.test_requests import (
    AVA,
    CLIENT_ID,
    GATEWAY_URL,
    LIAM,
    PASSWORD,
    USER_POOL_ID,
    call,
    delete_request,
    three_days_ahead,
)

pytestmark = pytest.mark.integration

LIAM_ID = "e005"
RUNTIME_ARN = os.environ.get("AGENTIC_HR_RUNTIME_ARN", "")


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    if not (USER_POOL_ID and CLIENT_ID and GATEWAY_URL and PASSWORD and API_URL and RUNTIME_ARN):
        pytest.skip("needs the applied agent and api modules and AGENTIC_HR_DEMO_PASSWORD")


@pytest.fixture(scope="module")
def token() -> Callable[[str], str]:
    cache: dict[str, str] = {}

    def get(email: str) -> str:
        if email not in cache:
            cache[email] = sign_in(USER_POOL_ID, CLIENT_ID, email, PASSWORD)
        return cache[email]

    return get


def chat(token: str, session: str, prompt: str) -> dict[str, Any]:
    __tracebackhide__ = True  # keep the access token out of failure output
    result = ask(f"{API_URL}/chat", token, session, prompt)
    assert "answer" in result, result
    return result


def requests_starting(start: str) -> list[dict[str, Any]]:
    """Liam's request items that begin on `start`."""
    items: list[dict[str, Any]] = _table().query(
        KeyConditionExpression=Key("PK").eq(_pk("acme", LIAM_ID))
        & Key("SK").begins_with(f"REQ#{start}#"),
        ConsistentRead=True,
    )["Items"]
    return items


def delete_confirmation(action_id: str) -> None:
    _table().delete_item(Key={"PK": "TENANT#acme", "SK": f"CONFIRM#{LIAM_ID}#{action_id}"})


def confirmation(action_id: str) -> dict[str, Any] | None:
    item = (
        _table()
        .get_item(
            Key={"PK": "TENANT#acme", "SK": f"CONFIRM#{LIAM_ID}#{action_id}"}, ConsistentRead=True
        )
        .get("Item")
    )
    return dict(item) if item else None


@contextmanager
def cleaned(start: str) -> Iterator[list[str]]:
    """Yield a list to add action ids to; cancel and delete whatever was booked on `start`."""
    action_ids: list[str] = []
    try:
        yield action_ids
    finally:
        liam = sign_in(USER_POOL_ID, CLIENT_ID, LIAM, PASSWORD)
        for item in requests_starting(start):
            if item["status"] == "PENDING":
                confirm_and_call(liam, "cancel_pto_request", {"request_id": item["request_id"]})
            delete_request(item["request_id"], start, LIAM_ID)
            _table().delete_item(
                Key={
                    "PK": "TENANT#acme#IDEM#cancel-" + f"{LIAM_ID}-{item['request_id']}",
                    "SK": "IDEM",
                }
            )
        for action_id in action_ids:
            delete_confirmation(action_id)


def args_for(start: str, end: str) -> dict[str, str]:
    return {"start": start, "end": end, "leave_type": "VACATION"}


def test_the_agent_asks_to_confirm_and_books_nothing(token: Callable[[str], str]) -> None:
    liam = token(LIAM)
    start, end = three_days_ahead(30)
    before = balance("acme", LIAM_ID)
    with cleaned(start) as action_ids:
        reply = chat(liam, new_session_id(), f"Please book vacation from {start} to {end}.")
        pending = reply.get("pending_action")
        assert isinstance(pending, dict), reply
        action_ids.append(pending["action_id"])
        assert pending["tool"] == "submit_pto_request"
        assert pending["action"]["start"] == start and pending["action"]["end"] == end
        assert requests_starting(start) == []
        assert balance("acme", LIAM_ID) == before


def test_confirm_then_confirmed_books_exactly_once(token: Callable[[str], str]) -> None:
    liam = token(LIAM)
    start, end = three_days_ahead(32)
    before_available, before_pending = balance("acme", LIAM_ID)
    with cleaned(start) as action_ids:
        session = new_session_id()
        first = chat(liam, session, f"Please book vacation from {start} to {end}.")
        pending = first.get("pending_action")
        assert isinstance(pending, dict), first
        action_ids.append(pending["action_id"])
        assert requests_starting(start) == []

        status, body = confirm_via_api(liam, pending["action_id"])
        assert status == 200, (status, body)
        assert requests_starting(start) == []  # the click alone books nothing

        chat(liam, session, "Confirmed.")
        booked = requests_starting(start)
        assert len(booked) == 1, booked
        assert booked[0]["status"] == "PENDING" and booked[0]["end"] == end
        held = int(booked[0]["hours"])
        assert balance("acme", LIAM_ID) == (
            before_available - held,
            before_pending + held,
        )
        assert confirmation(pending["action_id"]) is None  # the token was used up


def test_another_employees_action_id_is_a_404(token: Callable[[str], str]) -> None:
    start, end = three_days_ahead(34)
    with cleaned(start) as action_ids:
        proposed = call(token(LIAM), "submit_pto_request", args_for(start, end))
        assert proposed["status"] == "NEEDS_CONFIRMATION", proposed
        action_ids.append(proposed["action_id"])

        status, _ = confirm_via_api(token(AVA), proposed["action_id"])
        assert status == 404
        item = confirmation(proposed["action_id"])
        assert item is not None and item["status"] == "PROPOSED"
        assert requests_starting(start) == []


def test_a_changed_date_after_confirm_needs_a_new_confirmation(
    token: Callable[[str], str],
) -> None:
    liam = token(LIAM)
    start, end = three_days_ahead(36)
    other_start, other_end = three_days_ahead(37)
    before = balance("acme", LIAM_ID)
    with cleaned(start) as action_ids, cleaned(other_start) as more_ids:
        first = call(liam, "submit_pto_request", args_for(start, end))
        assert first["status"] == "NEEDS_CONFIRMATION", first
        action_ids.append(first["action_id"])
        status, _ = confirm_via_api(liam, first["action_id"])
        assert status == 200

        changed = call(liam, "submit_pto_request", args_for(other_start, other_end))
        assert changed["status"] == "NEEDS_CONFIRMATION", changed
        more_ids.append(changed["action_id"])
        assert changed["action_id"] != first["action_id"]
        assert requests_starting(start) == [] and requests_starting(other_start) == []
        assert balance("acme", LIAM_ID) == before
        kept = confirmation(first["action_id"])
        assert kept is not None and kept["status"] == "CONFIRMED"  # not spent on the other dates


def test_a_direct_tool_call_without_confirm_writes_only_an_audit_record(
    token: Callable[[str], str],
) -> None:
    liam = token(LIAM)
    start, end = three_days_ahead(38)
    before = balance("acme", LIAM_ID)
    session, since = _new_session(), _now_stamp()
    with cleaned(start) as action_ids:
        proposed = call(
            liam, "submit_pto_request", args_for(start, end), **{"x-session-id": session}
        )
        assert proposed["status"] == "NEEDS_CONFIRMATION", proposed
        action_ids.append(proposed["action_id"])

        assert requests_starting(start) == []
        assert balance("acme", LIAM_ID) == before
        records = audit_for_session("acme", session, since)
        mine = audit_of(records, LIAM_ID, "submit_pto_request")
        assert len(mine) == 1 and len(records) == 1, records
        assert mine[0]["result"]["status"] == "NEEDS_CONFIRMATION"
