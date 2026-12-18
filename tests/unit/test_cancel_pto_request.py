"""cancel_pto_request: own pending requests only; the hours go back; the dates can be rebooked."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

import tools.cancel_pto_request.handler as module
from auth.pre_token import InvalidIdentityError
from tests.unit.request_helpers import (
    AVA,
    LIAM,
    NOW,
    audit_items,
    balance,
    confirm_action,
    confirmation_items,
    items_with_prefix,
    requests_of,
    table,
)
from tests.unit.request_helpers import cancel_confirmed as cancel
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import tool_context
from tools.cancel_pto_request.handler import cancel as cancel_once
from tools.cancel_pto_request.handler import handler
from tools.get_my_requests.handler import my_requests

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}


def confirm_ready(table: Any, request_id: str) -> None:
    """Propose and confirm the cancel, so only the final call runs under a test's patches."""
    proposed = cancel_once(LIAM, {"request_id": request_id}, table, NOW)
    assert proposed["status"] == "NEEDS_CONFIRMATION"
    confirm_action(table, LIAM, proposed["action_id"])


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
    confirm_ready(table, request_id)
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
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert balance(table, LIAM) == (20000, 4000)


@pytest.mark.parametrize("request_id", ["", "r_xyz", "r_0123456789ab#x", 7, None])
def test_bad_request_ids_are_refused(table: Any, request_id: Any) -> None:
    result = cancel(LIAM, {"request_id": request_id}, table, NOW)
    assert result["status"] == "INVALID_INPUT"


def test_cancel_writes_one_audit_record(table: Any) -> None:
    request_id = book(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    cancel(AVA, {"request_id": request_id}, table, NOW)  # not found: audited

    records = [r for r in audit_items(table) if r["tool"] == "cancel_pto_request"]
    assert sorted(str(r["result"]["status"]) for r in records) == [
        "CANCELLED",
        "NEEDS_CONFIRMATION",
        "NOT_FOUND",
    ]
    assert all(r["inputs"] == {"request_id": request_id} for r in records)


def test_a_retry_is_audited_once_as_a_replay(table: Any) -> None:
    request_id = book(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW, "sess-1")
    again = cancel(LIAM, {"request_id": request_id}, table, NOW, "sess-1")

    assert again["status"] == "CANCELLED"
    records = [r for r in audit_items(table) if r["tool"] == "cancel_pto_request"]
    assert len(records) == 3  # the proposal, the cancel and the replay
    [replay] = [r for r in records if r["result"].get("replay")]
    assert replay["result"] == {
        "status": "CANCELLED",
        "request_id": request_id,
        "hours_returned": again["hours_returned"],
        "replay": True,
    }
    assert replay["session_id"] == "sess-1"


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


class FakeSfn:
    def __init__(self, error_code: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error_code = error_code

    def send_task_success(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error_code:
            raise ClientError(
                {"Error": {"Code": self.error_code, "Message": "x"}}, "SendTaskSuccess"
            )
        return {}


def hold_token(table: Any, token: str = "tok-secret-123") -> None:
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET task_token = :t",
        ExpressionAttributeValues={":t": token},
    )


def use_sfn(monkeypatch: pytest.MonkeyPatch, fake: FakeSfn) -> FakeSfn:
    monkeypatch.setattr(module, "_sfn_client", lambda: fake)
    return fake


def test_cancel_resumes_the_waiting_workflow(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    result = cancel(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "CANCELLED"
    assert fake.calls == [
        {"taskToken": "tok-secret-123", "output": json.dumps({"outcome": "CANCELLED"})}
    ]
    [item] = requests_of(table, LIAM)
    assert "task_token" not in item


def test_cancel_without_a_token_sends_nothing(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    assert cancel(LIAM, {"request_id": request_id}, table, NOW)["status"] == "CANCELLED"
    assert fake.calls == []


@pytest.mark.parametrize("code", ["TaskTimedOut", "TaskDoesNotExist", "InvalidToken", "Boom"])
def test_a_failed_send_does_not_change_the_reply(
    table: Any, monkeypatch: pytest.MonkeyPatch, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    fake = use_sfn(monkeypatch, FakeSfn(code))
    request_id = book(table)
    hold_token(table)
    with caplog.at_level(logging.INFO, logger="agentic_hr"):
        result = cancel(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "CANCELLED"
    assert len(fake.calls) == 1
    assert balance(table, LIAM) == (24000, 0)
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "agentic_hr"]
    failed = [e for e in events if e["event"] == "workflow_resume_failed"]
    assert [e["error_code"] for e in failed] == [code]
    assert "tok-secret-123" not in caplog.text


def test_a_stored_retry_does_not_send_again(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    assert len(fake.calls) == 1


def test_a_refused_cancel_sends_nothing(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    assert cancel(AVA, {"request_id": request_id}, table, NOW)["status"] == "NOT_FOUND"
    assert fake.calls == []


def test_replies_never_include_the_task_token(table: Any) -> None:
    request_id = book(table)
    hold_token(table)
    listed = my_requests(LIAM, table)
    assert "tok-secret-123" not in json.dumps(listed)
    assert "tok-secret-123" not in json.dumps(cancel(LIAM, {"request_id": request_id}, table, NOW))


def test_the_submit_reply_never_includes_the_task_token(table: Any) -> None:
    book(table)
    hold_token(table)
    replay = submit(LIAM, WEEK, table, NOW)  # stored reply of the same booking
    assert replay["status"] == "PENDING"
    assert "tok-secret-123" not in json.dumps(replay)


def test_a_failed_token_removal_does_not_change_the_reply(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    confirm_ready(table, request_id)
    hold_token(table)
    real = module.own_requests

    def read_then_break(*args: Any) -> Any:
        items = real(*args)
        monkeypatch.setattr(
            table.meta.client,
            "update_item",
            lambda **_: (_ for _ in ()).throw(
                ClientError(
                    {"Error": {"Code": "ThrottlingException", "Message": "x"}}, "UpdateItem"
                )
            ),
        )
        return items

    monkeypatch.setattr(module, "own_requests", read_then_break)
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "CANCELLED"
    assert fake.calls == []


def test_a_token_stored_after_the_read_is_still_sent(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    confirm_ready(table, request_id)
    real = module.own_requests

    def read_then_hold(*args: Any) -> Any:
        items = real(*args)  # the token is not on what cancel read
        hold_token(table, "late-token")
        return items

    monkeypatch.setattr(module, "own_requests", read_then_hold)
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "CANCELLED"
    assert fake.calls == [
        {"taskToken": "late-token", "output": json.dumps({"outcome": "CANCELLED"})}
    ]
    [item] = requests_of(table, LIAM)
    assert "task_token" not in item


def test_a_token_removal_on_a_vanished_item_is_logged_and_sends_nothing(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    confirm_ready(table, request_id)
    hold_token(table)
    real = module.own_requests

    def read_then_fail_condition(*args: Any) -> Any:
        items = real(*args)
        monkeypatch.setattr(
            table.meta.client,
            "update_item",
            lambda **kw: (
                (_ for _ in ()).throw(
                    ClientError(
                        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}},
                        "UpdateItem",
                    )
                )
                if kw.get("ConditionExpression") == "attribute_exists(PK)"
                else {}
            ),
        )
        return items

    monkeypatch.setattr(module, "own_requests", read_then_fail_condition)
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "CANCELLED"
    assert fake.calls == []


# --- confirm before acting -------------------------------------------------------------

SECOND_WEEK = {"start": "2027-04-12", "end": "2027-04-16", "leave_type": "VACATION"}


def test_the_first_call_proposes_and_cancels_nothing(table: Any) -> None:
    request_id = book(table)
    before = len(audit_items(table))
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert result["tool"] == "cancel_pto_request"
    assert result["action"] == {
        "request_id": request_id,
        "leave_type": "VACATION",
        "start": "2027-04-05",
        "end": "2027-04-09",
        "hours": 4000,
    }
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)
    assert items_with_prefix(table, "TENANT#acme#IDEM#cancel") == []
    new = [r for r in audit_items(table) if r["tool"] == "cancel_pto_request"]
    assert len(audit_items(table)) == before + 1
    [record] = new
    assert record["result"] == {"status": "NEEDS_CONFIRMATION", "action_id": result["action_id"]}
    [item] = confirmation_items(table)
    assert item["PK"] == "TENANT#acme"
    assert item["SK"] == f"CONFIRM#e005#{result['action_id']}"
    assert item["status"] == "PROPOSED"
    assert item["tool"] == "cancel_pto_request"


@pytest.mark.parametrize("request_id", ["nope", "r_aaaaaaaaaaaa"], ids=["invalid", "not_found"])
def test_a_refused_cancel_proposes_nothing(table: Any, request_id: str) -> None:
    book(table)
    confirmations = len(confirmation_items(table))
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] in ("INVALID_INPUT", "NOT_FOUND")
    assert len(confirmation_items(table)) == confirmations


def test_a_request_that_is_not_pending_proposes_nothing(table: Any) -> None:
    request_id = book(table)
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :a",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": "APPROVED"},
    )
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert confirmation_items(table) == []


def test_a_confirmed_cancel_acts_and_spends_the_confirmation(table: Any) -> None:
    request_id = book(table)
    confirm_ready(table, request_id)
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "CANCELLED"
    assert balance(table, LIAM) == (24000, 0)
    assert confirmation_items(table) == []
    records = [r for r in audit_items(table) if r["tool"] == "cancel_pto_request"]
    assert sorted(r["result"]["status"] for r in records) == ["CANCELLED", "NEEDS_CONFIRMATION"]


def test_a_confirmation_for_another_request_is_not_used(table: Any) -> None:
    first = book(table)
    second = str(submit(LIAM, SECOND_WEEK, table, NOW)["request_id"])
    confirm_ready(table, first)
    result = cancel_once(LIAM, {"request_id": second}, table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert result["action"]["request_id"] == second
    assert {r["status"] for r in requests_of(table, LIAM)} == {"PENDING"}
    assert balance(table, LIAM) == (16000, 8000)


def test_an_expired_confirmation_asks_again_and_cancels_nothing(table: Any) -> None:
    request_id = book(table)
    confirm_ready(table, request_id)
    late = NOW + timedelta(minutes=16)
    result = cancel_once(LIAM, {"request_id": request_id}, table, late)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)
    [item] = confirmation_items(table)
    assert item["status"] == "PROPOSED"


def test_a_confirmation_that_expires_during_the_call_cancels_nothing(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The check passes, then the confirmation lapses before the transaction runs.
    request_id = book(table)
    confirm_ready(table, request_id)
    monkeypatch.setattr(module, "is_confirmed", lambda *a: True)
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW + timedelta(minutes=16))

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)
    assert items_with_prefix(table, "TENANT#acme#IDEM#cancel") == []
    [item] = confirmation_items(table)
    assert item["status"] == "PROPOSED"


def test_another_employees_confirmation_is_not_used(table: Any) -> None:
    request_id = book(table)
    proposed = cancel_once(LIAM, {"request_id": request_id}, table, NOW)
    confirm_action(table, AVA, proposed["action_id"])  # same action id, but Ava's key
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    liam_item = next(i for i in confirmation_items(table) if "#e005#" in str(i["SK"]))
    assert liam_item["status"] == "PROPOSED"


def test_a_retry_after_success_needs_no_confirmation(table: Any) -> None:
    request_id = book(table)
    first = cancel(LIAM, {"request_id": request_id}, table, NOW)
    again = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert again == first
    assert confirmation_items(table) == []
    assert balance(table, LIAM) == (24000, 0)


def test_every_confirmation_key_starts_with_the_tenant(table: Any) -> None:
    request_id = book(table)
    cancel_once(LIAM, {"request_id": request_id}, table, NOW)
    items = confirmation_items(table)
    assert items
    assert all(str(i["PK"]).startswith("TENANT#acme") for i in items)


def test_a_lost_idempotency_race_returns_the_stored_reply(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Confirmed first; only the final call misses the reply another copy committed.
    request_id = book(table)
    confirm_ready(table, request_id)
    stored = {"status": "CANCELLED", "request_id": request_id, "hours_returned": "40.00"}
    table.put_item(
        Item={"PK": f"TENANT#acme#IDEM#cancel-e005-{request_id}", "SK": "IDEM", "result": stored}
    )
    real = module.stored_result
    misses = {"left": 1}

    def missed_once(*a: Any) -> Any:
        if misses["left"]:
            misses["left"] -= 1
            return None
        return real(*a)

    monkeypatch.setattr(module, "stored_result", missed_once)
    before = len(audit_items(table))
    result = cancel_once(LIAM, {"request_id": request_id}, table, NOW)

    assert result == stored
    assert misses["left"] == 0
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"  # the transaction rolled back
    assert balance(table, LIAM) == (20000, 4000)
    assert len(audit_items(table)) == before + 1
    assert sum(1 for r in audit_items(table) if r["result"].get("replay")) == 1
    [item] = confirmation_items(table)
    assert item["status"] == "CONFIRMED"  # not spent
