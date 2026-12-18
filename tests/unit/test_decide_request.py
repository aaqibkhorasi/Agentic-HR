"""decide_request: the named approver approves or rejects a pending request."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import tools.decide_request.handler as module
from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.request_helpers import (
    LIAM,
    NOW,
    audit_items,
    balance,
    items_with_prefix,
    requests_of,
    table,
)
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.cancel_pto_request.handler import cancel
from tools.decide_request.handler import decide, handler

__all__ = ["table"]

SOFIA = Identity("acme", "e004", "manager")
GRACE = Identity("acme", "e012", "manager")
WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}
TOKEN = "tok-secret-123"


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


def use_sfn(monkeypatch: pytest.MonkeyPatch, fake: FakeSfn) -> FakeSfn:
    monkeypatch.setattr(module, "_sfn_client", lambda: fake)
    return fake


def book(table: Any) -> str:
    result = submit(LIAM, WEEK, table, NOW)
    assert result["status"] == "PENDING"
    return str(result["request_id"])


def hold_token(table: Any, token: str = TOKEN) -> None:
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET task_token = :t",
        ExpressionAttributeValues={":t": token},
    )


def args(request_id: str, decision: str = "APPROVE", **extra: Any) -> dict[str, Any]:
    return {"request_id": request_id, "decision": decision, **extra}


def test_approve_keeps_available_and_clears_pending(table: Any) -> None:
    request_id = book(table)
    assert balance(table, LIAM) == (20000, 4000)
    result = decide(SOFIA, args(request_id), table, NOW)

    assert result == {
        "status": "APPROVED",
        "request_id": request_id,
        "employee": "Liam Chen",
        "leave_type": "VACATION",
        "start": "2027-04-05",
        "end": "2027-04-09",
        "hours": "40.00",
        "message": "Approved. Liam Chen will be told.",
    }
    assert balance(table, LIAM) == (20000, 0)
    [item] = requests_of(table, LIAM)
    assert item["status"] == "APPROVED"
    assert item["decided_by"] == "e004"
    assert item["decided_at"] == "2027-03-01T09:30:00.000+00:00"
    assert "GSI1PK" not in item
    assert "GSI1SK" not in item
    assert "decision_reason" not in item


def test_reject_returns_the_hours_and_keeps_the_reason(table: Any) -> None:
    request_id = book(table)
    result = decide(SOFIA, args(request_id, "REJECT", reason="Release week"), table, NOW)

    assert result["status"] == "REJECTED"
    assert balance(table, LIAM) == (24000, 0)
    [item] = requests_of(table, LIAM)
    assert item["status"] == "REJECTED"
    assert item["decision_reason"] == "Release week"


def test_one_audit_record_with_reason_chars_not_the_reason(table: Any) -> None:
    request_id = book(table)
    before = len(audit_items(table))
    decide(SOFIA, args(request_id, "REJECT", reason="Release week"), table, NOW)
    audits = audit_items(table)
    assert len(audits) == before + 1
    [mine] = [a for a in audits if a["tool"] == "decide_request"]
    assert mine["actor_id"] == "e004"
    assert mine["inputs"] == {
        "request_id": request_id,
        "decision": "REJECT",
        "reason_chars": 12,
    }
    assert "Release week" not in json.dumps(mine, default=str)


def test_a_retry_returns_the_stored_result(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    first = decide(SOFIA, args(request_id), table, NOW)
    again = decide(SOFIA, args(request_id), table, NOW)

    assert again == first
    assert len(fake.calls) == 1
    assert balance(table, LIAM) == (20000, 0)
    audits = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert len(audits) == 2
    [replay] = [a for a in audits if a["result"].get("replay")]
    assert replay["result"] == {"status": "APPROVED", "request_id": request_id, "replay": True}
    keys = [i["PK"] for i in items_with_prefix(table, "TENANT#acme#IDEM#decide-")]
    assert keys == [f"TENANT#acme#IDEM#decide-e004-{request_id}"]


def test_another_managers_request_is_not_found(table: Any) -> None:
    request_id = book(table)
    result = decide(GRACE, args(request_id), table, NOW)

    assert result["status"] == "NOT_FOUND"
    assert result["message"] == "No pending request with that id is waiting on you."
    assert balance(table, LIAM) == (20000, 4000)
    [item] = requests_of(table, LIAM)
    assert item["status"] == "PENDING"
    audits = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert [a["result"]["status"] for a in audits] == ["NOT_FOUND"]


def test_an_employee_cannot_decide_their_own_request(table: Any) -> None:
    request_id = book(table)
    [item] = requests_of(table, LIAM)
    # Forge the queue entry so the caller is both employee and named approver.
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET approver_id = :me, GSI1PK = :q",
        ExpressionAttributeValues={":me": "e005", ":q": "TENANT#acme#APPROVER#e005"},
    )
    result = decide(LIAM, args(request_id), table, NOW)

    assert result["status"] == "NOT_ALLOWED"
    assert balance(table, LIAM) == (20000, 4000)
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"


def test_a_request_that_left_the_queue_is_not_found(table: Any) -> None:
    request_id = book(table)
    cancel(LIAM, {"request_id": request_id}, table, NOW)
    assert decide(SOFIA, args(request_id), table, NOW)["status"] == "NOT_FOUND"


def test_cancelled_after_the_read_is_not_pending(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    real = module.pending_for_approver

    def read_then_cancel(*a: Any) -> Any:
        items = real(*a)
        cancel(LIAM, {"request_id": request_id}, table, NOW)
        return items

    monkeypatch.setattr(module, "pending_for_approver", read_then_cancel)
    result = decide(SOFIA, args(request_id), table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert result["request_status"] == "CANCELLED"
    assert balance(table, LIAM) == (24000, 0)
    assert requests_of(table, LIAM)[0]["status"] == "CANCELLED"
    assert fake.calls == []
    audits = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert [a["result"]["status"] for a in audits] == ["NOT_PENDING"]


def test_cancelled_between_the_get_and_the_write_is_not_pending(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = book(table)
    real = module.pending_for_approver

    def read_then_flip(*a: Any) -> Any:
        items = real(*a)
        # Pretend the consistent read still sees PENDING: cancel after the checks run.
        original = table.get_item

        def get_then_cancel(**kw: Any) -> Any:
            out = original(**kw)
            if kw["Key"]["SK"].startswith("REQ#"):
                monkeypatch.setattr(table, "get_item", original)
                cancel(LIAM, {"request_id": request_id}, table, NOW)
            return out

        monkeypatch.setattr(table, "get_item", get_then_cancel)
        return items

    monkeypatch.setattr(module, "pending_for_approver", read_then_flip)
    result = decide(SOFIA, args(request_id), table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert balance(table, LIAM) == (24000, 0)


@pytest.mark.parametrize(
    "bad",
    [
        {"request_id": "r_123", "decision": "APPROVE"},
        {"request_id": 5, "decision": "APPROVE"},
        {"decision": "APPROVE"},
        {"request_id": "r_0123456789ab", "decision": "MAYBE"},
        {"request_id": "r_0123456789ab"},
        {"request_id": "r_0123456789ab", "decision": "REJECT", "reason": "x" * 501},
        {"request_id": "r_0123456789ab", "decision": "REJECT", "reason": 7},
    ],
)
def test_bad_input(table: Any, bad: dict[str, Any]) -> None:
    assert decide(SOFIA, bad, table, NOW)["status"] == "INVALID_INPUT"
    [audit] = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert audit["result"] == {"status": "INVALID_INPUT"}
    assert audit["inputs"] == {}


def test_approve_resumes_the_workflow(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    decide(SOFIA, args(request_id), table, NOW)

    assert fake.calls == [{"taskToken": TOKEN, "output": json.dumps({"outcome": "APPROVED"})}]
    assert "task_token" not in requests_of(table, LIAM)[0]


def test_reject_resumes_with_rejected(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    decide(SOFIA, args(request_id, "REJECT"), table, NOW)
    assert fake.calls == [{"taskToken": TOKEN, "output": json.dumps({"outcome": "REJECTED"})}]


def test_no_token_sends_nothing(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    assert decide(SOFIA, args(request_id), table, NOW)["status"] == "APPROVED"
    assert fake.calls == []


def test_a_refused_decision_sends_nothing(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    hold_token(table)
    decide(GRACE, args(request_id), table, NOW)
    assert fake.calls == []
    assert requests_of(table, LIAM)[0]["task_token"] == TOKEN


@pytest.mark.parametrize("code", ["TaskTimedOut", "TaskDoesNotExist", "InvalidToken", "Boom"])
def test_a_failed_send_does_not_change_the_reply(
    table: Any, monkeypatch: pytest.MonkeyPatch, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    fake = use_sfn(monkeypatch, FakeSfn(code))
    request_id = book(table)
    hold_token(table)
    with caplog.at_level(logging.INFO, logger="agentic_hr"):
        result = decide(SOFIA, args(request_id), table, NOW)

    assert result["status"] == "APPROVED"
    assert len(fake.calls) == 1
    assert balance(table, LIAM) == (20000, 0)
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "agentic_hr"]
    failed = [e for e in events if e["event"] == "workflow_resume_failed"]
    assert [e["error_code"] for e in failed] == [code]
    assert TOKEN not in caplog.text


def test_the_reply_never_includes_workflow_fields(table: Any) -> None:
    request_id = book(table)
    hold_token(table)
    text = json.dumps(decide(SOFIA, args(request_id), table, NOW))
    assert TOKEN not in text
    assert "execution" not in text


def test_forged_ids_in_the_event_are_ignored(table: Any) -> None:
    request_id = book(table)
    forged = args(request_id, tenant_id="other", employee_id="e012", role="hr", approver_id="e012")
    assert decide(GRACE, forged, table, NOW)["status"] == "NOT_FOUND"
    assert decide(SOFIA, forged, table, NOW)["status"] == "APPROVED"
    assert requests_of(table, LIAM)[0]["decided_by"] == "e004"


def test_pending_hours_guard_stops_a_double_release(table: Any) -> None:
    request_id = book(table)
    table.update_item(
        Key={"PK": "TENANT#acme#EMP#e005", "SK": "BAL#VACATION"},
        UpdateExpression="SET hours_pending = :z",
        ExpressionAttributeValues={":z": 0},
    )
    with pytest.raises(ClientError):
        decide(SOFIA, args(request_id), table, NOW)
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"


def test_handler_uses_the_context_identity(table: Any) -> None:
    request_id = book(table)
    ctx = tool_context(SOFIA_HEADERS, "decide___decide_request")
    assert handler(args(request_id), ctx)["status"] == "APPROVED"


def test_handler_without_identity_is_refused(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler(args("r_0123456789ab"), tool_context(None))


def test_queue_entry_is_gone_after_a_decision(table: Any) -> None:
    request_id = book(table)
    decide(SOFIA, args(request_id), table, NOW)
    queue = table.query(
        IndexName="GSI1", KeyConditionExpression=Key("GSI1PK").eq("TENANT#acme#APPROVER#e004")
    )["Items"]
    assert [i for i in queue if i["request_id"] == request_id] == []


def test_a_rejected_request_frees_its_dates_for_a_new_submit(table: Any) -> None:
    request_id = book(table)
    decide(SOFIA, args(request_id, "REJECT"), table, NOW)
    assert balance(table, LIAM) == (24000, 0)

    again = submit(LIAM, WEEK, table, NOW)

    assert again["status"] == "PENDING"
    assert again["request_id"] != request_id
    assert balance(table, LIAM) == (20000, 4000)


def test_an_approved_request_keeps_its_submit_record(table: Any) -> None:
    request_id = book(table)
    decide(SOFIA, args(request_id), table, NOW)
    assert submit(LIAM, WEEK, table, NOW)["request_id"] == request_id


def test_a_lost_idempotency_race_on_reject_returns_the_stored_result(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = book(table)
    real = module.pending_for_approver

    def read_then_decide(*a: Any) -> Any:
        items = real(*a)
        table.put_item(
            Item={
                "PK": f"TENANT#acme#IDEM#decide-e004-{request_id}",
                "SK": "IDEM",
                "result": {"status": "REJECTED", "request_id": request_id},
            }
        )
        return items

    monkeypatch.setattr(module, "pending_for_approver", read_then_decide)
    result = decide(SOFIA, args(request_id, "REJECT"), table, NOW)
    assert result == {"status": "REJECTED", "request_id": request_id}
    assert balance(table, LIAM) == (20000, 4000)


@pytest.mark.parametrize("value", [None, ""])
def test_an_empty_reason_is_no_reason(table: Any, value: Any) -> None:
    request_id = book(table)
    assert decide(SOFIA, args(request_id, reason=value), table, NOW)["status"] == "APPROVED"


@pytest.mark.parametrize("value", [0, False, [], {}])
def test_a_falsy_non_text_reason_is_invalid(table: Any, value: Any) -> None:
    request_id = book(table)
    assert decide(SOFIA, args(request_id, reason=value), table, NOW)["status"] == "INVALID_INPUT"


def test_an_employee_cannot_decide_and_the_refusal_is_audited(table: Any) -> None:
    request_id = book(table)
    before = len(audit_items(table))
    result = decide(LIAM, args(request_id), table, NOW)
    assert result["status"] == "NOT_ALLOWED"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert len(audit_items(table)) == before + 1


def test_the_handler_refuses_an_employee_identity(table: Any) -> None:
    request_id = book(table)
    headers = {"x-tenant-id": "acme", "x-employee-id": "e005", "x-role": "employee"}
    ctx = tool_context(headers, "decide___decide_request")
    assert handler(args(request_id), ctx)["status"] == "NOT_ALLOWED"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"


def test_the_decision_is_case_insensitive(table: Any) -> None:
    request_id = book(table)
    assert decide(SOFIA, args(request_id, " approve "), table, NOW)["status"] == "APPROVED"
