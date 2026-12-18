"""decide_request: the named approver approves or rejects a pending request."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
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
    confirm_action,
    confirmation_items,
    items_with_prefix,
    requests_of,
    table,
)
from tests.unit.request_helpers import cancel_confirmed as cancel
from tests.unit.request_helpers import decide_confirmed as decide
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.decide_request.handler import decide as decide_once
from tools.decide_request.handler import handler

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


def confirm_ready(table: Any, request_id: str, who: Identity = SOFIA, **kw: Any) -> str:
    """Propose and confirm the decision, so only the final call runs under a test's patches."""
    proposed = decide_once(who, args(request_id, **kw), table, NOW)
    assert proposed["status"] == "NEEDS_CONFIRMATION"
    confirm_action(table, who, proposed["action_id"])
    return str(proposed["action_id"])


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
    assert len(audits) == before + 2  # the proposal and the decision
    [mine] = [
        a for a in audits if a["tool"] == "decide_request" and a["result"]["status"] == "REJECTED"
    ]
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
    assert len(audits) == 3  # the proposal, the decision and the replay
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
    confirm_ready(table, request_id)
    real = module.pending_for_approver

    def read_then_cancel(*a: Any) -> Any:
        items = real(*a)
        cancel(LIAM, {"request_id": request_id}, table, NOW)
        return items

    monkeypatch.setattr(module, "pending_for_approver", read_then_cancel)
    result = decide_once(SOFIA, args(request_id), table, NOW)

    assert result["status"] == "NOT_PENDING"
    assert result["request_status"] == "CANCELLED"
    assert balance(table, LIAM) == (24000, 0)
    assert requests_of(table, LIAM)[0]["status"] == "CANCELLED"
    assert fake.calls == []
    audits = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert sorted(a["result"]["status"] for a in audits) == ["NEEDS_CONFIRMATION", "NOT_PENDING"]


def test_cancelled_between_the_get_and_the_write_is_not_pending(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = book(table)
    confirm_ready(table, request_id)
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
    result = decide_once(SOFIA, args(request_id), table, NOW)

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
    proposed = handler(args(request_id), ctx)
    assert proposed["status"] == "NEEDS_CONFIRMATION"
    confirm_action(table, SOFIA, proposed["action_id"])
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
    # Propose and confirm first; only the final call misses the stored reply that another
    # copy of the call commits before this one's transaction.
    request_id = book(table)
    confirm_ready(table, request_id, decision="REJECT")
    stored = {"status": "REJECTED", "request_id": request_id}
    table.put_item(
        Item={
            "PK": f"TENANT#acme#IDEM#decide-e004-{request_id}",
            "SK": "IDEM",
            "result": stored,
        }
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
    result = decide_once(SOFIA, args(request_id, "REJECT"), table, NOW)

    assert result == stored
    assert misses["left"] == 0
    assert balance(table, LIAM) == (20000, 4000)
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert len(audit_items(table)) == before + 1
    assert sum(1 for r in audit_items(table) if r["result"].get("replay")) == 1
    [item] = confirmation_items(table)  # the transaction rolled back: the token is not spent
    assert item["status"] == "CONFIRMED"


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


# --- confirm before acting -------------------------------------------------------------


def test_the_first_call_proposes_and_decides_nothing(table: Any) -> None:
    request_id = book(table)
    before = len(audit_items(table))
    result = decide_once(SOFIA, args(request_id, reason="  Enjoy  "), table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert result["tool"] == "decide_request"
    assert result["action"] == {
        "request_id": request_id,
        "decision": "APPROVE",
        "reason": "Enjoy",  # stripped: what is shown is what is stored
        "employee": result["action"]["employee"],
        "leave_type": "VACATION",
        "start": "2027-04-05",
        "end": "2027-04-09",
        "hours": 4000,
    }
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)
    assert items_with_prefix(table, "TENANT#acme#IDEM#decide-") == []
    assert len(audit_items(table)) == before + 1
    [record] = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert record["result"] == {
        "status": "NEEDS_CONFIRMATION",
        "action_id": result["action_id"],
        "request_id": request_id,
    }
    assert "Enjoy" not in json.dumps(record, default=str)
    [item] = confirmation_items(table)
    assert item["PK"] == "TENANT#acme"
    assert item["SK"] == f"CONFIRM#e004#{result['action_id']}"
    assert item["status"] == "PROPOSED"


def test_a_refused_decision_proposes_nothing(table: Any) -> None:
    request_id = book(table)
    assert decide_once(GRACE, args(request_id), table, NOW)["status"] == "NOT_FOUND"
    assert decide_once(LIAM, args(request_id), table, NOW)["status"] == "NOT_ALLOWED"
    assert decide_once(SOFIA, args("nope"), table, NOW)["status"] == "INVALID_INPUT"
    assert decide_once(SOFIA, args(request_id, "MAYBE"), table, NOW)["status"] == "INVALID_INPUT"
    assert decide_once(SOFIA, args(request_id, reason=5), table, NOW)["status"] == "INVALID_INPUT"
    assert confirmation_items(table) == []


def test_deciding_your_own_request_proposes_nothing(table: Any) -> None:
    request_id = book(table)
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET approver_id = :me, GSI1PK = :q",
        ExpressionAttributeValues={":me": "e005", ":q": "TENANT#acme#APPROVER#e005"},
    )
    manager_liam = Identity("acme", "e005", "manager")
    assert decide_once(manager_liam, args(request_id), table, NOW)["status"] == "NOT_ALLOWED"
    assert confirmation_items(table) == []


def test_a_request_that_is_not_pending_proposes_nothing(table: Any) -> None:
    request_id = book(table)
    [item] = requests_of(table, LIAM)
    # Still in the queue (GSI1 kept) but no longer pending.
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :a",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": "CANCELLED"},
    )
    result = decide_once(SOFIA, args(request_id), table, NOW)

    assert result["status"] in ("NOT_PENDING", "NOT_FOUND")
    assert confirmation_items(table) == []


def test_a_confirmed_decision_acts_and_spends_the_confirmation(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    confirm_ready(table, request_id, reason="  Enjoy ")
    result = decide_once(SOFIA, args(request_id, reason="Enjoy"), table, NOW)

    assert result["status"] == "APPROVED"
    assert balance(table, LIAM) == (20000, 0)
    assert requests_of(table, LIAM)[0]["decision_reason"] == "Enjoy"
    assert confirmation_items(table) == []
    records = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert sorted(r["result"]["status"] for r in records) == ["APPROVED", "NEEDS_CONFIRMATION"]


@pytest.mark.parametrize(
    "changed",
    [{"decision": "REJECT"}, {"reason": "Not this week"}, {"reason": ""}],
    ids=["decision", "reason", "no_reason"],
)
def test_a_changed_param_needs_its_own_confirmation(table: Any, changed: dict[str, str]) -> None:
    request_id = book(table)
    confirmed = confirm_ready(table, request_id, reason="Enjoy")
    result = decide_once(SOFIA, {**args(request_id, reason="Enjoy"), **changed}, table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert result["action_id"] != confirmed
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)


def test_an_expired_confirmation_asks_again_and_decides_nothing(table: Any) -> None:
    request_id = book(table)
    confirm_ready(table, request_id)
    result = decide_once(SOFIA, args(request_id), table, NOW + timedelta(minutes=16))

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)
    [item] = confirmation_items(table)
    assert item["status"] == "PROPOSED"


def test_a_confirmation_that_expires_during_the_call_decides_nothing(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = book(table)
    confirm_ready(table, request_id)
    monkeypatch.setattr(module, "is_confirmed", lambda *a: True)
    result = decide_once(SOFIA, args(request_id), table, NOW + timedelta(minutes=16))

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    assert balance(table, LIAM) == (20000, 4000)
    assert items_with_prefix(table, "TENANT#acme#IDEM#decide-") == []
    [item] = confirmation_items(table)
    assert item["status"] == "PROPOSED"


def test_only_the_approvers_own_confirmation_is_used(table: Any) -> None:
    request_id = book(table)
    proposed = decide_once(SOFIA, args(request_id), table, NOW)
    # The requester's and another manager's confirmations of the same action id.
    confirm_action(table, LIAM, proposed["action_id"])
    confirm_action(table, GRACE, proposed["action_id"])
    result = decide_once(SOFIA, args(request_id), table, NOW)

    assert result["status"] == "NEEDS_CONFIRMATION"
    assert requests_of(table, LIAM)[0]["status"] == "PENDING"
    sofia_item = next(i for i in confirmation_items(table) if "#e004#" in str(i["SK"]))
    assert sofia_item["status"] == "PROPOSED"


def test_a_retry_after_success_needs_no_confirmation(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    first = decide(SOFIA, args(request_id), table, NOW)
    again = decide_once(SOFIA, args(request_id), table, NOW)

    assert again == first
    assert confirmation_items(table) == []


def test_the_inbox_path_decides_without_a_confirmation(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    result = decide_once(SOFIA, args(request_id), table, NOW, require_confirmation=False)

    assert result["status"] == "APPROVED"
    assert confirmation_items(table) == []
    assert balance(table, LIAM) == (20000, 0)
    records = [a for a in audit_items(table) if a["tool"] == "decide_request"]
    assert [r["result"]["status"] for r in records] == ["APPROVED"]


def test_the_inbox_path_leaves_a_confirmation_alone(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_sfn(monkeypatch, FakeSfn())
    request_id = book(table)
    confirm_ready(table, request_id)
    decide_once(SOFIA, args(request_id), table, NOW, require_confirmation=False)

    [item] = confirmation_items(table)
    assert item["status"] == "CONFIRMED"


def test_every_confirmation_key_starts_with_the_tenant(table: Any) -> None:
    request_id = book(table)
    decide_once(SOFIA, args(request_id), table, NOW)
    items = confirmation_items(table)
    assert items
    assert all(str(i["PK"]).startswith("TENANT#acme") for i in items)
