"""list_pending_approvals: the caller's own approval queue, oldest first."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.request_helpers import AVA, LIAM, NOW, table
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import tool_context
from tools.list_pending_approvals.handler import MAX_PENDING, handler, list_pending

__all__ = ["table"]

SOFIA = Identity("acme", "e004", "manager")
GRACE = Identity("acme", "e012", "manager")


def book(who: Identity, start: str, end: str, table: Any, minutes: int = 0) -> dict[str, Any]:
    args = {"start": start, "end": end, "leave_type": "VACATION", "note": "family trip"}
    return submit(who, args, table, NOW + timedelta(minutes=minutes))


def test_lists_only_the_callers_queue_oldest_first(table: Any) -> None:
    later = book(AVA, "2027-05-03", "2027-05-04", table, minutes=5)
    first = book(LIAM, "2027-04-05", "2027-04-09", table, minutes=1)
    owen = Identity("acme", "e013", "employee")  # managed by Grace
    book(owen, "2027-04-05", "2027-04-06", table)

    result = list_pending(SOFIA, table)

    assert [r["request_id"] for r in result["requests"]] == [
        first["request_id"],
        later["request_id"],
    ]
    assert result["requests"][0] == {
        "request_id": first["request_id"],
        "employee": "Liam Chen",
        "leave_type": "VACATION",
        "start": "2027-04-05",
        "end": "2027-04-09",
        "hours": "40.00",
        "note": "family trip",
        "created_at": "2027-03-01T09:31:00.000+00:00",
        "escalated": False,
        "briefing_lines": [],
        "briefing_protected": False,
    }
    assert "message" not in result


def test_another_managers_requests_never_appear(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table)
    assert list_pending(GRACE, table) == {
        "requests": [],
        "message": "Nothing is waiting for your approval.",
    }


def test_the_callers_own_pending_request_is_explained_not_listed(table: Any) -> None:
    own = book(SOFIA, "2027-04-05", "2027-04-06", table)

    result = list_pending(SOFIA, table)

    assert own["request_id"] not in [r["request_id"] for r in result["requests"]]
    assert result["own_pending"] == 1
    assert "no one can approve or reject their own request" in result["own_pending_note"]


def test_no_own_note_without_an_own_pending_request(table: Any) -> None:
    assert "own_pending" not in list_pending(SOFIA, table)


def test_decided_requests_leave_the_queue(table: Any) -> None:
    done = book(LIAM, "2027-04-05", "2027-04-09", table)
    table.update_item(
        Key={"PK": "TENANT#acme#EMP#e005", "SK": f"REQ#2027-04-05#{done['request_id']}"},
        UpdateExpression="SET #s = :a REMOVE GSI1PK, GSI1SK",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": "APPROVED"},
    )
    assert list_pending(SOFIA, table)["requests"] == []


def test_escalated_flag_and_no_workflow_fields(table: Any) -> None:
    sent = book(LIAM, "2027-04-05", "2027-04-09", table)
    table.update_item(
        Key={"PK": "TENANT#acme#EMP#e005", "SK": f"REQ#2027-04-05#{sent['request_id']}"},
        UpdateExpression="SET task_token = :t, execution_id = :x, escalated_at = :e",
        ExpressionAttributeValues={":t": "secret-token", ":x": "exec-arn", ":e": "2027-03-04"},
    )

    result = list_pending(SOFIA, table)

    assert result["requests"][0]["escalated"] is True
    assert "secret-token" not in str(result)
    assert "exec-arn" not in str(result)
    assert "GSI1" not in str(result)


def test_the_queue_is_capped_with_a_message(table: Any) -> None:
    for n in range(MAX_PENDING + 3):
        table.put_item(
            Item={
                "PK": "TENANT#acme#EMP#e005",
                "SK": f"REQ#2027-06-01#r_{n:012x}",
                "request_id": f"r_{n:012x}",
                "leave_type": "SICK",
                "start": "2027-06-01",
                "end": "2027-06-01",
                "hours": 800,
                "status": "PENDING",
                "approver_id": "e004",
                "note": "",
                "created_at": f"2027-03-01T10:{n:02d}:00.000+00:00",
                "GSI1PK": "TENANT#acme#APPROVER#e004",
                "GSI1SK": f"STATUS#PENDING#2027-03-01T10:{n:02d}:00.000+00:00",
            }
        )
    result = list_pending(SOFIA, table)
    assert len(result["requests"]) == MAX_PENDING
    assert result["requests"][0]["request_id"] == f"r_{0:012x}"
    assert f"{MAX_PENDING + 3} requests" in result["message"]
    assert f"oldest {MAX_PENDING}" in result["message"]


def test_the_handler_reads_identity_from_headers_only(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table)
    forged = {"employee_id": "e004", "tenant_id": "acme", "role": "manager"}
    headers = {"x-tenant-id": "acme", "x-employee-id": "e012", "x-role": "manager"}
    result = handler(forged, tool_context(headers, "approvals___list_pending_approvals"))
    assert result["requests"] == []

    headers = {"x-tenant-id": "acme", "x-employee-id": "e004", "x-role": "manager"}
    result = handler({"employee_id": "e012"}, tool_context(headers))
    assert len(result["requests"]) == 1


def test_the_handler_refuses_a_call_without_identity(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler({}, tool_context(None))


def test_an_employee_is_refused_and_nothing_is_read(table: Any) -> None:
    book(AVA, "2027-04-05", "2027-04-09", table)
    assert list_pending(LIAM, table)["status"] == "NOT_ALLOWED"
    headers = {"x-tenant-id": "acme", "x-employee-id": "e005", "x-role": "employee"}
    result = handler({}, tool_context(headers, "approvals___list_pending_approvals"))
    assert result["status"] == "NOT_ALLOWED"


FACTS = {
    "facts": {
        "request": {"business_days": 5},
        "team_overlap": {"peers_off_max": 1, "team_size": 4, "days_with_peers_off": 2},
        "balance_after": "80.00",
        "notice": None,
        "team_events": ["Offsite"],
    },
    "flags": [{"code": "TEAM_EVENT", "text": "Team event: Offsite."}],
    "summary": "One teammate is off.",
    "summary_status": "ok",
    "model_id": "m",
}


def store_briefing(table: Any, sent: dict[str, Any], briefing: Any) -> None:
    table.update_item(
        Key={"PK": "TENANT#acme#EMP#e005", "SK": f"REQ#2027-04-05#{sent['request_id']}"},
        UpdateExpression="SET briefing = :b",
        ExpressionAttributeValues={":b": briefing},
    )


def test_briefing_lines_are_returned_without_the_raw_map(table: Any) -> None:
    store_briefing(table, book(LIAM, "2027-04-05", "2027-04-09", table), FACTS)
    [req] = list_pending(SOFIA, table)["requests"]
    assert req["briefing_protected"] is False
    assert req["briefing_lines"][-1] == "One teammate is off."
    assert "Balance after this request: 80.00 hours." in req["briefing_lines"]
    assert not {"briefing", "model_id", "summary_status"} & set(req)


def test_protected_briefing_is_only_the_label(table: Any) -> None:
    protected = {"label": "approve per policy", "summary_status": "protected"}
    store_briefing(table, book(LIAM, "2027-04-05", "2027-04-09", table), protected)
    [req] = list_pending(SOFIA, table)["requests"]
    assert req["briefing_lines"] == ["approve per policy"]
    assert req["briefing_protected"] is True


@pytest.mark.parametrize("bad", ["text", {"facts": {"team_overlap": {}}}, ["x"]])
def test_malformed_briefing_omits_lines_and_the_call_succeeds(table: Any, bad: Any) -> None:
    store_briefing(table, book(LIAM, "2027-04-05", "2027-04-09", table), bad)
    [req] = list_pending(SOFIA, table)["requests"]
    assert req["briefing_lines"] == []
    assert req["briefing_protected"] is False


def test_protected_wins_over_facts(table: Any) -> None:
    mixed = {**FACTS, "label": "approve per policy", "summary_status": "protected"}
    store_briefing(table, book(LIAM, "2027-04-05", "2027-04-09", table), mixed)
    [req] = list_pending(SOFIA, table)["requests"]
    assert req["briefing_lines"] == ["approve per policy"]


def test_notice_string_and_flags_int_do_not_fail_the_call(table: Any) -> None:
    bad_notice = {**FACTS, "facts": {**FACTS["facts"], "notice": "soon"}}
    bad_flags = {**FACTS, "flags": 5}
    first = book(LIAM, "2027-04-05", "2027-04-09", table)
    store_briefing(table, first, bad_notice)
    assert list_pending(SOFIA, table)["requests"][0]["briefing_lines"] == []
    store_briefing(table, first, bad_flags)
    assert list_pending(SOFIA, table)["requests"][0]["briefing_lines"] == []


def test_lines_are_capped(table: Any) -> None:
    flags = [{"code": "X", "text": "y" * 500} for _ in range(20)]
    store_briefing(table, book(LIAM, "2027-04-05", "2027-04-09", table), {**FACTS, "flags": flags})
    [req] = list_pending(SOFIA, table)["requests"]
    assert len(req["briefing_lines"]) == 12
    assert all(len(line) <= 300 for line in req["briefing_lines"])
