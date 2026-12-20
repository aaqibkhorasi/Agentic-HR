"""keep_calendar_entries: out-of-office entries follow PTOApproved and PTOCancelled."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key as K

from tests.unit.request_helpers import table
from workflows.events import calendar as cal

__all__ = ["table"]

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


def event(kind: str = "PTOApproved", **detail: Any) -> dict[str, Any]:
    base = {
        "event_id": "ev-1",
        "tenant_id": "acme",
        "request_id": "r1",
        "employee_id": "e001",
        "leave_type": "vacation",
        "start_date": "2027-01-04",
        "end_date": "2027-01-05",
        "hours": 1600,
        "status": "APPROVED",
        "occurred_at": "2026-12-02T10:00:00+00:00",
    }
    return {"source": "agentic-hr.pto", "detail-type": kind, "detail": {**base, **detail}}


@pytest.fixture(autouse=True)
def employee(table: Any) -> None:
    table.put_item(Item={"PK": "TENANT#acme", "SK": "EMP#e001", "name": "Synthetic Person"})


def entries(table: Any) -> list[dict[str, Any]]:
    got = table.query(
        KeyConditionExpression=K("PK").eq("TENANT#acme#EMP#e001") & K("SK").begins_with("CAL#")
    )
    return list(got["Items"])


def test_approved_puts_entry_in_employee_partition(table: Any) -> None:
    assert cal.apply(table, event(), NOW)["status"] == "created"
    (item,) = entries(table)
    assert item["PK"] == "TENANT#acme#EMP#e001"
    assert item["SK"] == "CAL#r1"
    assert item["out_of_office"] is True
    assert item["start_date"] == "2027-01-04"
    assert item["end_date"] == "2027-01-05"
    assert item["leave_type"] == "vacation"
    assert item["hours"] == 1600
    assert item["source_event_id"] == "ev-1"
    # end date 2027-01-05 + 400 days = 2028-02-09, in epoch seconds
    assert item["expires_at"] == int(datetime(2028, 2, 9, tzinfo=UTC).timestamp())


def test_missing_employee_drops_the_event_without_a_put(table: Any) -> None:
    table.delete_item(Key={"PK": "TENANT#acme", "SK": "EMP#e001"})
    result = cal.apply(table, event(), NOW)
    assert result == {"status": "dropped", "reason": "employee_missing"}
    assert entries(table) == []


def test_duplicate_event_is_a_no_op(table: Any) -> None:
    cal.apply(table, event(), NOW)
    again = cal.apply(table, event(event_id="ev-2"), NOW)
    assert again["status"] == "duplicate"
    (item,) = entries(table)
    assert item["source_event_id"] == "ev-1"


def test_cancelled_deletes_and_absent_is_a_no_op(table: Any) -> None:
    cal.apply(table, event(), NOW)
    assert cal.apply(table, event("PTOCancelled", status="CANCELLED"), NOW)["status"] == "removed"
    assert entries(table) == []
    assert cal.apply(table, event("PTOCancelled"), NOW)["status"] == "removed"


@pytest.mark.parametrize(
    "bad",
    [
        {"tenant_id": "Bad Tenant"},
        {"tenant_id": None},
        {"employee_id": "e#1"},
        {"request_id": "../x"},
        {"hours": 16.5},
    ],
)
def test_invalid_event_is_dropped_without_touching_aws(
    bad: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("no data access for an invalid event")

    monkeypatch.setattr(cal, "tenant_table", boom)
    result = cal.handler(event(**bad), None)
    assert result["status"] == "dropped"


def test_handler_uses_tenant_data_for_the_events_tenant(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Any, str, str]] = []

    def fake(identity: Any, name: str, *, tool: str = "tool") -> Any:
        seen.append((identity, name, tool))
        return table

    monkeypatch.setattr(cal, "tenant_table", fake)
    assert cal.handler(event(), None)["status"] == "created"
    identity, name, tool = seen[0]
    assert (identity.tenant_id, name, tool) == ("acme", "hr-agent", cal.TOOL)
    assert len(entries(table)) == 1


def test_other_listings_ignore_calendar_entries(table: Any) -> None:
    cal.apply(table, event(), NOW)
    for prefix in ("REQ#", "BAL#"):
        got = table.query(
            KeyConditionExpression=K("PK").eq("TENANT#acme#EMP#e001") & K("SK").begins_with(prefix)
        )
        assert all(not str(i["SK"]).startswith("CAL#") for i in got["Items"])
