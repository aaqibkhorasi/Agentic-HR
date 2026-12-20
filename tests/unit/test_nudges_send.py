"""send_nudge: one nudge per person per topic per ISO week, claimed before publish."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from rules.nudges import Nudge
from tests.unit.request_helpers import audit_items, items_with_prefix, table
from workflows.nudges.send import iso_week, send_nudge

__all__ = ["table"]

NOW = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)  # Monday of 2026-W52
NUDGE = Nudge("e004", "APPROVAL_WAITING", "HR agent: 2 requests wait.", {"waiting": 2})


@pytest.fixture
def topic() -> Any:
    sns = boto3.client("sns")
    sqs = boto3.client("sqs")
    arn = sns.create_topic(Name="notices")["TopicArn"]
    url = sqs.create_queue(QueueName="notices-q")["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"][
        "QueueArn"
    ]
    sns.subscribe(TopicArn=arn, Protocol="sqs", Endpoint=queue_arn)
    return sns, sqs, arn, url


def received(sqs: Any, url: str) -> list[dict[str, Any]]:
    out = []
    for m in sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", []):
        envelope = json.loads(m["Body"])
        out.append(
            {
                "attributes": {k: v["Value"] for k, v in envelope["MessageAttributes"].items()},
                "body": json.loads(envelope["Message"]),
            }
        )
    return out


def claims(table: Any) -> list[dict[str, Any]]:
    return items_with_prefix(table, "TENANT#acme#NUDGE#")


def test_iso_week_label() -> None:
    assert iso_week(NOW) == "2026-W52"
    assert iso_week(datetime(2027, 1, 1, tzinfo=UTC)) == "2026-W53"
    assert iso_week(datetime(2027, 3, 1, tzinfo=UTC)) == "2027-W09"


def test_first_nudge_is_sent_and_audited(table: Any, topic: Any) -> None:
    sns, sqs, arn, url = topic

    assert send_nudge(table, sns, arn, "acme", NUDGE, NOW) == "sent"

    sent = received(sqs, url)
    assert sent == [
        {
            "attributes": {
                "kind": "NUDGE",
                "tenant_id": "acme",
                "recipient_id": "e004",
                "topic": "APPROVAL_WAITING",
            },
            "body": {"text": "HR agent: 2 requests wait.", "facts": {"waiting": 2}},
        }
    ]
    audits = audit_items(table)
    assert len(audits) == 1
    assert audits[0]["actor_id"] == "workflow"
    assert audits[0]["role"] == "system"
    assert audits[0]["tool"] == "nudge"
    assert audits[0]["expires_at"] == int((NOW + timedelta(days=730)).timestamp())
    assert audits[0]["inputs"] == {"topic": "APPROVAL_WAITING", "recipient_id": "e004"}
    assert "HR agent" not in json.dumps(audits[0], default=str)
    assert "waiting" not in json.dumps(audits[0], default=str).replace("APPROVAL_WAITING", "")


def test_claim_key_and_expiry_are_exact(table: Any, topic: Any) -> None:
    sns, _, arn, _ = topic
    send_nudge(table, sns, arn, "acme", NUDGE, NOW)

    (claim,) = claims(table)
    assert claim["PK"] == "TENANT#acme#NUDGE#e004"
    assert claim["SK"] == "TOPIC#APPROVAL_WAITING#WEEK#2026-W52"
    assert int(claim["expires_at"]) == int(NOW.timestamp()) + 21 * 86400


def test_second_nudge_in_the_same_week_is_rate_limited(table: Any, topic: Any) -> None:
    sns, sqs, arn, url = topic
    send_nudge(table, sns, arn, "acme", NUDGE, NOW)
    received(sqs, url)

    later = datetime(2026, 12, 25, 2, 0, tzinfo=UTC)  # Friday, same week
    assert send_nudge(table, sns, arn, "acme", NUDGE, later) == "rate_limited"

    assert received(sqs, url) == []
    assert len(audit_items(table)) == 1
    assert len(claims(table)) == 1


def test_another_topic_or_recipient_is_not_limited(table: Any, topic: Any) -> None:
    sns, _, arn, _ = topic
    send_nudge(table, sns, arn, "acme", NUDGE, NOW)

    assert send_nudge(table, sns, arn, "acme", Nudge("e004", "COVERAGE", "t", {}), NOW) == "sent"
    other = Nudge("e005", "APPROVAL_WAITING", "t", {})
    assert send_nudge(table, sns, arn, "acme", other, NOW) == "sent"


def test_next_week_is_sent_again(table: Any, topic: Any) -> None:
    sns, sqs, arn, url = topic
    send_nudge(table, sns, arn, "acme", NUDGE, NOW)
    received(sqs, url)

    next_week = datetime(2026, 12, 28, 2, 0, tzinfo=UTC)
    assert send_nudge(table, sns, arn, "acme", NUDGE, next_week) == "sent"

    assert len(received(sqs, url)) == 1
    assert len(audit_items(table)) == 2
    assert sorted(c["SK"] for c in claims(table)) == [
        "TOPIC#APPROVAL_WAITING#WEEK#2026-W52",
        "TOPIC#APPROVAL_WAITING#WEEK#2026-W53",
    ]


def test_publish_failure_deletes_the_claim_and_raises(table: Any, topic: Any) -> None:
    sns, sqs, arn, url = topic

    with pytest.raises(ClientError):
        send_nudge(table, sns, "arn:aws:sns:us-east-1:123456789012:missing", "acme", NUDGE, NOW)

    assert claims(table) == []
    assert audit_items(table) == []
    # A later run can send it.
    assert send_nudge(table, sns, arn, "acme", NUDGE, NOW) == "sent"


def test_a_claim_failure_other_than_the_condition_is_raised(table: Any, topic: Any) -> None:
    sns, _, arn, _ = topic

    class Broken:
        def put_item(self, **_: Any) -> None:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "Put")

    with pytest.raises(ClientError):
        send_nudge(Broken(), sns, arn, "acme", NUDGE, NOW)


def test_audit_failure_after_publish_keeps_the_claim_and_logs(
    table: Any, topic: Any, caplog: pytest.LogCaptureFixture
) -> None:
    sns, sqs, arn, url = topic

    class AuditFails:
        def __init__(self) -> None:
            self.puts = 0

        def put_item(self, **kw: Any) -> Any:
            self.puts += 1
            if self.puts == 2:
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "PutItem")
            return table.put_item(**kw)

    with caplog.at_level("INFO"), pytest.raises(ClientError):
        send_nudge(AuditFails(), sns, arn, "acme", NUDGE, NOW)

    assert len(received(sqs, url)) == 1
    assert len(claims(table)) == 1
    assert audit_items(table) == []
    logged = [json.loads(r.message) for r in caplog.records if "nudge_audit_failed" in r.message]
    assert logged == [
        {
            "event": "nudge_audit_failed",
            "tenant_id": "acme",
            "topic": "APPROVAL_WAITING",
            "recipient_id": "e004",
        }
    ]
