"""submit_pto_request: rules first, then one transaction; a retry never books twice."""

from __future__ import annotations

from typing import Any

import pytest
from boto3.dynamodb.conditions import Key

from auth.pre_token import InvalidIdentityError
from tests.unit.request_helpers import (
    AVA,
    LIAM,
    MORGAN,
    NOW,
    audit_items,
    balance,
    items_with_prefix,
    requests_of,
    table,
)
from tests.unit.tool_helpers import tool_context
from tools.submit_pto_request.handler import handler, submit

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}


def test_books_a_week_and_holds_the_hours(table: Any) -> None:
    result = submit(LIAM, {**WEEK, "note": "Family trip"}, table, NOW)

    assert result["status"] == "PENDING"
    assert result["hours"] == "40.00"
    assert result["start"] == "2027-04-05"
    assert result["end"] == "2027-04-09"
    assert result["leave_type"] == "VACATION"
    assert result["request_id"].startswith("r_")
    assert balance(table, LIAM) == (24000 - 4000, 4000)

    [item] = requests_of(table, LIAM)
    assert item["SK"] == f"REQ#2027-04-05#{result['request_id']}"
    assert item["status"] == "PENDING"
    assert item["hours"] == 4000
    assert item["approver_id"] == "e004"
    assert item["note"] == "Family trip"
    assert item["GSI1PK"] == "TENANT#acme#APPROVER#e004"
    assert item["GSI1SK"].startswith("STATUS#PENDING#2027-03-01T09:30")


def test_the_request_is_in_the_managers_queue(table: Any) -> None:
    result = submit(LIAM, WEEK, table, NOW)
    queue = table.query(
        IndexName="GSI1",
        KeyConditionExpression=Key("GSI1PK").eq("TENANT#acme#APPROVER#e004")
        & Key("GSI1SK").begins_with("STATUS#PENDING#"),
    )["Items"]
    assert [i["request_id"] for i in queue] == [result["request_id"]]


def test_a_retry_returns_the_same_request_and_holds_once(table: Any) -> None:
    first = submit(LIAM, WEEK, table, NOW)
    second = submit(LIAM, WEEK, table, NOW)

    assert second == first
    assert len(requests_of(table, LIAM)) == 1
    assert balance(table, LIAM) == (20000, 4000)


def test_the_idempotency_record_expires_in_seven_days(table: Any) -> None:
    submit(LIAM, WEEK, table, NOW)
    [record] = items_with_prefix(table, "TENANT#acme#IDEM#")
    assert int(record["expires_at"]) == int(NOW.timestamp()) + 7 * 24 * 3600


def test_the_leave_type_is_case_insensitive(table: Any) -> None:
    result = submit(LIAM, {**WEEK, "leave_type": "vacation"}, table, NOW)
    assert result["status"] == "PENDING"


def test_a_rule_refusal_writes_no_request(table: Any) -> None:
    result = submit(LIAM, {**WEEK, "start": "2027-03-03", "end": "2027-03-05"}, table, NOW)

    assert result["status"] == "REFUSED"
    assert [v["code"] for v in result["violations"]] == ["NOTICE_TOO_SHORT"]
    assert "14 days" in result["violations"][0]["message"]
    assert requests_of(table, LIAM) == []
    assert items_with_prefix(table, "TENANT#acme#IDEM#") == []
    assert balance(table, LIAM) == (24000, 0)


def test_overlap_with_a_pending_request_is_refused(table: Any) -> None:
    submit(LIAM, WEEK, table, NOW)
    result = submit(LIAM, {**WEEK, "start": "2027-04-08", "end": "2027-04-12"}, table, NOW)
    assert [v["code"] for v in result["violations"]] == ["OVERLAPS_REQUEST"]


def test_not_enough_balance_is_refused(table: Any) -> None:
    result = submit(
        LIAM, {"start": "2027-04-05", "end": "2027-04-07", "leave_type": "PERSONAL"}, table, NOW
    )
    assert [v["code"] for v in result["violations"]] == ["INSUFFICIENT_BALANCE"]


def test_a_race_for_the_last_hours_is_refused(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # Another request takes the hours after this one read the balance.
    import tools.submit_pto_request.handler as module

    real = module.check_request

    def check_then_drain(*args: Any, **kwargs: Any) -> Any:
        decision = real(*args, **kwargs)
        table.update_item(
            Key={"PK": "TENANT#acme#EMP#e005", "SK": "BAL#VACATION"},
            UpdateExpression="SET hours_available = :zero",
            ExpressionAttributeValues={":zero": 0},
        )
        return decision

    monkeypatch.setattr(module, "check_request", check_then_drain)
    result = submit(LIAM, WEEK, table, NOW)

    assert result["status"] == "REFUSED"
    assert [v["code"] for v in result["violations"]] == ["INSUFFICIENT_BALANCE"]
    assert requests_of(table, LIAM) == []
    assert items_with_prefix(table, "TENANT#acme#IDEM#") == []


def test_the_ceo_request_goes_to_the_top_approver(table: Any) -> None:
    result = submit(MORGAN, WEEK, table, NOW)
    [item] = requests_of(table, MORGAN)
    assert result["status"] == "PENDING"
    assert item["approver_id"] == "e002"


def test_requests_of_two_employees_are_separate(table: Any) -> None:
    submit(LIAM, WEEK, table, NOW)
    result = submit(AVA, WEEK, table, NOW)
    assert result["status"] == "PENDING"
    assert len(requests_of(table, AVA)) == 1


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({**WEEK, "start": "next monday"}, "start must be a date"),
        ({**WEEK, "end": "2027-02-30"}, "end must be a date"),
        ({k: v for k, v in WEEK.items() if k != "end"}, "end must be a date"),
        ({**WEEK, "leave_type": "PARENTAL"}, "leave_type must be one of"),
        ({**WEEK, "leave_type": 3}, "leave_type must be one of"),
        ({**WEEK, "note": "x" * 501}, "note must be at most 500 characters"),
        ({**WEEK, "note": 7}, "note must be text"),
    ],
)
def test_bad_input_is_refused(table: Any, args: dict[str, Any], message: str) -> None:
    result = submit(LIAM, args, table, NOW)
    assert result["status"] == "INVALID_INPUT"
    assert message in result["message"]
    assert requests_of(table, LIAM) == []


def test_unknown_employee_is_told_to_contact_hr(table: Any) -> None:
    from auth.pre_token import Identity

    result = submit(Identity("acme", "e999", "employee"), WEEK, table, NOW)
    assert result["status"] == "NOT_FOUND"


def test_every_call_writes_one_audit_record_without_the_note(table: Any) -> None:
    submit(LIAM, {**WEEK, "note": "Visiting my doctor abroad"}, table, NOW)
    submit(LIAM, {**WEEK, "start": "2027-03-02", "end": "2027-03-02"}, table, NOW)  # refused

    records = sorted(audit_items(table), key=lambda i: str(i["result"]["status"]))
    assert [r["result"]["status"] for r in records] == ["PENDING", "REFUSED"]
    booked = records[0]
    assert booked["actor_id"] == "e005"
    assert booked["tool"] == "submit_pto_request"
    assert booked["inputs"] == {
        "start": "2027-04-05",
        "end": "2027-04-09",
        "leave_type": "VACATION",
        "note_chars": 25,
    }
    assert "doctor" not in str(booked)
    assert booked["PK"] == "TENANT#acme#AUDIT#2027-03-01"


def test_a_retry_is_audited_once_as_a_replay(table: Any) -> None:
    submit(LIAM, WEEK, table, NOW, "sess-1")
    again = submit(LIAM, WEEK, table, NOW, "sess-1")
    assert again["status"] == "PENDING"
    records = sorted(audit_items(table), key=lambda r: "replay" in r["result"])
    assert len(records) == 2
    assert "replay" not in records[0]["result"]
    assert records[1]["result"] == {
        "status": "PENDING",
        "request_id": again["request_id"],
        "hours": again["hours"],
        "replay": True,
    }
    assert records[1]["session_id"] == "sess-1"


def test_the_handler_reads_identity_from_headers_only(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tools.submit_pto_request.handler as module

    monkeypatch.setattr(module, "utc_now", lambda: NOW)
    headers = {"x-tenant-id": "acme", "x-employee-id": "e005", "x-role": "employee"}
    event = {**WEEK, "start": "2027-05-03", "end": "2027-05-07", "employee_id": "e006"}
    result = handler(event, tool_context(headers, "submit___submit_pto_request"))

    assert result["status"] == "PENDING"
    assert len(requests_of(table, LIAM)) == 1
    assert requests_of(table, AVA) == []


def test_the_handler_refuses_a_call_without_identity(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler(WEEK, tool_context(None, "submit___submit_pto_request"))


def test_a_concurrent_retry_returns_the_first_booking(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two copies of the same call: the second passed the idempotency check
    # before the first committed, and then loses on the idempotency condition.
    import tools.submit_pto_request.handler as module

    first = submit(LIAM, WEEK, table, NOW)
    real = module.stored_result
    calls = []

    def missed_once(*args: Any) -> Any:
        calls.append(args)
        return None if len(calls) == 1 else real(*args)

    monkeypatch.setattr(module, "stored_result", missed_once)
    monkeypatch.setattr(module, "own_requests", lambda *a: [])  # skip the overlap read
    second = submit(LIAM, WEEK, table, NOW)

    assert second == first
    assert len(requests_of(table, LIAM)) == 1
    assert balance(table, LIAM) == (20000, 4000)
