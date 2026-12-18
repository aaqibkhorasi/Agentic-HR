"""A denied or failed AWS call: generic reply, one tool_error line, an ERROR audit record."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from botocore.exceptions import ClientError

from tests.unit.request_helpers import audit_items, table
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.cancel_pto_request import handler as cancel_module
from tools.decide_request import handler as decide_module
from tools.escalate_to_hr import handler as escalate_module
from tools.find_candidate_dates import handler as dates_module
from tools.get_my_requests import handler as my_requests_module
from tools.get_pto_balance import handler as balance_module
from tools.get_team_calendar import handler as calendar_module
from tools.list_pending_approvals import handler as pending_module
from tools.search_policy import handler as search_module
from tools.shared.errors import ERROR_REPLY
from tools.submit_pto_request import handler as submit_module

__all__ = ["table"]

ACCOUNT_TEXT = "arn:aws:sts::123456789012:assumed-role/hr-data-x/s is not authorized"
SESSION = "sess-0123456789"
HEADERS = {**SOFIA_HEADERS, "x-session-id": SESSION}

CASES = [
    (balance_module, "get_pto_balance", {}),
    (my_requests_module, "get_my_requests", {}),
    (calendar_module, "get_team_calendar", {"start": "2027-04-01", "end": "2027-04-30"}),
    (dates_module, "find_candidate_dates", {"month": "2027-04", "days": 5}),
    (pending_module, "list_pending_approvals", {}),
    (search_module, "search_policy", {"query": "carryover"}),
    (
        submit_module,
        "submit_pto_request",
        {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"},
    ),
    (cancel_module, "cancel_pto_request", {"request_id": "r_0123456789ab"}),
    (escalate_module, "escalate_to_hr", {"topic": "Leave of absence"}),
    (decide_module, "decide_request", {"request_id": "r_0123456789ab", "decision": "approve"}),
]


def _denied(operation: str, service: str = "dynamodb") -> ClientError:
    return ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": ACCOUNT_TEXT}}, operation
    )


class DeniedClient:
    def __getattr__(self, name: str) -> Any:
        def fail(*args: Any, **kwargs: Any) -> Any:
            raise _denied(name)

        return fail


class DenyingTable:
    """Reads and updates are denied, as when a key leaves the session's tenant. Puts go through."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.meta = type("Meta", (), {"client": DeniedClient()})()

    def put_item(self, **kwargs: Any) -> Any:
        return self._real.put_item(**kwargs)

    def __getattr__(self, name: str) -> Any:
        def fail(*args: Any, **kwargs: Any) -> Any:
            raise _denied(name)

        return fail


class DeniedVectors:
    def query_vectors(self, **kwargs: Any) -> Any:
        raise _denied("QueryVectors")


class FakeEmbedder:
    def embed(self, text: str) -> list[float]:
        return [0.0]


def _setup(module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VECTOR_BUCKET", "b")
    monkeypatch.setenv("POLICY_INDEX", "i")
    if module is search_module:
        monkeypatch.setattr(module, "make_clients", lambda: (FakeEmbedder(), DeniedVectors()))


@pytest.mark.parametrize(("module", "tool", "event"), CASES)
def test_dynamodb_access_denied_gets_a_generic_reply_a_log_line_and_an_error_audit(
    table: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    module: Any,
    tool: str,
    event: dict[str, Any],
) -> None:
    _setup(module, monkeypatch)
    monkeypatch.setattr(module, "tenant_table", lambda *a, **k: DenyingTable(table))
    caplog.set_level(logging.INFO, logger="agentic_hr")

    result = module.handler(event, tool_context(HEADERS, f"pto___{tool}"))

    assert result == ERROR_REPLY
    lines = [json.loads(r.message) for r in caplog.records]
    [error] = [line for line in lines if line["event"] == "tool_error"]
    assert error["tenant_id"] == "acme"
    assert error["tool"] == tool
    assert error["error_code"] == "AccessDeniedException"
    text = json.dumps(lines) + json.dumps(result)
    assert "arn:" not in text
    assert "123456789012" not in text
    assert "not authorized" not in text
    [record] = [r for r in audit_items(table) if r["tool"] == tool]
    assert record["result"] == {
        "status": "ERROR",
        "outcome": "ERROR",
        "error_code": "AccessDeniedException",
    }
    assert record["session_id"] == SESSION


@pytest.mark.parametrize(("module", "tool", "event"), CASES)
def test_an_sts_failure_gets_a_generic_reply_and_no_secrets_in_the_log(
    table: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    module: Any,
    tool: str,
    event: dict[str, Any],
) -> None:
    _setup(module, monkeypatch)

    def sts_denied(*args: Any, **kwargs: Any) -> Any:
        raise _denied("AssumeRole")

    monkeypatch.setattr(module, "tenant_table", sts_denied)
    caplog.set_level(logging.INFO, logger="agentic_hr")

    result = module.handler(event, tool_context(HEADERS, f"pto___{tool}"))

    assert result == ERROR_REPLY
    lines = [json.loads(r.message) for r in caplog.records]
    assert [line["event"] for line in lines] == ["tool_error"]
    assert lines[0]["error_code"] == "AccessDeniedException"
    assert "123456789012" not in json.dumps(lines)
    # The table could not be reached, so there is nothing to audit into.
    assert audit_items(table) == []


def test_a_failed_error_audit_is_logged_and_the_reply_is_still_generic(
    table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class AllDenied(DenyingTable):
        def put_item(self, **kwargs: Any) -> Any:
            raise _denied("PutItem")

    monkeypatch.setattr(balance_module, "tenant_table", lambda *a, **k: AllDenied(table))
    caplog.set_level(logging.INFO, logger="agentic_hr")

    result = balance_module.handler({}, tool_context(HEADERS))

    assert result == ERROR_REPLY
    events = [json.loads(r.message)["event"] for r in caplog.records]
    assert events == ["tool_error", "audit_failed"]
    assert audit_items(table) == []
