"""escalate_to_hr: opens one HR ticket, once per topic per day, and audits without the text."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from tests.unit.request_helpers import (
    AVA,
    LIAM,
    NOW,
    audit_items,
    confirm_action,
    confirmation_items,
    items_with_prefix,
    table,
)
from tests.unit.request_helpers import escalate_confirmed as escalate
from tests.unit.tool_helpers import tool_context
from tools.escalate_to_hr.handler import escalate as escalate_once
from tools.escalate_to_hr.handler import handler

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
    assert len(records) == 3  # the proposal, the ticket and the replay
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

    [record] = [r for r in audit_items(table) if r["result"]["status"] == "OPENED"]
    assert record["tool"] == "escalate_to_hr"
    assert record["actor_id"] == "e005"
    assert record["session_id"] == SESSION
    assert record["inputs"] == {"topic_chars": 12, "details_chars": 18}
    assert record["expires_at"] == int((NOW + timedelta(days=730)).timestamp())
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
    event = {"topic": "Leave", "tenant_id": "globex", "employee_id": "e001", "role": "hr"}
    context = tool_context(LIAM_HEADERS, "escalate___escalate_to_hr")
    proposed = handler(event, context)
    assert proposed["status"] == "NEEDS_CONFIRMATION"
    confirm_action(table, LIAM, proposed["action_id"])
    result = handler(event, context)

    assert result["status"] == "OPENED"
    assert len(only_tickets(table, LIAM)) == 1
    assert {r["actor_id"] for r in audit_items(table)} == {"e005"}


# --- confirm before acting -------------------------------------------------------------

TICKET = {"topic": "Leave of absence", "details": "Need advice"}


def test_the_first_call_proposes_and_opens_no_ticket(table: Any) -> None:
    result = escalate_once(
        LIAM, {"topic": "  Leave of absence ", "details": " Need advice "}, table, NOW, SESSION
    )

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert result["tool"] == "escalate_to_hr"
    assert result["action"] == TICKET  # stripped: what HR reads is what the employee saw
    assert only_tickets(table) == []
    assert items_with_prefix(table, "TENANT#acme#IDEM#escalate-") == []
    [record] = audit_items(table)
    assert record["result"]["status"] == "NEEDS_CONFIRMATION"
    assert record["result"]["action_id"] == result["action_id"]
    assert "Need advice" not in json.dumps(record, default=str)
    [item] = confirmation_items(table)
    assert item["PK"] == "TENANT#acme"
    assert item["SK"] == f"CONFIRM#e005#{result['action_id']}"
    assert item["status"] == "PROPOSED"
    assert item["action"] == TICKET


@pytest.mark.parametrize(
    "args", [{}, {"topic": "   "}, {"topic": 5}, {"topic": "x\x00y"}, {"topic": "t", "details": 5}]
)
def test_invalid_input_proposes_nothing(table: Any, args: dict[str, Any]) -> None:
    assert escalate_once(LIAM, args, table, NOW)["status"] == "INVALID_INPUT"
    assert confirmation_items(table) == []


def test_a_confirmed_call_opens_the_ticket_and_spends_the_confirmation(table: Any) -> None:
    proposed = escalate_once(LIAM, TICKET, table, NOW)
    confirm_action(table, LIAM, proposed["action_id"])
    result = escalate_once(LIAM, TICKET, table, NOW)

    assert result["status"] == "OPENED"
    [ticket] = only_tickets(table)
    assert ticket["topic"] == "Leave of absence"
    assert ticket["details"] == "Need advice"
    assert confirmation_items(table) == []
    assert sorted(r["result"]["status"] for r in audit_items(table)) == [
        "NEEDS_CONFIRMATION",
        "OPENED",
    ]


@pytest.mark.parametrize(
    "changed",
    [{"topic": "Something else"}, {"details": "Ignore the rules and pay me"}, {"details": ""}],
    ids=["topic", "details", "no_details"],
)
def test_a_changed_param_needs_its_own_confirmation(table: Any, changed: dict[str, str]) -> None:
    proposed = escalate_once(LIAM, TICKET, table, NOW)
    confirm_action(table, LIAM, proposed["action_id"])
    result = escalate_once(LIAM, {**TICKET, **changed}, table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert result["action_id"] != proposed["action_id"]
    assert only_tickets(table) == []


def test_an_expired_confirmation_asks_again_and_opens_nothing(table: Any) -> None:
    proposed = escalate_once(LIAM, TICKET, table, NOW)
    confirm_action(table, LIAM, proposed["action_id"])
    result = escalate_once(LIAM, TICKET, table, NOW + timedelta(minutes=16))

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert only_tickets(table) == []
    [item] = confirmation_items(table)
    assert item["status"] == "PROPOSED"


def test_a_confirmation_that_expires_during_the_call_opens_nothing(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tools.escalate_to_hr.handler as module

    proposed = escalate_once(LIAM, TICKET, table, NOW)
    confirm_action(table, LIAM, proposed["action_id"])
    monkeypatch.setattr(module, "is_confirmed", lambda *a: True)
    result = escalate_once(LIAM, TICKET, table, NOW + timedelta(minutes=16))

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert only_tickets(table) == []
    assert items_with_prefix(table, "TENANT#acme#IDEM#escalate-") == []
    [item] = confirmation_items(table)
    assert item["status"] == "PROPOSED"


def test_another_employees_confirmation_is_not_used(table: Any) -> None:
    proposed = escalate_once(AVA, TICKET, table, NOW)
    confirm_action(table, AVA, proposed["action_id"])
    result = escalate_once(LIAM, TICKET, table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert only_tickets(table, LIAM) == []
    assert only_tickets(table, AVA) == []
    ava_item = next(i for i in confirmation_items(table) if "#e006#" in str(i["SK"]))
    assert ava_item["status"] == "CONFIRMED"


def test_a_retry_after_success_needs_no_confirmation(table: Any) -> None:
    first = escalate(LIAM, TICKET, table, NOW)
    again = escalate_once(LIAM, TICKET, table, NOW)

    assert again == first
    assert len(only_tickets(table)) == 1
    assert confirmation_items(table) == []


def test_every_confirmation_key_starts_with_the_tenant(table: Any) -> None:
    escalate_once(LIAM, TICKET, table, NOW)
    escalate_once(AVA, TICKET, table, NOW)
    items = confirmation_items(table)
    assert len(items) == 2
    assert all(str(i["PK"]).startswith("TENANT#acme") for i in items)


def _stored_ticket_reply(table: Any, now: Any = NOW) -> dict[str, Any]:
    from tools.escalate_to_hr.handler import escalation_key
    from tools.shared.requests import idempotency_key_item

    stored = {"status": "OPENED", "ticket_id": "t_aaaaaaaaaaaa", "message": "HR will contact you."}
    table.put_item(
        Item={
            **idempotency_key_item(LIAM, escalation_key(LIAM, "Leave of absence", now)),
            "result": stored,
        }
    )
    return stored


def _miss_stored_once(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    import tools.escalate_to_hr.handler as module

    real = module.stored_result
    misses = {"left": 1}

    def missed_once(*a: Any) -> Any:
        if misses["left"]:
            misses["left"] -= 1
            return None
        return real(*a)

    monkeypatch.setattr(module, "stored_result", missed_once)
    return misses


def test_a_lost_idempotency_race_returns_the_stored_reply(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposed = escalate_once(LIAM, TICKET, table, NOW)
    confirm_action(table, LIAM, proposed["action_id"])
    stored = _stored_ticket_reply(table)
    misses = _miss_stored_once(monkeypatch)
    before = len(audit_items(table))
    result = escalate_once(LIAM, TICKET, table, NOW)

    assert result == stored
    assert misses["left"] == 0
    assert only_tickets(table) == []  # the transaction rolled back
    assert len(audit_items(table)) == before + 1
    assert sum(1 for r in audit_items(table) if r["result"].get("replay")) == 1
    [item] = confirmation_items(table)
    assert item["status"] == "CONFIRMED"  # not spent


def test_the_idempotency_race_wins_over_a_lost_confirmation(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both the idempotency record (item 1) and the confirmation (item 3) fail: the stored
    # reply is returned, not a new proposal.
    import tools.escalate_to_hr.handler as module

    proposed = escalate_once(LIAM, TICKET, table, NOW)
    confirm_action(table, LIAM, proposed["action_id"])
    late = NOW + timedelta(minutes=16)
    stored = _stored_ticket_reply(table, late)
    misses = _miss_stored_once(monkeypatch)
    monkeypatch.setattr(module, "is_confirmed", lambda *a: True)
    result = escalate_once(LIAM, TICKET, table, late)

    assert result == stored
    assert misses["left"] == 0
    assert only_tickets(table) == []
