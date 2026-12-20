"""publish_pto_events: stream records become bus events, once per transition."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from tests.unit.request_helpers import items_with_prefix, table
from workflows.events.publish import event_for, process

__all__ = ["table"]

NOW = 1_800_000_000
SER = TypeSerializer()


class FakeEvents:
    def __init__(self, fail: bool = False) -> None:
        self.entries: list[dict[str, Any]] = []
        self.fail = fail

    def put_events(self, Entries: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        if self.fail:
            raise RuntimeError("bus down")
        self.entries.extend(Entries)
        return {"FailedEntryCount": 0}


def request_item(status: str, pk: str = "TENANT#acme#EMP#e001", **extra: Any) -> dict[str, Any]:
    return {
        "PK": pk,
        "SK": "REQ#r1",
        "request_id": "r1",
        "leave_type": "vacation",
        "start": "2027-01-04",
        "end": "2027-01-05",
        "hours": Decimal(1600),
        "status": status,
        "created_at": "2026-12-01T10:00:00+00:00",
        "decided_at": "2026-12-02T10:00:00+00:00",
        "cancelled_at": "2026-12-03T10:00:00+00:00",
        "note": "private",
        **extra,
    }


def record(kind: str, item: dict[str, Any], rid: str = "1") -> dict[str, Any]:
    image = {k: SER.serialize(v) for k, v in item.items()}
    return {
        "eventID": f"event-{rid}",
        "eventName": kind,
        "dynamodb": {"NewImage": image, "SequenceNumber": rid},
    }


def with_time(rec: dict[str, Any], value: Any) -> dict[str, Any]:
    rec["dynamodb"]["ApproximateCreationDateTime"] = value
    return rec


@pytest.mark.parametrize(
    ("kind", "status", "detail_type", "stamp"),
    [
        ("INSERT", "PENDING", "PTORequested", "2026-12-01T10:00:00+00:00"),
        ("MODIFY", "APPROVED", "PTOApproved", "2026-12-02T10:00:00+00:00"),
        ("MODIFY", "CANCELLED", "PTOCancelled", "2026-12-03T10:00:00+00:00"),
    ],
)
def test_event_for_each_transition(kind: str, status: str, detail_type: str, stamp: str) -> None:
    found = event_for(record(kind, request_item(status)))
    assert found is not None
    got_type, detail = found
    assert got_type == detail_type
    assert detail == {
        "event_id": f"r1#{detail_type}",
        "tenant_id": "acme",
        "request_id": "r1",
        "employee_id": "e001",
        "leave_type": "vacation",
        "start_date": "2027-01-04",
        "end_date": "2027-01-05",
        "hours": 1600,
        "status": status,
        "occurred_at": stamp,
    }
    assert isinstance(detail["hours"], int)
    assert "private" not in json.dumps(detail)


@pytest.mark.parametrize(
    ("kind", "status"),
    [("MODIFY", "PENDING"), ("INSERT", "APPROVED"), ("MODIFY", "REJECTED"), ("MODIFY", "EXPIRED")],
)
def test_other_changes_are_ignored(kind: str, status: str) -> None:
    assert event_for(record(kind, request_item(status))) is None


def test_non_request_items_are_ignored() -> None:
    other = {"PK": "TENANT#acme#EMP#e001", "SK": "BAL#vacation", "status": "APPROVED"}
    assert event_for(record("MODIFY", other)) is None
    assert event_for({"eventName": "REMOVE", "dynamodb": {}}) is None


def test_repeated_modify_publishes_once(table: Any) -> None:
    events = FakeEvents()
    rec = record("MODIFY", request_item("APPROVED"))
    first = process(table, events, "bus", [rec], NOW)
    again = process(table, events, "bus", [rec, rec], NOW)
    assert first == again == {"batchItemFailures": []}
    assert len(events.entries) == 1
    entry = events.entries[0]
    assert entry["Source"] == "agentic-hr.pto"
    assert entry["DetailType"] == "PTOApproved"
    assert entry["EventBusName"] == "bus"
    claims = items_with_prefix(table, "TENANT#acme#EVENT")
    assert [c["SK"] for c in claims] == ["r1#PTOApproved"]
    assert claims[0]["expires_at"] == NOW + 30 * 24 * 3600


def test_publish_failure_claims_nothing_and_reports(table: Any) -> None:
    rec = record("MODIFY", request_item("APPROVED"), rid="seq-9")
    out = process(table, FakeEvents(fail=True), "bus", [rec], NOW)
    assert out == {"batchItemFailures": [{"itemIdentifier": "seq-9"}]}
    assert items_with_prefix(table, "TENANT#acme#EVENT") == []
    retry_events = FakeEvents()
    assert process(table, retry_events, "bus", [rec], NOW) == {"batchItemFailures": []}
    assert len(retry_events.entries) == 1


def test_bad_tenant_id_is_skipped(table: Any) -> None:
    events = FakeEvents()
    bad = record("MODIFY", request_item("APPROVED", pk="TENANT#Bad_Id#EMP#e001"), rid="a")
    good = record("MODIFY", request_item("APPROVED"), rid="b")
    assert process(table, events, "bus", [bad, good], NOW) == {"batchItemFailures": []}
    assert [json.loads(e["Detail"])["tenant_id"] for e in events.entries] == ["acme"]


def test_claim_write_failure_after_publish_repeats_never_loses(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = record("MODIFY", request_item("APPROVED"), rid="seq-3")
    events = FakeEvents()
    real_put = table.put_item

    def failing_put(**_: Any) -> Any:
        raise ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")

    monkeypatch.setattr(table, "put_item", failing_put)
    out = process(table, events, "bus", [rec], NOW)
    assert out == {"batchItemFailures": [{"itemIdentifier": "seq-3"}]}
    assert len(events.entries) == 1  # published before the claim failed
    monkeypatch.setattr(table, "put_item", real_put)
    assert process(table, events, "bus", [rec], NOW) == {"batchItemFailures": []}
    assert len(events.entries) == 2  # at least once: the retry publishes again
    assert process(table, events, "bus", [rec], NOW) == {"batchItemFailures": []}
    assert len(events.entries) == 2  # claimed now: no third publish


class RejectingEvents(FakeEvents):
    def put_events(self, Entries: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        return {"FailedEntryCount": 1, "Entries": [{"ErrorCode": "ThrottlingException"}]}


class FailOnceEvents(FakeEvents):
    """Rejects the first call only."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def put_events(self, Entries: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("bus down")
        return super().put_events(Entries)


def test_rejected_entry_is_a_failure_and_not_claimed(table: Any) -> None:
    rec = record("MODIFY", request_item("APPROVED"), rid="seq-5")
    out = process(table, RejectingEvents(), "bus", [rec], NOW)
    assert out == {"batchItemFailures": [{"itemIdentifier": "seq-5"}]}
    assert items_with_prefix(table, "TENANT#acme#EVENT") == []


def test_mixed_batch_reports_only_the_failing_record(table: Any) -> None:
    events = FailOnceEvents()
    first = record("MODIFY", request_item("APPROVED"), rid="seq-1")
    other = request_item("CANCELLED", pk="TENANT#acme#EMP#e002", request_id="r2")
    second = record("MODIFY", other, rid="seq-2")
    out = process(table, events, "bus", [first, second], NOW)
    assert out == {"batchItemFailures": [{"itemIdentifier": "seq-1"}]}
    assert [e["DetailType"] for e in events.entries] == ["PTOCancelled"]


# The stamps in request_item are 2026-12-02 (decided) and 2026-12-03 (cancelled).
DECIDED = 1_796_205_600  # 2026-12-02T10:00:00Z


def test_stale_transition_is_skipped(table: Any) -> None:
    events = FakeEvents()
    rec = with_time(record("MODIFY", request_item("APPROVED")), DECIDED + 40 * 24 * 3600)
    assert process(table, events, "bus", [rec], NOW) == {"batchItemFailures": []}
    assert events.entries == []
    assert items_with_prefix(table, "TENANT#acme#EVENT") == []


def test_fresh_transition_is_published(table: Any) -> None:
    events = FakeEvents()
    rec = with_time(record("MODIFY", request_item("APPROVED")), DECIDED + 3600)
    process(table, events, "bus", [rec], NOW)
    assert len(events.entries) == 1


@pytest.mark.parametrize("value", [None, "not-a-number", "missing"])
def test_missing_or_unreadable_record_time_publishes(table: Any, value: Any) -> None:
    events = FakeEvents()
    rec = record("MODIFY", request_item("APPROVED"))
    if value != "missing":
        with_time(rec, value)
    process(table, events, "bus", [rec], NOW)
    assert len(events.entries) == 1


def test_unreadable_stamp_publishes(table: Any) -> None:
    events = FakeEvents()
    rec = with_time(record("MODIFY", request_item("APPROVED", decided_at="garbage")), DECIDED)
    process(table, events, "bus", [rec], NOW)
    assert len(events.entries) == 1
