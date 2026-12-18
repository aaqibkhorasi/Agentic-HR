"""cancel_pto_request: own pending requests only; the hours go back; the dates can be rebooked."""

from __future__ import annotations

from typing import Any

import pytest

from auth.pre_token import InvalidIdentityError
from tests.unit.request_helpers import (
    AVA,
    LIAM,
    NOW,
    audit_items,
    balance,
    items_with_prefix,
    requests_of,
    table,
)
from tests.unit.tool_helpers import tool_context
from tools.cancel_pto_request.handler import cancel, handler
from tools.submit_pto_request.handler import submit

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}


def book(table: Any) -> str:
    result = submit(LIAM, WEEK, table, NOW)
    assert result["status"] == "PENDING"
    return str(result["request_id"])


def test_cancel_returns_the_hours(table: Any) -> None:
    request_id = book(table)
    result = cancel(LIAM, {"request_id": request_id}, table, NOW)

    assert result == {
        "status": "CANCELLED",
        "request_id": request_id,
        "hours_returned": "40.00",
        "message": "Cancelled. The hours are back in your balance.",
    }
    assert balance(table, LIAM) == (24000, 0)
    [item] = requests_of(table, LIAM)
    assert item["status"] == "CANCELLED"
    assert "GSI1PK" not in item
    assert "GSI1SK" not in item


def test_the_same_dates_can_be_booked_again(table: Any) -> None:
    first = book(table)
    cancel(LIAM, {"request_id": first}, table, NOW)
    again = submit(LIAM, WEEK, table, NOW)

    assert again["status"] == "PENDING"
    assert again["request_id"] != first
    assert balance(table, LIAM) == (20000, 4000)


def test_a_second_cancel_returns_the_same_reply(table: Any) -> None:
    request_id = book(table)
    first = cancel(LIAM, {"request_id": request_id}, table, NOW)
    second = cancel(LIAM, {"request_id": request_id}, table, NOW)

    assert second == first
    assert balance(table, LIAM) == (24000, 0)


def test_another_employees_request_is_not_found(table: Any) -> None:
    request_id = book(table)
    result = cancel(AVA, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NOT_FOUND"
    assert balance(table, LIAM) == (20000, 4000)
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"


def test_an_approved_request_is_not_cancelled(table: Any) -> None:
    request_id = book(table)
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :a",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": "APPROVED"},
    )
    result = cancel(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert "manager" in result["message"]
    assert balance(table, LIAM) == (20000, 4000)


def test_a_request_decided_during_the_cancel_is_not_cancelled(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The manager approves between this call's read and its transaction.
    import tools.cancel_pto_request.handler as module

    request_id = book(table)
    real = module.own_requests

    def read_then_approve(*args: Any) -> Any:
        items = real(*args)
        for item in items:
            table.update_item(
                Key={"PK": item["PK"], "SK": item["SK"]},
                UpdateExpression="SET #s = :a",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":a": "APPROVED"},
            )
        return items

    monkeypatch.setattr(module, "own_requests", read_then_approve)
    result = cancel(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert balance(table, LIAM) == (20000, 4000)


@pytest.mark.parametrize("request_id", ["", "r_xyz", "r_0123456789ab#x", 7, None])
def test_bad_request_ids_are_refused(table: Any, request_id: Any) -> None:
    result = cancel(LIAM, {"request_id": request_id}, table, NOW)
    assert result["status"] == "INVALID_INPUT"


def test_cancel_writes_one_audit_record(table: Any) -> None:
    request_id = book(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    cancel(LIAM, {"request_id": request_id}, table, NOW)  # retry: no new record
    cancel(AVA, {"request_id": request_id}, table, NOW)  # not found: audited

    records = [r for r in audit_items(table) if r["tool"] == "cancel_pto_request"]
    assert sorted(str(r["result"]["status"]) for r in records) == ["CANCELLED", "NOT_FOUND"]
    assert all(r["inputs"] == {"request_id": request_id} for r in records)


def test_cancel_records_its_own_idempotency_and_deletes_the_submits(table: Any) -> None:
    request_id = book(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    [record] = items_with_prefix(table, "TENANT#acme#IDEM#")
    assert record["PK"] == f"TENANT#acme#IDEM#cancel-e005-{request_id}"


def test_the_handler_reads_identity_from_headers_only(table: Any) -> None:
    request_id = book(table)
    headers = {"x-tenant-id": "acme", "x-employee-id": "e006", "x-role": "employee"}
    event = {"request_id": request_id, "employee_id": "e005"}
    result = handler(event, tool_context(headers, "cancel___cancel_pto_request"))
    assert result["status"] == "NOT_FOUND"


def test_the_handler_refuses_a_call_without_identity(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler({"request_id": "r_0123456789ab"}, tool_context(None))


def test_another_employee_never_gets_a_stored_cancel_reply(table: Any) -> None:
    request_id = book(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    result = cancel(AVA, {"request_id": request_id}, table, NOW)
    assert result["status"] == "NOT_FOUND"
    assert "hours_returned" not in result
