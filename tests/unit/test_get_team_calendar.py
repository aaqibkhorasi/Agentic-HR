"""get_team_calendar: approved time off of the caller's direct reports in a date range."""

from __future__ import annotations

from typing import Any

import pytest

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.request_helpers import AVA, LIAM, NOW, table
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import tool_context
from tools.get_team_calendar.handler import MAX_DAYS, handler, team_calendar

__all__ = ["table"]

SOFIA = Identity("acme", "e004", "manager")


def book(who: Identity, start: str, end: str, table: Any, approve: bool = True) -> dict[str, Any]:
    sent = submit(
        who, {"start": start, "end": end, "leave_type": "VACATION", "note": "secret"}, table, NOW
    )
    if approve:
        table.update_item(
            Key={
                "PK": f"TENANT#acme#EMP#{who.employee_id}",
                "SK": f"REQ#{start}#{sent['request_id']}",
            },
            UpdateExpression="SET #s = :a REMOVE GSI1PK, GSI1SK",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":a": "APPROVED"},
        )
    return sent


def calendar(table: Any, start: str, end: str, who: Identity = SOFIA) -> dict[str, Any]:
    return team_calendar(who, {"start": start, "end": end}, table)


def test_lists_approved_time_off_of_direct_reports_sorted_by_start(table: Any) -> None:
    book(AVA, "2027-05-10", "2027-05-11", table)
    book(LIAM, "2027-04-05", "2027-04-09", table)

    result = calendar(table, "2027-04-01", "2027-05-31")

    assert result == {
        "entries": [
            {
                "employee": "Liam Chen",
                "leave_type": "VACATION",
                "start": "2027-04-05",
                "end": "2027-04-09",
                "hours": "40.00",
            },
            {
                "employee": "Ava Lindqvist",
                "leave_type": "VACATION",
                "start": "2027-05-10",
                "end": "2027-05-11",
                "hours": "16.00",
            },
        ]
    }
    assert "secret" not in str(result)


def test_only_approved_requests_are_shown(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table, approve=False)
    assert calendar(table, "2027-04-01", "2027-04-30") == {
        "entries": [],
        "message": "No approved time off for your team in that range.",
    }


def test_only_direct_reports_are_shown(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table)
    assert (
        calendar(table, "2027-04-01", "2027-04-30", Identity("acme", "e012", "manager"))["entries"]
        == []
    )


def test_an_employee_caller_is_refused(table: Any) -> None:
    book(AVA, "2027-04-05", "2027-04-09", table)
    assert calendar(table, "2027-04-01", "2027-04-30", LIAM)["status"] == "NOT_ALLOWED"
    headers = {"x-tenant-id": "acme", "x-employee-id": "e005", "x-role": "employee"}
    event = {"start": "2027-04-01", "end": "2027-04-30"}
    result = handler(event, tool_context(headers, "calendar___get_team_calendar"))
    assert result["status"] == "NOT_ALLOWED"


def test_overlap_edges(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table)  # ends 9 Apr
    assert len(calendar(table, "2027-04-09", "2027-04-20")["entries"]) == 1
    assert calendar(table, "2027-04-10", "2027-04-20")["entries"] == []
    assert len(calendar(table, "2027-03-20", "2027-04-05")["entries"]) == 1
    assert calendar(table, "2027-03-20", "2027-04-04")["entries"] == []


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"start": "2027-04-01"},
        {"start": "04/01/2027", "end": "2027-04-30"},
        {"start": "2027-04-01", "end": 5},
        {"start": "2027-04-30", "end": "2027-04-01"},
        {"start": "2027-01-01", "end": "2027-12-31"},
    ],
)
def test_invalid_input(table: Any, args: dict[str, Any]) -> None:
    result = team_calendar(SOFIA, args, table)
    assert result["status"] == "INVALID_INPUT"
    assert result["message"]


def test_the_longest_range_is_accepted(table: Any) -> None:
    assert MAX_DAYS == 92
    assert "status" not in calendar(table, "2027-01-01", "2027-04-02")  # 92 days inclusive
    assert calendar(table, "2027-01-01", "2027-04-03")["status"] == "INVALID_INPUT"


def test_the_handler_reads_identity_from_headers_only(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table)
    args = {"start": "2027-04-01", "end": "2027-04-30", "employee_id": "e004", "role": "manager"}
    headers = {"x-tenant-id": "acme", "x-employee-id": "e012", "x-role": "manager"}
    assert handler(args, tool_context(headers, "calendar___get_team_calendar"))["entries"] == []

    headers = {"x-tenant-id": "acme", "x-employee-id": "e004", "x-role": "manager"}
    assert len(handler(args, tool_context(headers))["entries"]) == 1


def test_the_handler_refuses_a_call_without_identity(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler({}, tool_context(None))
