"""get_my_requests: the caller's own requests, active first, without notes."""

from __future__ import annotations

from typing import Any

import pytest

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.request_helpers import AVA, LIAM, NOW, table
from tests.unit.request_helpers import cancel_confirmed as cancel
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import tool_context
from tools.get_my_requests.handler import MAX_REQUESTS, OWN_ONLY_NOTE, handler, my_requests

__all__ = ["table"]


def book(start: str, end: str, leave_type: str = "VACATION", who: Any = LIAM) -> Any:
    def go(t: Any) -> dict[str, Any]:
        return submit(
            who, {"start": start, "end": end, "leave_type": leave_type, "note": "private"}, t, NOW
        )

    return go


def test_lists_own_requests_active_first(table: Any) -> None:
    april = book("2027-04-05", "2027-04-09")(table)
    june = book("2027-06-07", "2027-06-07", "SICK")(table)
    cancel(LIAM, {"request_id": april["request_id"]}, table, NOW)

    result = my_requests(LIAM, table)

    assert result == {
        "requests": [
            {
                "request_id": june["request_id"],
                "leave_type": "SICK",
                "start": "2027-06-07",
                "end": "2027-06-07",
                "hours": "8.00",
                "status": "PENDING",
                "created_at": "2027-03-01T09:30:00.000+00:00",
            },
            {
                "request_id": april["request_id"],
                "leave_type": "VACATION",
                "start": "2027-04-05",
                "end": "2027-04-09",
                "hours": "40.00",
                "status": "CANCELLED",
                "created_at": "2027-03-01T09:30:00.000+00:00",
            },
        ],
        "scope_note": OWN_ONLY_NOTE,
    }
    assert "private" not in str(result)


def test_other_employees_requests_are_not_listed(table: Any) -> None:
    book("2027-04-05", "2027-04-09", who=AVA)(table)
    assert my_requests(LIAM, table) == {
        "requests": [],
        "message": "You have no requests.",
        "scope_note": OWN_ONLY_NOTE,
    }


def test_an_approver_gets_no_scope_note(table: Any) -> None:
    sofia = Identity("acme", "e004", "manager")
    assert "scope_note" not in my_requests(sofia, table)


def test_the_list_is_capped(table: Any) -> None:
    for n in range(MAX_REQUESTS + 3):
        table.put_item(
            Item={
                "PK": "TENANT#acme#EMP#e005",
                "SK": f"REQ#2027-05-{n % 28 + 1:02d}#r_{n:012x}",
                "request_id": f"r_{n:012x}",
                "leave_type": "SICK",
                "start": f"2027-05-{n % 28 + 1:02d}",
                "end": f"2027-05-{n % 28 + 1:02d}",
                "hours": 800,
                "status": "CANCELLED",
                "created_at": "2027-03-01T09:30:00.000+00:00",
            }
        )
    result = my_requests(LIAM, table)
    assert len(result["requests"]) == MAX_REQUESTS
    assert result["requests"][0]["start"] == "2027-05-28"
    assert result["message"] == (
        f"Showing all 0 active requests and the {MAX_REQUESTS} with the latest start dates "
        f"of {MAX_REQUESTS + 3} past or closed requests."
    )


def put_request(table: Any, n: int, status: str, start: str) -> None:
    table.put_item(
        Item={
            "PK": "TENANT#acme#EMP#e005",
            "SK": f"REQ#{start}#r_{n:012x}",
            "request_id": f"r_{n:012x}",
            "leave_type": "VACATION",
            "start": start,
            "end": start,
            "hours": 800,
            "status": status,
            "created_at": "2027-03-01T09:30:00.000+00:00",
        }
    )


def test_an_old_pending_request_is_not_hidden_behind_newer_closed_ones(table: Any) -> None:
    for n in range(60):
        put_request(table, n, "CANCELLED", f"2028-{n % 12 + 1:02d}-{n % 28 + 1:02d}")
    put_request(table, 100, "PENDING", "2027-04-05")

    result = my_requests(LIAM, table)

    assert len(result["requests"]) == MAX_REQUESTS
    assert result["requests"][0]["request_id"] == f"r_{100:012x}"
    assert result["requests"][0]["status"] == "PENDING"
    assert result["message"] == (
        f"Showing all 1 active requests and the {MAX_REQUESTS - 1} with the latest start "
        "dates of 60 past or closed requests."
    )


def test_active_requests_come_first_soonest_start_first_then_closed_latest_first(
    table: Any,
) -> None:
    put_request(table, 1, "CANCELLED", "2027-09-01")
    put_request(table, 2, "APPROVED", "2027-08-01")
    put_request(table, 3, "REJECTED", "2027-10-01")
    put_request(table, 4, "PENDING", "2027-06-01")

    result = my_requests(LIAM, table)

    assert [(r["status"], r["start"]) for r in result["requests"]] == [
        ("PENDING", "2027-06-01"),
        ("APPROVED", "2027-08-01"),
        ("REJECTED", "2027-10-01"),
        ("CANCELLED", "2027-09-01"),
    ]
    assert "message" not in result


def test_more_active_requests_than_the_cap_show_the_soonest(table: Any) -> None:
    for n in range(MAX_REQUESTS + 2):
        put_request(table, n, "PENDING", f"2028-{n // 28 + 1:02d}-{n % 28 + 1:02d}")
    put_request(table, 500, "CANCELLED", "2029-01-01")

    result = my_requests(LIAM, table)

    assert len(result["requests"]) == MAX_REQUESTS
    assert {r["status"] for r in result["requests"]} == {"PENDING"}
    assert result["requests"][0]["start"] == "2028-01-01"
    assert result["requests"][-1]["start"] == "2028-02-22"
    assert result["message"] == (
        f"You have {MAX_REQUESTS + 2} active requests; showing the {MAX_REQUESTS} that start "
        "soonest. None of your 1 past or closed requests are shown."
    )


def test_the_handler_reads_identity_from_headers_only(table: Any) -> None:
    book("2027-04-05", "2027-04-09")(table)
    headers = {"x-tenant-id": "acme", "x-employee-id": "e006", "x-role": "employee"}
    result = handler({"employee_id": "e005"}, tool_context(headers, "requests___get_my_requests"))
    assert result["requests"] == []


def test_the_handler_refuses_a_call_without_identity(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler({}, tool_context(None))
