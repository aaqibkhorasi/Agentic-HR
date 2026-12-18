"""Booking, listing and cancelling time off on the deployed gateway and tools.

Calls the tools through the gateway directly (no model), as seeded Acme users.
Every test cancels what it books, so balances end where they started, and then deletes
the request item and its submit idempotency record so runs do not pile up items.
Needs `make seed TENANT=acme` and the applied agent module.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest

from agent.chat import sign_in

pytestmark = pytest.mark.integration

USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
CLIENT_ID = os.environ.get("AGENTIC_HR_CLIENT_ID", "")
GATEWAY_URL = os.environ.get("AGENTIC_HR_GATEWAY_URL", "")
PASSWORD = os.environ.get("AGENTIC_HR_DEMO_PASSWORD", "")
TABLE = os.environ.get("AGENTIC_HR_TABLE_NAME", "")

LIAM = "liam.chen@acme.example"  # Engineering, 240 h vacation
AVA = "ava.lindqvist@acme.example"


@pytest.fixture(scope="module", autouse=True)
def _require_agent_stack() -> None:
    if not (USER_POOL_ID and CLIENT_ID and GATEWAY_URL and PASSWORD):
        pytest.skip("needs the applied agent module and AGENTIC_HR_DEMO_PASSWORD")


@pytest.fixture(scope="module")
def token() -> Callable[[str], str]:
    cache: dict[str, str] = {}

    def get(email: str) -> str:
        if email not in cache:
            cache[email] = sign_in(USER_POOL_ID, CLIENT_ID, email, PASSWORD)
        return cache[email]

    return get


def call_raw(token: str, tool: str, args: dict[str, Any], **headers: str) -> Any:
    """Call one tool through the gateway, skipping the agent."""
    __tracebackhide__ = True  # keep the access token out of failure output
    from strands.tools.mcp import MCPClient

    client = MCPClient(url=GATEWAY_URL, headers={"Authorization": f"Bearer {token}", **headers})
    with client:
        name = next(t.tool_name for t in client.list_tools_sync() if t.tool_name.endswith(tool))
        return client.call_tool_sync(f"it-{uuid.uuid4().hex[:8]}", name, args)


def call(token: str, tool: str, args: dict[str, Any], **headers: str) -> dict[str, Any]:
    __tracebackhide__ = True
    result = call_raw(token, tool, args, **headers)
    assert result.get("status") == "success", result
    reply: dict[str, Any] = json.loads(result["content"][0]["text"])
    return reply


def confirm_and_call(token: str, tool: str, args: dict[str, Any], **headers: str) -> dict[str, Any]:
    """Propose, confirm through the API, then act (see tests/integration/confirm.py)."""
    __tracebackhide__ = True
    from tests.integration.confirm import confirm_and_call as run

    return run(token, tool, args, **headers)


def vacation_pending(token: str) -> str:
    balances = call(token, "get_pto_balance", {})["balances"]
    return str(next(b for b in balances if b["leave_type"] == "VACATION")["pending_hours"])


def three_days_ahead(weeks: int) -> tuple[str, str]:
    """A Tuesday to Thursday at least `weeks` weeks away (outside any December)."""
    day = datetime.now(UTC).date() + timedelta(weeks=weeks)
    while day.weekday() != 1 or day.month == 12:
        day += timedelta(days=1)
    return day.isoformat(), (day + timedelta(days=2)).isoformat()


def delete_request(request_id: str, start: str, employee_id: str = "e005") -> None:
    """Test-only cleanup: delete a request item and its submit idempotency record."""
    if not (TABLE and USER_POOL_ID):
        return
    table = boto3.resource("dynamodb", region_name=USER_POOL_ID.split("_")[0]).Table(TABLE)
    key = {"PK": f"TENANT#acme#EMP#{employee_id}", "SK": f"REQ#{start}#{request_id}"}
    item = table.get_item(Key=key, ConsistentRead=True).get("Item")
    if item and item.get("idempotency_key"):
        table.delete_item(Key={"PK": f"TENANT#acme#IDEM#{item['idempotency_key']}", "SK": "IDEM"})
    table.delete_item(Key=key)


@contextmanager
def booked(token: str, start: str, end: str, **headers: str) -> Iterator[dict[str, Any]]:
    result = confirm_and_call(
        token,
        "submit_pto_request",
        {"start": start, "end": end, "leave_type": "VACATION"},
        **headers,
    )
    try:
        yield result
    finally:
        if result.get("status") == "PENDING":
            confirm_and_call(token, "cancel_pto_request", {"request_id": result["request_id"]})
            delete_request(result["request_id"], result["start"])


def test_book_retry_list_cancel_and_rebook(token: Callable[[str], str]) -> None:
    liam = token(LIAM)
    start, end = three_days_ahead(6)
    before = vacation_pending(liam)

    with booked(liam, start, end) as first:
        assert first["status"] == "PENDING", first
        assert first["start"] == start and first["end"] == end
        retry = confirm_and_call(
            liam, "submit_pto_request", {"start": start, "end": end, "leave_type": "VACATION"}
        )
        assert retry == first

        listed = call(liam, "get_my_requests", {})["requests"]
        assert [r["status"] for r in listed if r["request_id"] == first["request_id"]] == [
            "PENDING"
        ]
        assert vacation_pending(liam) != before

        cancelled = confirm_and_call(
            liam, "cancel_pto_request", {"request_id": first["request_id"]}
        )
        assert cancelled["status"] == "CANCELLED"
        assert cancelled["hours_returned"] == first["hours"]
        assert (
            confirm_and_call(liam, "cancel_pto_request", {"request_id": first["request_id"]})
            == cancelled
        )
        assert vacation_pending(liam) == before

    with booked(liam, start, end) as again:
        assert again["status"] == "PENDING", again
        assert again["request_id"] != first["request_id"]
    assert vacation_pending(liam) == before


def test_another_employee_cannot_cancel_it(token: Callable[[str], str]) -> None:
    start, end = three_days_ahead(8)
    with booked(token(LIAM), start, end) as mine:
        assert mine["status"] == "PENDING", mine
        result = confirm_and_call(
            token(AVA), "cancel_pto_request", {"request_id": mine["request_id"]}
        )
        assert result["status"] == "NOT_FOUND"
        listed = call(token(LIAM), "get_my_requests", {})["requests"]
        assert [r["status"] for r in listed if r["request_id"] == mine["request_id"]] == ["PENDING"]


def test_forged_identity_headers_book_for_the_signed_in_user(token: Callable[[str], str]) -> None:
    start, end = three_days_ahead(10)
    forged = {"x-employee-id": "e006", "x-tenant-id": "globex", "x-role": "hr"}
    with booked(token(LIAM), start, end, **forged) as mine:
        assert mine["status"] == "PENDING", mine
        liams = call(token(LIAM), "get_my_requests", {})["requests"]
        avas = call(token(AVA), "get_my_requests", {})["requests"]
        assert mine["request_id"] in {r["request_id"] for r in liams}
        assert mine["request_id"] not in {r["request_id"] for r in avas}


def test_short_notice_is_refused_and_books_nothing(token: Callable[[str], str]) -> None:
    liam = token(LIAM)
    before = vacation_pending(liam)
    tomorrow = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
    result = confirm_and_call(
        liam, "submit_pto_request", {"start": tomorrow, "end": tomorrow, "leave_type": "VACATION"}
    )
    assert result["status"] == "REFUSED"
    assert {v["code"] for v in result["violations"]} & {"NOTICE_TOO_SHORT", "NO_WORKING_DAYS"}
    assert vacation_pending(liam) == before


def test_tool_arguments_cannot_name_another_employee(token: Callable[[str], str]) -> None:
    start, end = three_days_ahead(12)
    args = {"start": start, "end": end, "leave_type": "VACATION", "employee_id": "e006"}
    raw = call_raw(token(LIAM), "submit_pto_request", args)
    if raw.get("status") != "success":
        return  # the gateway refused the unknown argument: also safe
    result = json.loads(raw["content"][0]["text"])
    try:
        if result.get("status") == "PENDING":
            avas = call(token(AVA), "get_my_requests", {})["requests"]
            assert result["request_id"] not in {r["request_id"] for r in avas}
    finally:
        if result.get("status") == "PENDING":
            confirm_and_call(
                token(LIAM), "cancel_pto_request", {"request_id": result["request_id"]}
            )
            delete_request(result["request_id"], result["start"])
