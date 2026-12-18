"""escalate_to_hr: opens one HR ticket, once per topic per day, and audits without the text."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from tests.unit.request_helpers import AVA, LIAM, NOW, audit_items, items_with_prefix, table
from tests.unit.tool_helpers import tool_context
from tools.escalate_to_hr.handler import escalate, handler

__all__ = ["table"]

SESSION = "sess-0123456789"
LIAM_HEADERS = {
    "x-tenant-id": "acme",
    "x-employee-id": "e005",
    "x-role": "employee",
    "x-session-id": SESSION,
}


def tickets(table: Any, who: Any = LIAM) -> list[dict[str, Any]]:
    return items_with_prefix(table, f"TENANT#{who.tenant_id}#EMP#{who.employee_id}")


def only_tickets(table: Any, who: Any = LIAM) -> list[dict[str, Any]]:
    return [i for i in tickets(table, who) if str(i["SK"]).startswith("TICKET#")]


def test_opens_a_ticket(table: Any) -> None:
    result = escalate(LIAM, {"topic": "Leave of absence", "details": "Need advice"}, table, NOW)

    assert result["status"] == "OPENED"
    assert result["message"] == "HR will contact you."
    [item] = only_tickets(table)
    ticket_id = result["ticket_id"]
    assert ticket_id.startswith("t_") and len(ticket_id) == 14
    created = NOW.isoformat(timespec="milliseconds")
    assert item["PK"] == "TENANT#acme#EMP#e005"
    assert item["SK"] == f"TICKET#{created}#{ticket_id}"
    assert item["topic"] == "Leave of absence"
    assert item["details"] == "Need advice"
    assert item["status"] == "OPEN"
    assert item["created_at"] == created
    assert item["GSI1PK"] == "TENANT#acme#HRQUEUE"
    assert item["GSI1SK"] == f"{created}#{ticket_id}"


def test_details_are_optional(table: Any) -> None:
    result = escalate(LIAM, {"topic": "Handbook gap"}, table, NOW)

    assert result["status"] == "OPENED"
    [item] = only_tickets(table)
    assert "details" not in item


def test_the_same_topic_on_the_same_day_opens_one_ticket(table: Any) -> None:
    first = escalate(LIAM, {"topic": "Leave of absence"}, table, NOW, SESSION)
    again = escalate(
        LIAM, {"topic": "  leave   OF absence "}, table, NOW + timedelta(hours=3), SESSION
    )

    assert again == first
    assert len(only_tickets(table)) == 1
    records = audit_items(table)
    assert len(records) == 2
    replay = next(r for r in records if r["result"].get("replay"))
    assert replay["result"]["ticket_id"] == first["ticket_id"]


def test_the_next_day_opens_a_new_ticket(table: Any) -> None:
    escalate(LIAM, {"topic": "Leave of absence"}, table, NOW)
    escalate(LIAM, {"topic": "Leave of absence"}, table, NOW + timedelta(days=1))

    assert len(only_tickets(table)) == 2


def test_a_different_topic_or_person_opens_their_own_ticket(table: Any) -> None:
    a = escalate(LIAM, {"topic": "Leave of absence"}, table, NOW)
    b = escalate(LIAM, {"topic": "Something else"}, table, NOW)
    c = escalate(AVA, {"topic": "Leave of absence"}, table, NOW)

    assert len({a["ticket_id"], b["ticket_id"], c["ticket_id"]}) == 3
    assert len(only_tickets(table, LIAM)) == 2
    assert len(only_tickets(table, AVA)) == 1


def test_idempotency_record_expires_in_seven_days(table: Any) -> None:
    escalate(LIAM, {"topic": "Leave"}, table, NOW)

    [idem] = items_with_prefix(table, "TENANT#acme#IDEM#escalate-")
    assert idem["expires_at"] == int((NOW + timedelta(days=7)).timestamp())


def test_audit_holds_lengths_and_never_the_text(table: Any) -> None:
    result = escalate(
        LIAM, {"topic": "Secret topic", "details": "Very private words"}, table, NOW, SESSION
    )

    [record] = audit_items(table)
    assert record["tool"] == "escalate_to_hr"
    assert record["actor_id"] == "e005"
    assert record["session_id"] == SESSION
    assert record["inputs"] == {"topic_chars": 12, "details_chars": 18}
    assert record["result"] == {
        "status": "OPENED",
        "ticket_id": result["ticket_id"],
        "topic_chars": 12,
        "details_chars": 18,
    }
    text = json.dumps(record, default=str)
    assert "Secret" not in text and "private" not in text


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"topic": ""},
        {"topic": "   "},
        {"topic": 5},
        {"topic": "x" * 121},
        {"topic": "ok", "details": "y" * 1001},
        {"topic": "ok", "details": 7},
        {"topic": "bad\x00topic"},
        {"topic": "line\nbreak"},
        {"topic": "ok", "details": "bell\x07"},
    ],
)
def test_invalid_input_opens_nothing_and_is_audited(table: Any, args: dict[str, Any]) -> None:
    result = escalate(LIAM, args, table, NOW, SESSION)

    assert result["status"] == "INVALID_INPUT"
    assert only_tickets(table) == []
    [record] = audit_items(table)
    assert record["result"]["status"] == "INVALID_INPUT"
    assert record["inputs"] == {}


def test_limits_are_inclusive_and_topic_is_trimmed(table: Any) -> None:
    result = escalate(LIAM, {"topic": "  " + "x" * 120 + "  ", "details": "y" * 1000}, table, NOW)

    assert result["status"] == "OPENED"
    [item] = only_tickets(table)
    assert item["topic"] == "x" * 120


def test_details_may_span_lines(table: Any) -> None:
    assert escalate(LIAM, {"topic": "ok", "details": "a\nb"}, table, NOW)["status"] == "OPENED"


def test_identity_comes_from_the_context_not_the_arguments(table: Any, monkeypatch: Any) -> None:
    import tools.escalate_to_hr.handler as module

    monkeypatch.setattr(module, "tenant_table", lambda *a, **k: table)
    monkeypatch.setattr(module, "utc_now", lambda: NOW)
    result = handler(
        {"topic": "Leave", "tenant_id": "globex", "employee_id": "e001", "role": "hr"},
        tool_context(LIAM_HEADERS, "escalate___escalate_to_hr"),
    )

    assert result["status"] == "OPENED"
    assert len(only_tickets(table, LIAM)) == 1
    assert [r["actor_id"] for r in audit_items(table)] == ["e005"]
