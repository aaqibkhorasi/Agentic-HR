"""Audit records expire two years after they are written, through the table's TTL attribute."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from auth.pre_token import Identity
from tests.unit.request_helpers import LIAM, NOW, audit_items, table
from tests.unit.request_helpers import cancel_confirmed as cancel
from tests.unit.request_helpers import decide_confirmed as decide
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.get_my_requests.handler import handler as my_requests_handler
from tools.get_pto_balance.handler import handler as balance_handler
from tools.get_team_calendar.handler import handler as calendar_handler
from tools.list_pending_approvals.handler import handler as pending_handler
from tools.shared.audit import AUDIT_RETENTION_DAYS, audit_item
from tools.submit_pto_request.handler import handler as submit_handler

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}
SOFIA = Identity("acme", "e004", "manager")


def test_retention_is_two_years() -> None:
    assert AUDIT_RETENTION_DAYS == 730


def test_expires_at_is_730_days_after_created_at() -> None:
    now = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)

    item = audit_item(LIAM, "get_pto_balance", {}, {"status": "OK"}, now, "evt1")

    assert item["expires_at"] == 1866965400  # 2029-02-28T09:30:00Z, epoch seconds
    assert item["expires_at"] == int((now + timedelta(days=730)).timestamp())
    assert isinstance(item["expires_at"], int)


def _read_tools(table: Any) -> None:
    balance_handler({}, tool_context(SOFIA_HEADERS))
    my_requests_handler({}, tool_context(SOFIA_HEADERS))
    pending_handler({}, tool_context(SOFIA_HEADERS))
    calendar_handler({"start": "2027-04-01", "end": "2027-04-30"}, tool_context(SOFIA_HEADERS))


def _submit_proposal(table: Any) -> None:
    submit_handler(WEEK, tool_context({**SOFIA_HEADERS, "x-employee-id": "e005"}))


def _book_cancel_decide(table: Any) -> None:
    booked = submit(LIAM, WEEK, table, NOW)
    decide(SOFIA, {"request_id": booked["request_id"], "decision": "REJECT"}, table, NOW, None)
    other = submit(LIAM, {**WEEK, "start": "2027-05-03", "end": "2027-05-03"}, table, NOW)
    cancel(LIAM, {"request_id": other["request_id"]}, table, NOW, None)


def _error_path(table: Any) -> None:
    submit_handler({**WEEK, "start": "soon"}, tool_context(SOFIA_HEADERS))


@pytest.mark.parametrize(
    "scenario", [_read_tools, _submit_proposal, _book_cancel_decide, _error_path]
)
def test_every_tool_audit_record_carries_expires_at(table: Any, scenario: Any) -> None:
    scenario(table)

    records = audit_items(table)
    assert records
    for record in records:
        created = datetime.fromisoformat(record["created_at"])
        assert record["expires_at"] == int((created + timedelta(days=730)).timestamp())
