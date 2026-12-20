"""hold_for_decision: store the task token, send the notice, close tasks that cannot wait."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from tests.unit.request_helpers import LIAM, NOW, audit_items, requests_of, table
from tests.unit.request_helpers import submit_confirmed as submit
from workflows.approval import hold
from workflows.approval.hold import handler

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}


class FakeSfn:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def send_task_success(self, *, taskToken: str, output: str) -> dict[str, Any]:
        self.calls.append({"token": taskToken, "output": json.loads(output)})
        return {}


@pytest.fixture
def sns_topic(table: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A topic with a queue subscribed (raw delivery off) so tests can read what was sent."""
    sns = boto3.client("sns")
    sqs = boto3.client("sqs")
    arn = sns.create_topic(Name="notices")["TopicArn"]
    url = sqs.create_queue(QueueName="notices-q")["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"][
        "QueueArn"
    ]
    sns.subscribe(TopicArn=arn, Protocol="sqs", Endpoint=queue_arn)
    monkeypatch.setenv("TOPIC_ARN", arn)
    return sns, sqs, arn, url


def messages(sqs: Any, url: str) -> list[dict[str, Any]]:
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


def pending(table: Any) -> dict[str, Any]:
    submit(LIAM, {**WEEK, "note": "Private family matter"}, table, NOW)
    return requests_of(table, LIAM)[0]


def event(
    item: dict[str, Any], stage: str = "MANAGER", token: str = "tok-1", eid: str = "exec-1"
) -> dict[str, Any]:
    return {
        "pk": item["PK"],
        "sk": item["SK"],
        "stage": stage,
        "task_token": token,
        "execution_id": eid,
    }


def stored(table: Any, item: dict[str, Any]) -> dict[str, Any]:
    return dict(
        table.get_item(Key={"PK": item["PK"], "SK": item["SK"]}, ConsistentRead=True)["Item"]
    )


def test_manager_stage_stores_token_and_notifies_the_approver(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    sfn = FakeSfn()

    result = hold.hold(table, sns, sfn, event(item), NOW)

    assert result == {"held": True, "stage": "MANAGER", "request_id": item["request_id"]}
    assert stored(table, item)["task_token"] == "tok-1"
    assert "escalated_at" not in stored(table, item)
    assert sfn.calls == []
    sent = messages(sqs, url)
    assert len(sent) == 1
    assert sent[0]["attributes"] == {
        "kind": "APPROVAL_NEEDED",
        "tenant_id": "acme",
        "recipient_id": "e004",
    }
    body = sent[0]["body"]
    assert body["request_id"] == item["request_id"]
    assert body["hours"] == "40.00"
    assert body["leave_type"] == "VACATION"
    assert body["start"] == "2027-04-05"
    assert body["end"] == "2027-04-09"
    assert body["employee_name"]
    assert "Private family matter" not in json.dumps(body)
    assert "note" not in body
    assert "briefing_lines" not in body
    # One record for the proposal and one for the booking.
    assert [i["tool"] for i in audit_items(table)] == ["submit_pto_request"] * 2


def test_escalated_stage_notifies_top_approver_and_audits(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    top = table.get_item(Key={"PK": "TENANT#acme", "SK": "META"})["Item"]["top_approver_id"]
    before = len(audit_items(table))

    result = hold.hold(table, sns, FakeSfn(), event(item, "ESCALATED", "tok-2"), NOW)

    assert result["held"] is True
    row = stored(table, item)
    assert row["task_token"] == "tok-2"
    assert row["escalated_at"] == NOW.isoformat(timespec="milliseconds")
    assert row["status"] == "PENDING"
    sent = messages(sqs, url)
    assert len(sent) == 1
    assert sent[0]["attributes"]["kind"] == "ESCALATED"
    assert sent[0]["attributes"]["recipient_id"] == top
    new = [i for i in audit_items(table) if i["tool"] == "escalate"]
    assert len(audit_items(table)) == before + 1
    assert len(new) == 1
    assert new[0]["actor_id"] == "workflow"
    assert new[0]["role"] == "system"
    assert new[0]["expires_at"] == int((NOW + timedelta(days=730)).timestamp())
    assert "Private family matter" not in json.dumps(new[0], default=str)


BRIEFING = {
    "facts": {
        "request": {
            "leave_type": "VACATION",
            "start": "2027-04-05",
            "end": "2027-04-09",
            "business_days": 5,
            "hours": "40.00",
        },
        "team_overlap": {"peers_off_max": 2, "days_with_peers_off": 3, "team_size": 4},
        "balance_after": "16.00",
        "notice": {"given": 20, "minimum": 14, "unit": "days"},
        "team_events": ["Offsite"],
    },
    "flags": [{"code": "TEAM_EVENT", "text": "A team event overlaps this request."}],
}


def _store_briefing(table: Any, item: dict[str, Any], briefing: dict[str, Any]) -> None:
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET briefing = :b",
        ExpressionAttributeValues={":b": briefing},
    )


def test_the_notice_carries_the_briefing_lines_when_there_is_a_briefing(
    table: Any, sns_topic: Any
) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    _store_briefing(table, item, {**BRIEFING, "summary": "Two of four teammates are off."})

    hold.hold(table, sns, FakeSfn(), event(item), NOW)

    lines = messages(sqs, url)[0]["body"]["briefing_lines"]
    assert lines == [
        "Team: at most 2 of 4 teammates off on one day; "
        "3 of 5 requested business days have a teammate off.",
        "Balance after this request: 16.00 hours.",
        "Notice: 20 days given; policy minimum is 14 days.",
        "Team events: Offsite.",
        "A team event overlaps this request.",
        "Two of four teammates are off.",
    ]


def test_the_escalation_notice_carries_the_briefing_lines(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    _store_briefing(table, item, BRIEFING)

    hold.hold(table, sns, FakeSfn(), event(item, "ESCALATED", "tok-2"), NOW)

    lines = messages(sqs, url)[0]["body"]["briefing_lines"]
    assert len(lines) == 5 and lines[-1] == "A team event overlaps this request."


def test_a_protected_briefing_is_only_the_label(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    _store_briefing(table, item, {"label": "approve per policy", "summary_status": "protected"})

    hold.hold(table, sns, FakeSfn(), event(item), NOW)

    assert messages(sqs, url)[0]["body"]["briefing_lines"] == ["approve per policy"]


def _cancel(table: Any, item: dict[str, Any]) -> None:
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :c",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":c": "CANCELLED"},
    )


def test_cancelled_request_closes_the_task(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    _cancel(table, item)
    sfn = FakeSfn()

    result = hold.hold(table, sns, sfn, event(item), NOW)

    assert result["held"] is False
    assert sfn.calls == [{"token": "tok-1", "output": {"outcome": "CLOSED", "status": "CANCELLED"}}]
    assert messages(sqs, url) == []
    assert "task_token" not in stored(table, item)


def test_missing_request_closes_the_task(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    sfn = FakeSfn()
    ev = {
        "pk": "TENANT#acme#EMP#e005",
        "sk": "REQ#2027-04-05#r_nope",
        "stage": "MANAGER",
        "task_token": "t",
        "execution_id": "x",
    }

    result = hold.hold(table, sns, sfn, ev, NOW)

    assert result["held"] is False
    assert sfn.calls == [{"token": "t", "output": {"outcome": "CLOSED", "status": "MISSING"}}]
    assert messages(sqs, url) == []


def test_status_change_between_read_and_update_closes_the_task(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    sfn = FakeSfn()

    class Racing:
        """Delegates to the real table but cancels the request just before the update."""

        def __getattr__(self, name: str) -> Any:
            return getattr(table, name)

        def update_item(self, **kwargs: Any) -> Any:
            _cancel(table, item)
            return table.update_item(**kwargs)

    result = hold.hold(Racing(), sns, sfn, event(item), NOW)

    assert result["held"] is False
    assert sfn.calls == [{"token": "tok-1", "output": {"outcome": "CLOSED", "status": "CANCELLED"}}]
    assert messages(sqs, url) == []
    assert "task_token" not in stored(table, item)


def test_other_update_errors_are_raised(table: Any, sns_topic: Any) -> None:
    sns, _, _, _ = sns_topic
    item = pending(table)

    class Broken:
        def __getattr__(self, name: str) -> Any:
            return getattr(table, name)

        def update_item(self, **kwargs: Any) -> Any:
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "UpdateItem")

    with pytest.raises(ClientError):
        hold.hold(Broken(), sns, FakeSfn(), event(item), NOW)


@pytest.mark.parametrize(
    "bad",
    [
        {"sk": "REQ#x", "stage": "MANAGER", "task_token": "t", "execution_id": "x"},
        {"pk": "TENANT#acme#EMP#e005", "stage": "MANAGER", "task_token": "t", "execution_id": "x"},
        {"pk": "TENANT#acme#EMP#e005", "sk": "REQ#x", "task_token": "t", "execution_id": "x"},
        {"pk": "TENANT#acme#EMP#e005", "sk": "REQ#x", "stage": "MANAGER", "execution_id": "x"},
        {"pk": "TENANT#acme#EMP#e005", "sk": "REQ#x", "stage": "MANAGER", "task_token": "t"},
        {
            "pk": "TENANT#acme#EMP#e005",
            "sk": "REQ#x",
            "stage": "MANAGER",
            "task_token": "t",
            "execution_id": 5,
        },
        {
            "pk": "TENANT#acme#EMP#e005",
            "sk": "REQ#x",
            "stage": "LATER",
            "task_token": "t",
            "execution_id": "x",
        },
        {
            "pk": "EMP#e005",
            "sk": "REQ#x",
            "stage": "MANAGER",
            "task_token": "t",
            "execution_id": "x",
        },
        {
            "pk": "TENANT#",
            "sk": "REQ#x",
            "stage": "MANAGER",
            "task_token": "t",
            "execution_id": "x",
        },
    ],
)
def test_bad_input_raises_value_error(table: Any, sns_topic: Any, bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        handler(bad, None)


def test_another_tenants_pk_is_used_only_as_given(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    sfn = FakeSfn()
    ev = {
        "pk": "TENANT#globex#EMP#e005",
        "sk": "REQ#2027-04-05#r_x",
        "stage": "MANAGER",
        "task_token": "t",
        "execution_id": "x",
    }

    result = hold.hold(table, sns, sfn, ev, NOW)

    # Nothing under globex exists, so it is closed as missing; acme's data is never touched.
    assert result["held"] is False
    assert sfn.calls[0]["output"]["status"] == "MISSING"
    assert messages(sqs, url) == []
    assert not [i for i in table.scan()["Items"] if "task_token" in i]


def test_handler_reads_env_and_uses_utc_now(
    table: Any, sns_topic: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sqs, _, url = sns_topic
    item = pending(table)
    monkeypatch.setattr(hold, "utc_now", lambda: NOW)

    assert handler(event(item, "ESCALATED"), None)["held"] is True
    assert len(messages(sqs, url)) == 1
    assert stored(table, item)["escalated_at"] == NOW.isoformat(timespec="milliseconds")


def test_a_second_execution_closes_as_duplicate_and_publishes_nothing(
    table: Any, sns_topic: Any
) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    hold.hold(table, sns, FakeSfn(), event(item), NOW)
    messages(sqs, url)
    sfn = FakeSfn()

    result = hold.hold(table, sns, sfn, event(item, token="tok-2", eid="exec-2"), NOW)

    assert result["held"] is False
    assert sfn.calls == [{"token": "tok-2", "output": {"outcome": "CLOSED", "status": "DUPLICATE"}}]
    assert messages(sqs, url) == []
    row = stored(table, item)
    assert row["task_token"] == "tok-1"
    assert row["execution_id"] == "exec-1"


def test_a_duplicate_that_loses_the_update_race_closes_as_duplicate(
    table: Any, sns_topic: Any
) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    sfn = FakeSfn()

    class Racing:
        """Another execution takes the request just before this update."""

        def __getattr__(self, name: str) -> Any:
            return getattr(table, name)

        def update_item(self, **kwargs: Any) -> Any:
            table.update_item(
                Key={"PK": item["PK"], "SK": item["SK"]},
                UpdateExpression="SET execution_id = :e",
                ExpressionAttributeValues={":e": "exec-1"},
            )
            return table.update_item(**kwargs)

    result = hold.hold(Racing(), sns, sfn, event(item, eid="exec-2"), NOW)

    assert result["held"] is False
    assert sfn.calls[0]["output"] == {"outcome": "CLOSED", "status": "DUPLICATE"}
    assert messages(sqs, url) == []


def test_the_same_execution_at_the_escalated_stage_holds_again(table: Any, sns_topic: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    hold.hold(table, sns, FakeSfn(), event(item), NOW)
    messages(sqs, url)

    result = hold.hold(table, sns, FakeSfn(), event(item, "ESCALATED", "tok-2"), NOW)

    assert result["held"] is True
    row = stored(table, item)
    assert row["task_token"] == "tok-2"
    assert row["execution_id"] == "exec-1"
    assert len(messages(sqs, url)) == 1


@pytest.mark.parametrize("remove_attribute_only", [True, False])
def test_escalation_without_a_top_approver_raises_and_writes_no_token(
    table: Any, sns_topic: Any, remove_attribute_only: bool
) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    if remove_attribute_only:
        table.update_item(
            Key={"PK": "TENANT#acme", "SK": "META"}, UpdateExpression="REMOVE top_approver_id"
        )
    else:
        table.delete_item(Key={"PK": "TENANT#acme", "SK": "META"})

    with pytest.raises(RuntimeError, match="top_approver_id"):
        hold.hold(table, sns, FakeSfn(), event(item, "ESCALATED", "tok-2"), NOW)

    assert "task_token" not in stored(table, item)
    assert messages(sqs, url) == []


@pytest.mark.parametrize("decided", ["APPROVED", "REJECTED"])
def test_a_request_decided_before_the_hold_closes_with_that_outcome(
    table: Any, sns_topic: Any, decided: str
) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :d",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":d": decided},
    )
    sfn = FakeSfn()

    result = hold.hold(table, sns, sfn, event(item), NOW)

    assert result["held"] is False
    assert sfn.calls == [{"token": "tok-1", "output": {"outcome": decided, "status": decided}}]
    assert messages(sqs, url) == []
    assert "task_token" not in stored(table, item)


def _decide_with_owner(table: Any, item: dict[str, Any], decided: str, owner: str | None) -> None:
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :d" + (", execution_id = :e" if owner else ""),
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":d": decided, **({":e": owner} if owner else {})},
    )


@pytest.mark.parametrize("decided", ["APPROVED", "REJECTED"])
def test_a_decided_request_owned_by_another_run_closes_without_a_notice(
    table: Any, sns_topic: Any, decided: str
) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    _decide_with_owner(table, item, decided, "exec-A")
    sfn = FakeSfn()

    hold.hold(table, sns, sfn, event(item, eid="exec-B"), NOW)

    assert sfn.calls == [{"token": "tok-1", "output": {"outcome": "CLOSED", "status": decided}}]
    assert messages(sqs, url) == []


@pytest.mark.parametrize("decided", ["APPROVED", "REJECTED"])
def test_the_owning_run_is_notified_when_its_later_hold_finds_a_decision(
    table: Any, sns_topic: Any, decided: str
) -> None:
    sns, _, _, _ = sns_topic
    item = pending(table)
    _decide_with_owner(table, item, decided, "exec-A")
    sfn = FakeSfn()

    hold.hold(table, sns, sfn, event(item, stage="ESCALATED", eid="exec-A"), NOW)

    assert sfn.calls == [{"token": "tok-1", "output": {"outcome": decided, "status": decided}}]


@pytest.mark.parametrize(
    "bad",
    [
        {"facts": {"request": {"business_days": 5}}, "flags": []},
        {**BRIEFING, "facts": {**BRIEFING["facts"], "team_events": [1]}},
        "not a briefing",
    ],
    ids=["missing-team-overlap", "non-string-event", "string"],
)
def test_a_malformed_briefing_never_stops_the_notice(table: Any, sns_topic: Any, bad: Any) -> None:
    sns, sqs, _, url = sns_topic
    item = pending(table)
    _store_briefing(table, item, bad)

    result = hold.hold(table, sns, FakeSfn(), event(item), NOW)

    assert result["held"] is True
    sent = messages(sqs, url)
    assert len(sent) == 1
    lines = sent[0]["body"].get("briefing_lines")
    if "team_events" in str(bad):
        # stored_lines skips a non-string event instead of failing.
        assert lines is not None and not any("Team events" in line for line in lines)
    else:
        assert lines is None
