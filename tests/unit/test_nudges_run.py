"""The nightly nudges runner: one tenant per call, counts returned."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest

from seed.load import seed_table
from seed.model import load_seed
from tests.unit.request_helpers import audit_items, items_with_prefix, table
from workflows.nudges import run as run_module

__all__ = ["table"]

NOW = datetime(2027, 3, 1, 2, 0, tzinfo=UTC)  # a Monday
ACME_EMPLOYEES = len(load_seed("acme").employees)


def stale_request(tenant: str, employee: str, approver: str, suffix: str = "r1") -> dict[str, Any]:
    return {
        "PK": f"TENANT#{tenant}#EMP#{employee}",
        "SK": f"REQ#2027-04-05#{suffix}",
        "request_id": suffix,
        "leave_type": "VACATION",
        "start": "2027-04-05",
        "end": "2027-04-09",
        "hours": 4000,
        "status": "PENDING",
        "approver_id": approver,
        "created_at": "2027-02-26T09:00:00.000+00:00",
    }


class Spy:
    """Wraps the table and records every partition key the runner touches."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.pks: list[str] = []

    def get_item(self, **kw: Any) -> Any:
        self.pks.append(kw["Key"]["PK"])
        return self.inner.get_item(**kw)

    def put_item(self, **kw: Any) -> Any:
        self.pks.append(kw["Item"]["PK"])
        return self.inner.put_item(**kw)

    def delete_item(self, **kw: Any) -> Any:
        self.pks.append(kw["Key"]["PK"])
        return self.inner.delete_item(**kw)

    def query(self, **kw: Any) -> Any:
        condition = kw["KeyConditionExpression"]
        if condition.get_expression()["operator"] == "AND":
            condition = condition.get_expression()["values"][0]
        self.pks.append(condition.get_expression()["values"][1])
        return self.inner.query(**kw)


@pytest.fixture
def topic() -> str:
    sns = boto3.client("sns")
    return str(sns.create_topic(Name="notices")["TopicArn"])


def test_counts_for_a_seeded_fixture_then_rate_limited(table: Any, topic: str) -> None:
    table.put_item(Item=stale_request("acme", "e005", "e004"))
    sns = boto3.client("sns")

    first = run_module.run(table, sns, topic, "acme", NOW)
    assert first == {"tenant_id": "acme", "checked": ACME_EMPLOYEES, "sent": 1, "rate_limited": 0}
    assert [a["tool"] for a in audit_items(table)] == ["nudge"]

    again = run_module.run(table, sns, topic, "acme", NOW)
    assert again == {"tenant_id": "acme", "checked": ACME_EMPLOYEES, "sent": 0, "rate_limited": 1}
    assert len(audit_items(table)) == 1


def test_a_bad_item_is_skipped_not_fatal(table: Any, topic: str) -> None:
    table.put_item(Item=stale_request("acme", "e005", "e004"))
    broken = stale_request("acme", "e006", "e004", "r2")
    broken["start"] = "not-a-date"
    table.put_item(Item=broken)

    result = run_module.run(table, boto3.client("sns"), topic, "acme", NOW)

    assert result == {"tenant_id": "acme", "checked": ACME_EMPLOYEES, "sent": 1, "rate_limited": 0}


def test_an_employee_with_a_non_text_manager_is_skipped(table: Any, topic: str) -> None:
    table.put_item(Item={"PK": "TENANT#acme", "SK": "EMP#e900", "manager_id": 5})
    table.put_item(Item=stale_request("acme", "e005", "e004"))

    result = run_module.run(table, boto3.client("sns"), topic, "acme", NOW)

    assert result == {"tenant_id": "acme", "checked": ACME_EMPLOYEES, "sent": 1, "rate_limited": 0}


class Paged:
    """Forces every Query to return one item per page."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.queries = 0
        self.continued = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def query(self, **kw: Any) -> Any:
        self.queries += 1
        self.continued += "ExclusiveStartKey" in kw
        return self.inner.query(Limit=1, **kw)


def test_every_page_of_a_query_is_read(table: Any, topic: str) -> None:
    table.put_item(Item=stale_request("acme", "e005", "e004"))
    paged = Paged(table)

    result = run_module.run(paged, boto3.client("sns"), topic, "acme", NOW)

    assert paged.continued > 0
    assert result == {"tenant_id": "acme", "checked": ACME_EMPLOYEES, "sent": 1, "rate_limited": 0}


def test_handler_touches_only_the_events_tenant(
    table: Any, topic: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_table(table, load_seed("globex"))
    table.put_item(Item=stale_request("globex", "e005", "e004"))
    table.put_item(Item=stale_request("acme", "e005", "e004"))
    spy = Spy(table)
    seen: list[tuple[str, str, str]] = []

    def fake_tenant_table(identity: Any, name: str, *, tool: str = "tool") -> Any:
        seen.append((identity.tenant_id, identity.employee_id, tool))
        return spy

    monkeypatch.setattr(run_module, "tenant_table", fake_tenant_table)
    monkeypatch.setattr(run_module, "utc_now", lambda: NOW)
    monkeypatch.setenv("TOPIC_ARN", topic)

    result = run_module.handler({"tenant_id": "acme"}, None)

    assert result == {"tenant_id": "acme", "checked": ACME_EMPLOYEES, "sent": 1, "rate_limited": 0}
    assert seen == [("acme", "workflow", "nudges")]
    assert spy.pks
    assert all(pk == "TENANT#acme" or pk.startswith("TENANT#acme#") for pk in spy.pks)
    assert items_with_prefix(table, "TENANT#globex#NUDGE#") == []
    assert items_with_prefix(table, "TENANT#globex#AUDIT#") == []


@pytest.mark.parametrize(
    "event",
    [{}, {"tenant_id": ""}, {"tenant_id": 7}, {"tenant_id": "acme#x"}, {"tenant_id": "A"}],
)
def test_bad_tenant_id_is_rejected_before_any_access(
    event: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_: Any, **__: Any) -> Any:
        raise AssertionError("tenant_table must not be called")

    monkeypatch.setattr(run_module, "tenant_table", forbidden)

    with pytest.raises(ValueError):
        run_module.handler(event, None)


def test_message_carries_the_tenant_and_no_other_names(table: Any, topic: str) -> None:
    table.put_item(Item=stale_request("acme", "e005", "e004"))
    sns = boto3.client("sns")
    sqs = boto3.client("sqs")
    url = sqs.create_queue(QueueName="q")["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"][
        "QueueArn"
    ]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=arn)

    run_module.run(table, sns, topic, "acme", NOW)

    (msg,) = sqs.receive_message(QueueUrl=url)["Messages"]
    envelope = json.loads(msg["Body"])
    assert envelope["MessageAttributes"]["recipient_id"]["Value"] == "e004"
    assert envelope["MessageAttributes"]["topic"]["Value"] == "APPROVAL_WAITING"
