"""Inbox API: routes, status codes, identity from authorizer claims only, one audit per call."""

from __future__ import annotations

import json
from typing import Any

import pytest

import tools.decide_request.handler as decide_module
from tests.unit.request_helpers import (
    LIAM,
    NOW,
    audit_items,
    balance,
    confirmation_items,
    requests_of,
    table,
)
from tests.unit.request_helpers import submit_confirmed as submit
from tools.inbox_api.handler import handler

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}


class FakeSfn:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def send_task_success(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {}


@pytest.fixture
def sfn(monkeypatch: pytest.MonkeyPatch) -> FakeSfn:
    fake = FakeSfn()
    monkeypatch.setattr(decide_module, "_sfn_client", lambda: fake)
    return fake


def claims_of(tenant: str, employee: str, role: str) -> dict[str, str]:
    return {
        "tenant_id": tenant,
        "employee_id": employee,
        "role": role,
        "sub": "x",
        "token_use": "access",
    }


SOFIA = claims_of("acme", "e004", "manager")
GRACE = claims_of("acme", "e012", "manager")
LIAM_CLAIMS = claims_of("acme", "e005", "employee")


def event(
    method: str,
    path: str,
    claims: dict[str, str] | None,
    body: Any = None,
    query: dict[str, str] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "version": "2.0",
        "rawPath": path,
        "rawQueryString": "",
        "queryStringParameters": query,
        "requestContext": {
            "http": {"method": method, "path": path},
            "authorizer": {"jwt": {"claims": claims or {}, "scopes": []}},
        },
        "body": body if isinstance(body, str) or body is None else json.dumps(body),
    }
    if request_id:
        ev["pathParameters"] = {"request_id": request_id}
    return ev


def book(table: Any) -> str:
    result = submit(LIAM, WEEK, table, NOW)
    assert result["status"] == "PENDING"
    return str(result["request_id"])


def decision(request_id: str, claims: dict[str, str] = SOFIA, body: Any = None) -> dict[str, Any]:
    payload = {"decision": "APPROVE"} if body is None else body
    return handler(
        event("POST", f"/inbox/{request_id}/decision", claims, payload, request_id=request_id),
        None,
    )


def test_list_returns_the_queue_and_audits_once(table: Any) -> None:
    request_id = book(table)
    response = handler(event("GET", "/inbox", SOFIA), None)

    assert response["statusCode"] == 200
    assert response["headers"]["Content-Type"] == "application/json"
    [queued] = json.loads(response["body"])["requests"]
    assert queued["request_id"] == request_id
    assert queued["employee"]
    assert queued["briefing_lines"] == []
    records = [r for r in audit_items(table) if r["tool"] == "list_pending_approvals"]
    assert len(records) == 1


def test_list_returns_briefing_lines_and_audit_stays_summary_only(table: Any) -> None:
    request_id = book(table)
    [item] = [
        i for i in table.scan()["Items"] if str(i.get("request_id")) == request_id and "start" in i
    ]
    briefing = {"label": "approve per policy", "summary_status": "protected"}
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET briefing = :b",
        ExpressionAttributeValues={":b": briefing},
    )
    response = handler(event("GET", "/inbox", SOFIA), None)
    [queued] = json.loads(response["body"])["requests"]
    assert queued["briefing_lines"] == ["approve per policy"]
    assert queued["briefing_protected"] is True
    [record] = [r for r in audit_items(table) if r["tool"] == "list_pending_approvals"]
    assert "approve per policy" not in json.dumps(record, default=str)


def test_non_approver_gets_403_on_both_routes(table: Any, sfn: FakeSfn) -> None:
    request_id = book(table)
    listed = handler(event("GET", "/inbox", LIAM_CLAIMS), None)
    decided = decision(request_id, LIAM_CLAIMS)

    assert listed["statusCode"] == 403
    assert decided["statusCode"] == 403
    assert json.loads(decided["body"])["status"] == "NOT_ALLOWED"
    assert balance(table, LIAM) == (20000, 4000)
    assert sfn.calls == []


def test_decide_changes_the_balance_audits_once_and_resumes(table: Any, sfn: FakeSfn) -> None:
    request_id = book(table)
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET task_token = :t",
        ExpressionAttributeValues={":t": "tok-1"},
    )
    response = decision(request_id, body={"decision": "REJECT", "reason": "busy week"})

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["status"] == "REJECTED"
    assert balance(table, LIAM) == (24000, 0)
    assert confirmation_items(table) == []  # a click on the inbox page needs no token
    records = [r for r in audit_items(table) if r["tool"] == "decide_request"]
    assert len(records) == 1
    assert len(sfn.calls) == 1


def test_not_found_and_invalid_input_are_200_with_status(table: Any, sfn: FakeSfn) -> None:
    unknown = decision("r_000000000000")
    bad = decision(book(table), body={"decision": "MAYBE"})

    assert unknown["statusCode"] == 200
    assert json.loads(unknown["body"])["status"] == "NOT_FOUND"
    assert bad["statusCode"] == 200
    assert json.loads(bad["body"])["status"] == "INVALID_INPUT"


def test_another_approver_cannot_decide_it(table: Any, sfn: FakeSfn) -> None:
    request_id = book(table)
    response = decision(request_id, GRACE)

    assert json.loads(response["body"])["status"] == "NOT_FOUND"
    assert balance(table, LIAM) == (20000, 4000)


def test_identity_ignores_body_path_and_query(table: Any, sfn: FakeSfn) -> None:
    request_id = book(table)
    forged = {
        "decision": "APPROVE",
        "tenant_id": "globex",
        "employee_id": "e004",
        "role": "manager",
    }
    ev = event(
        "POST",
        f"/inbox/{request_id}/decision",
        LIAM_CLAIMS,
        forged,
        query={"employee_id": "e004", "role": "manager"},
        request_id=request_id,
    )
    response = handler(ev, None)

    assert response["statusCode"] == 403
    assert balance(table, LIAM) == (20000, 4000)


def test_missing_or_invalid_claims_get_403_and_no_audit(table: Any) -> None:
    response = handler(event("GET", "/inbox", None), None)

    assert response["statusCode"] == 403
    assert audit_items(table) == []


@pytest.mark.parametrize("token_use", ["id", "", None])
def test_tokens_that_are_not_access_tokens_get_403_and_no_audit(
    table: Any, token_use: str | None
) -> None:
    claims: dict[str, Any] = {**SOFIA}
    if token_use is None:
        del claims["token_use"]
    else:
        claims["token_use"] = token_use

    response = handler(event("GET", "/inbox", claims), None)

    assert response["statusCode"] == 403
    assert audit_items(table) == []


@pytest.mark.parametrize("body", ["{not json", "[1, 2]", '"text"', "", None])
def test_malformed_body_is_400(table: Any, body: Any) -> None:
    request_id = book(table)
    response = handler(
        event("POST", f"/inbox/{request_id}/decision", SOFIA, body, request_id=request_id), None
    )

    assert response["statusCode"] == 400
    assert balance(table, LIAM) == (20000, 4000)


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/nope"), ("POST", "/inbox"), ("DELETE", "/inbox"), ("GET", "/inbox/r_1/decision")],
)
def test_unknown_route_is_404(table: Any, method: str, path: str) -> None:
    response = handler(event(method, path, SOFIA), None)

    assert response["statusCode"] == 404


def test_errors_return_no_details(
    table: Any, sfn: FakeSfn, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr("tools.inbox_api.handler.list_and_audit", boom)
    response = handler(event("GET", "/inbox", SOFIA), None)

    assert response["statusCode"] == 500
    assert "secret detail" not in response["body"]


def test_sts_failure_is_a_generic_500_logged_by_code(
    table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from botocore.exceptions import ClientError

    def denied(*args: Any, **kwargs: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "secret detail"}}, "AssumeRole"
        )

    caplog.set_level("INFO")
    monkeypatch.setattr("tools.inbox_api.handler.tenant_table", denied)
    response = handler(event("GET", "/inbox", SOFIA), None)

    assert response["statusCode"] == 500
    assert "secret detail" not in response["body"]
    out = caplog.text
    assert "AccessDenied" in out and "secret detail" not in out


def test_dynamodb_access_denied_is_a_generic_500_with_an_error_audit(
    table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from botocore.exceptions import ClientError

    class Denying:
        def put_item(self, **kwargs: Any) -> Any:
            return table.put_item(**kwargs)

        def query(self, **kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "arn:aws:iam::1:role/x"}},
                "Query",
            )

    caplog.set_level("INFO")
    monkeypatch.setattr("tools.inbox_api.handler.tenant_table", lambda *a, **k: Denying())
    response = handler(event("GET", "/inbox", SOFIA), None)

    assert response["statusCode"] == 500
    assert json.loads(response["body"])["status"] == "ERROR"
    assert "arn:aws" not in response["body"] + caplog.text
    assert '"tool_error"' in caplog.text and "AccessDeniedException" in caplog.text
    [record] = [r for r in audit_items(table) if r["tool"] == "inbox_api"]
    assert record["result"]["outcome"] == "ERROR"


def test_the_reason_is_stored_stripped(table: Any, sfn: FakeSfn) -> None:
    request_id = book(table)
    response = decision(request_id, body={"decision": "REJECT", "reason": "  busy week \n"})

    assert response["statusCode"] == 200
    assert requests_of(table, LIAM)[0]["decision_reason"] == "busy week"
