"""get_my_requests: the caller's own requests, newest first, without notes."""

from __future__ import annotations

from typing import Any

import pytest

from auth.pre_token import InvalidIdentityError
from tests.unit.request_helpers import AVA, LIAM, NOW, table
from tests.unit.tool_helpers import tool_context
from tools.cancel_pto_request.handler import cancel
from tools.get_my_requests.handler import MAX_REQUESTS, handler, my_requests
from tools.submit_pto_request.handler import submit

__all__ = ["table"]


def book(start: str, end: str, leave_type: str = "VACATION", who: Any = LIAM) -> Any:
    def go(t: Any) -> dict[str, Any]:
        return submit(
            who, {"start": start, "end": end, "leave_type": leave_type, "note": "private"}, t, NOW
        )

    return go


def test_lists_own_requests_newest_start_first(table: Any) -> None:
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
        ]
    }
    assert "private" not in str(result)


def test_other_employees_requests_are_not_listed(table: Any) -> None:
    book("2027-04-05", "2027-04-09", who=AVA)(table)
    assert my_requests(LIAM, table) == {"requests": [], "message": "You have no requests."}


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
    assert "showing the newest" in result["message"]


def test_the_handler_reads_identity_from_headers_only(table: Any) -> None:
    book("2027-04-05", "2027-04-09")(table)
    headers = {"x-tenant-id": "acme", "x-employee-id": "e006", "x-role": "employee"}
    result = handler({"employee_id": "e005"}, tool_context(headers, "requests___get_my_requests"))
    assert result["requests"] == []


def test_the_handler_refuses_a_call_without_identity(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler({}, tool_context(None))
