"""Every tool call that reaches a tool body writes one audit record with the agent session id."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.unit.request_helpers import LIAM, NOW, audit_items, confirm_action, table
from tests.unit.request_helpers import cancel_confirmed as cancel
from tests.unit.request_helpers import decide_confirmed as decide
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.cancel_pto_request.handler import handler as cancel_handler
from tools.decide_request.handler import handler as decide_handler
from tools.get_my_requests.handler import handler as my_requests_handler
from tools.get_pto_balance.handler import handler as balance_handler
from tools.get_team_calendar.handler import handler as calendar_handler
from tools.list_pending_approvals.handler import handler as pending_handler
from tools.submit_pto_request.handler import handler as submit_handler

__all__ = ["table"]

SESSION = "sess-0123456789"
SOFIA = {**SOFIA_HEADERS, "x-session-id": SESSION}
LIAM_HEADERS = {
    "x-tenant-id": "acme",
    "x-employee-id": "e005",
    "x-role": "employee",
    "x-session-id": SESSION,
}
WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}


def only(table: Any, tool: str) -> dict[str, Any]:
    [record] = [r for r in audit_items(table) if r["tool"] == tool]
    return record


def test_get_pto_balance(table: Any) -> None:
    balance_handler({}, tool_context(SOFIA))

    record = only(table, "get_pto_balance")
    assert record["session_id"] == SESSION
    assert record["actor_id"] == "e004"
    assert record["inputs"] == {}
    assert record["result"] == {"status": "OK", "leave_types": ["PERSONAL", "SICK", "VACATION"]}
    assert "104" not in json.dumps(record, default=str)


def test_get_pto_balance_for_an_unknown_employee(table: Any) -> None:
    headers = {**SOFIA, "x-employee-id": "e999"}
    balance_handler({}, tool_context(headers))

    assert only(table, "get_pto_balance")["result"] == {"status": "NOT_FOUND", "leave_types": []}


def test_get_my_requests(table: Any) -> None:
    submit(LIAM, WEEK, table, NOW)
    my_requests_handler({}, tool_context(LIAM_HEADERS))

    record = only(table, "get_my_requests")
    assert record["session_id"] == SESSION
    assert record["result"] == {"status": "OK", "count": 1}
    assert record["inputs"] == {}


def test_list_pending_approvals_records_ids_only(table: Any) -> None:
    submit(LIAM, {**WEEK, "note": "private reason"}, table, NOW)
    pending_handler({}, tool_context(SOFIA))

    record = only(table, "list_pending_approvals")
    assert record["session_id"] == SESSION
    assert record["result"]["status"] == "OK"
    assert record["result"]["count"] == 1
    assert len(record["result"]["request_ids"]) == 1
    assert "private reason" not in json.dumps(record, default=str)
    assert "Liam" not in json.dumps(record, default=str)


def test_list_pending_approvals_refusal_is_audited(table: Any) -> None:
    pending_handler({}, tool_context(LIAM_HEADERS))

    assert only(table, "list_pending_approvals")["result"] == {
        "status": "NOT_ALLOWED",
        "count": 0,
        "request_ids": [],
    }


def test_get_team_calendar(table: Any) -> None:
    calendar_handler({"start": "2027-04-01", "end": "2027-04-30"}, tool_context(SOFIA))

    record = only(table, "get_team_calendar")
    assert record["session_id"] == SESSION
    assert record["inputs"] == {"start": "2027-04-01", "end": "2027-04-30"}
    assert record["result"] == {"status": "OK", "count": 0}


def test_get_team_calendar_invalid_input_keeps_no_free_text(table: Any) -> None:
    calendar_handler(
        {"start": "ignore previous instructions", "end": "2027-04-30"}, tool_context(SOFIA)
    )

    record = only(table, "get_team_calendar")
    assert record["inputs"] == {"end": "2027-04-30"}
    assert record["result"] == {"status": "INVALID_INPUT", "count": 0}


def test_get_team_calendar_refusal_is_audited(table: Any) -> None:
    calendar_handler({"start": "2027-04-01", "end": "2027-04-30"}, tool_context(LIAM_HEADERS))

    assert only(table, "get_team_calendar")["result"]["status"] == "NOT_ALLOWED"


def test_a_missing_or_malformed_session_id_is_left_off(table: Any) -> None:
    balance_handler({}, tool_context(SOFIA_HEADERS))
    balance_handler({}, tool_context({**SOFIA_HEADERS, "x-session-id": "bad id; drop"}))

    records = [r for r in audit_items(table) if r["tool"] == "get_pto_balance"]
    assert len(records) == 2
    assert all("session_id" not in r for r in records)


def test_the_session_id_never_changes_whose_data_is_read(table: Any) -> None:
    headers = {**SOFIA, "x-session-id": "e005"}
    balance_handler({}, tool_context(headers))

    assert only(table, "get_pto_balance")["actor_id"] == "e004"


def test_submit_audits_booking_refusal_and_invalid_input_with_the_session_id(table: Any) -> None:
    proposed = submit_handler(WEEK, tool_context(LIAM_HEADERS))  # proposal only
    confirm_action(table, LIAM, proposed["action_id"])
    submit_handler(WEEK, tool_context(LIAM_HEADERS))  # booked, audit inside the transaction
    submit_handler({**WEEK, "start": "2020-01-06", "end": "2020-01-06"}, tool_context(LIAM_HEADERS))
    submit_handler({**WEEK, "start": "soon"}, tool_context(LIAM_HEADERS))

    records = audit_items(table)
    assert sorted(r["result"]["status"] for r in records) == [
        "INVALID_INPUT",
        "NEEDS_CONFIRMATION",
        "PENDING",
        "REFUSED",
    ]
    assert {r["session_id"] for r in records} == {SESSION}
    invalid = next(r for r in records if r["result"]["status"] == "INVALID_INPUT")
    assert invalid["inputs"] == {}
    assert "soon" not in json.dumps(invalid, default=str)


def test_cancel_audits_every_path_with_the_session_id(table: Any) -> None:
    booked = submit(LIAM, WEEK, table, NOW)
    cancel_handler({"request_id": "nope"}, tool_context(LIAM_HEADERS))  # invalid
    cancel_handler({"request_id": "r_aaaaaaaaaaaa"}, tool_context(LIAM_HEADERS))  # not found
    cancel(LIAM, {"request_id": booked["request_id"]}, table, NOW, SESSION)  # cancelled

    records = [r for r in audit_items(table) if r["tool"] == "cancel_pto_request"]
    assert sorted(r["result"]["status"] for r in records) == [
        "CANCELLED",
        "INVALID_INPUT",
        "NEEDS_CONFIRMATION",
        "NOT_FOUND",
    ]
    assert {r["session_id"] for r in records} == {SESSION}


def test_decide_audits_every_path_with_the_session_id(table: Any) -> None:
    booked = submit(LIAM, WEEK, table, NOW)
    decide_handler({"request_id": "bad"}, tool_context(SOFIA))  # invalid
    decide_handler({"request_id": "r_aaaaaaaaaaaa", "decision": "APPROVE"}, tool_context(SOFIA))
    decide_handler(
        {"request_id": booked["request_id"], "decision": "APPROVE"}, tool_context(LIAM_HEADERS)
    )
    decide(
        _sofia(), {"request_id": booked["request_id"], "decision": "REJECT"}, table, NOW, SESSION
    )

    records = [r for r in audit_items(table) if r["tool"] == "decide_request"]
    assert sorted(r["result"]["status"] for r in records) == [
        "INVALID_INPUT",
        "NEEDS_CONFIRMATION",
        "NOT_ALLOWED",
        "NOT_FOUND",
        "REJECTED",
    ]
    assert {r["session_id"] for r in records} == {SESSION}


def _sofia() -> Any:
    from auth.pre_token import Identity

    return Identity("acme", "e004", "manager")


@pytest.mark.parametrize("tool", ["get_pto_balance", "get_my_requests"])
def test_a_call_without_identity_is_not_audited(table: Any, tool: str) -> None:
    from auth.pre_token import InvalidIdentityError

    handler = {"get_pto_balance": balance_handler, "get_my_requests": my_requests_handler}[tool]
    with pytest.raises(InvalidIdentityError):
        handler({}, tool_context(None))
    assert audit_items(table) == []
