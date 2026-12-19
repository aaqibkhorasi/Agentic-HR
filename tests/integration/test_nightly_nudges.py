"""The nightly nudges on the deployed dev stack, end to end.

The test builds its own fixture people in Acme (a manager and three reports with unique ids),
so it does not depend on the seed people, who may already have a nudge claimed this week:
two reports with APPROVED leave on the same business day, one PENDING request waiting on the
manager for more than 24 hours, and one report with vacation hours above the carryover cap.
It invokes the deployed runner for acme, checks the NUDGE claim items and the audit records
by exact value, invokes it again to see the rate limit, checks nothing exists for the fixture
ids under globex, then runs the state machine once for acme and globex. Fixture items and
NUDGE claims are deleted afterwards; audit records are kept, as in the other tests.
Needs the applied workflows module (PTO_EXPIRING is only active within 30 days of 31 December).
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key

from rules.nudges import (
    APPROVAL_WAITING,
    COVERAGE,
    EXPIRY_WINDOW_DAYS,
    PTO_EXPIRING,
    Balance,
    Employee,
    find_nudges,
)
from rules.nudges import LeaveRequest as NudgeRequest
from rules.policy import policy_from_dict
from workflows.nudges.send import iso_week

pytestmark = pytest.mark.integration

TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
FUNCTION = os.environ.get("AGENTIC_HR_NUDGE_FUNCTION", "")
MACHINE_ARN = os.environ.get("AGENTIC_HR_NUDGE_MACHINE_ARN", "")
TENANT = "acme"
OTHER_TENANT = "globex"


@pytest.fixture(autouse=True)
def _require_nudge_stack() -> None:
    if not (TABLE_NAME and FUNCTION and MACHINE_ARN):
        pytest.skip("needs the applied workflows module (nudge function and state machine)")


def _region() -> str:
    return MACHINE_ARN.split(":")[3]


def _table() -> Any:
    return boto3.resource("dynamodb", region_name=_region()).Table(TABLE_NAME)


def _query_all(**kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        page = _table().query(ConsistentRead=True, **kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _invoke(tenant: str) -> dict[str, Any]:
    client = boto3.client("lambda", region_name=_region())
    response = client.invoke(FunctionName=FUNCTION, Payload=json.dumps({"tenant_id": tenant}))
    body = json.loads(response["Payload"].read())
    assert "FunctionError" not in response, body
    return dict(body)


def _nudge_items(tenant: str, person: str) -> list[dict[str, Any]]:
    return _query_all(KeyConditionExpression=Key("PK").eq(f"TENANT#{tenant}#NUDGE#{person}"))


def _audit_records(tenant: str, people: set[str]) -> list[dict[str, Any]]:
    today = datetime.now(UTC).date()
    found: list[dict[str, Any]] = []
    for day in (today - timedelta(days=1), today, today + timedelta(days=1)):
        found += _query_all(
            KeyConditionExpression=Key("PK").eq(f"TENANT#{tenant}#AUDIT#{day.isoformat()}")
        )
    return [
        r
        for r in found
        if r.get("tool") == "nudge" and r.get("inputs", {}).get("recipient_id") in people
    ]


class Fixture:
    def __init__(self) -> None:
        tag = uuid.uuid4().hex[:8]
        self.manager = f"nudgetest-m-{tag}"
        self.report_a = f"nudgetest-a-{tag}"
        self.report_b = f"nudgetest-b-{tag}"
        self.report_c = f"nudgetest-c-{tag}"
        self.people = {self.manager, self.report_a, self.report_b, self.report_c}
        self.keys: list[dict[str, str]] = []

    def put(self, item: dict[str, Any]) -> None:
        _table().put_item(Item=item)
        self.keys.append({"PK": item["PK"], "SK": item["SK"]})


def _meta() -> dict[str, Any]:
    return dict(_table().get_item(Key={"PK": f"TENANT#{TENANT}", "SK": "META"})["Item"])


def _leave_day(holidays: set[str]) -> date:
    day = datetime.now(UTC).date() + timedelta(days=3)
    while day.weekday() >= 5 or day.isoformat() in holidays:
        day += timedelta(days=1)
    return day


def _request(
    fx: Fixture, who: str, approver: str, day: date, status: str, created: datetime, hours: int
) -> dict[str, Any]:
    return {
        "PK": f"TENANT#{TENANT}#EMP#{who}",
        "SK": f"REQ#{day.isoformat()}#nudgetest-{uuid.uuid4().hex[:8]}",
        "approver_id": approver,
        "start": day.isoformat(),
        "end": day.isoformat(),
        "status": status,
        "created_at": created.isoformat(),
        "hours": hours,
        "leave_type": "VACATION",
    }


def _balance(who: str, available: int) -> dict[str, Any]:
    return {
        "PK": f"TENANT#{TENANT}#EMP#{who}",
        "SK": "BAL#VACATION",
        "leave_type": "VACATION",
        "hours_available": available,
        "hours_pending": 0,
        "accrual_rate": 0,
        "version": 1,
    }


@contextmanager
def fixture_people() -> Iterator[tuple[Fixture, dict[str, Any], int]]:
    fx = Fixture()
    meta = _meta()
    policy = meta["policy"]
    holidays = set(policy.get("holidays", []))
    now = datetime.now(UTC)
    day = _leave_day(holidays)
    cap = int(policy["carryover_cap_days"]) * int(policy["hours_per_day"]) * 100
    over = 2000  # 20 hours above the cap
    try:
        base = {"role": "employee", "department": "Nudgetest", "title": "Fixture"}
        fx.put({"PK": f"TENANT#{TENANT}", "SK": f"EMP#{fx.manager}", **base, "role": "manager"})
        for who in (fx.report_a, fx.report_b, fx.report_c):
            fx.put({"PK": f"TENANT#{TENANT}", "SK": f"EMP#{who}", **base, "manager_id": fx.manager})
        # Two reports off on the same business day: the manager gets COVERAGE.
        fx.put(_request(fx, fx.report_a, fx.manager, day, "APPROVED", now - timedelta(days=5), 800))
        fx.put(_request(fx, fx.report_b, fx.manager, day, "APPROVED", now - timedelta(days=5), 800))
        # A PENDING request on the manager for 3 days: APPROVAL_WAITING, far from the window.
        far = day + timedelta(days=60)
        fx.put(_request(fx, fx.report_c, fx.manager, far, "PENDING", now - timedelta(days=3), 800))
        # Balances: only report c is above the cap.
        fx.put(_balance(fx.report_a, 1000))
        fx.put(_balance(fx.report_b, 1000))
        fx.put(_balance(fx.report_c, cap + over))
        yield fx, meta, over
    finally:
        for key in fx.keys:
            _table().delete_item(Key=key)
        for who in fx.people:
            for item in _nudge_items(TENANT, who):
                _table().delete_item(Key={"PK": item["PK"], "SK": item["SK"]})


def _wait_execution(arn: str) -> dict[str, Any]:
    sfn = boto3.client("stepfunctions", region_name=_region())
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        described = sfn.describe_execution(executionArn=arn)
        if described["status"] != "RUNNING":
            return dict(described)
        time.sleep(3)
    raise AssertionError("the nightly nudge execution did not finish in 5 minutes")


def test_nudges_are_sent_once_per_week_and_only_for_the_tenant() -> None:
    with fixture_people() as (fx, meta, over):
        now = datetime.now(UTC)
        week = iso_week(now)
        # PTO_EXPIRING fires only within 30 days of 31 December; outside that window the
        # fixture employee must get nothing.
        expiring = (date(now.year, 12, 31) - now.date()).days <= EXPIRY_WINDOW_DAYS
        wanted = {(fx.manager, COVERAGE), (fx.manager, APPROVAL_WAITING)}
        if expiring:
            wanted.add((fx.report_c, PTO_EXPIRING))

        # The expected facts, from the pure checks over the fixture data (sanity check of the
        # fixture: the hours must be exactly the 20 above the cap).
        policy = policy_from_dict(meta["policy"])
        expected = find_nudges(
            datetime.now(UTC),
            policy,
            [Employee(fx.manager, None)]
            + [Employee(w, fx.manager) for w in (fx.report_a, fx.report_b, fx.report_c)],
            [
                NudgeRequest(
                    r["PK"].rsplit("#", 1)[1],
                    r["approver_id"],
                    date.fromisoformat(r["start"]),
                    date.fromisoformat(r["end"]),
                    r["status"],
                    r["created_at"],
                    int(r["hours"]),
                )
                for r in _requests(fx)
            ],
            [Balance(fx.report_c, "VACATION", int(_bal(fx.report_c)), 0)],
        )
        assert {(n.recipient_id, n.topic) for n in expected} == wanted
        if expiring:
            lost = next(n for n in expected if n.topic == PTO_EXPIRING)
            assert lost.facts["hours_lost"] == "20.00"
        assert over == 2000

        first = _invoke(TENANT)
        assert first["tenant_id"] == TENANT
        assert first["sent"] >= len(wanted), first

        manager_sks = {i["SK"] for i in _nudge_items(TENANT, fx.manager)}
        assert manager_sks == {
            f"TOPIC#{COVERAGE}#WEEK#{week}",
            f"TOPIC#{APPROVAL_WAITING}#WEEK#{week}",
        }
        assert {i["SK"] for i in _nudge_items(TENANT, fx.report_c)} == (
            {f"TOPIC#{PTO_EXPIRING}#WEEK#{week}"} if expiring else set()
        )
        for quiet in (fx.report_a, fx.report_b):
            assert _nudge_items(TENANT, quiet) == []

        audits = _audit_records(TENANT, fx.people)
        pairs = sorted((a["inputs"]["recipient_id"], a["inputs"]["topic"]) for a in audits)
        assert pairs == sorted(wanted)
        for audit in audits:
            assert audit["result"] == {"status": "sent", "week": week}
            assert (audit["actor_id"], audit["role"]) == ("workflow", "system")

        claims_before = {i["SK"]: i for p in fx.people for i in _nudge_items(TENANT, p)}
        audit_ids_before = {a["SK"] for a in audits}

        second = _invoke(TENANT)
        assert second["sent"] == 0, second
        assert second["rate_limited"] >= len(wanted), second
        claims_after = {i["SK"]: i for p in fx.people for i in _nudge_items(TENANT, p)}
        assert claims_after == claims_before
        assert {a["SK"] for a in _audit_records(TENANT, fx.people)} == audit_ids_before

        # Nothing for the fixture people under the other tenant.
        for who in fx.people:
            for prefix in ("#EMP", "#NUDGE"):
                items = _query_all(
                    KeyConditionExpression=Key("PK").eq(f"TENANT#{OTHER_TENANT}{prefix}#{who}")
                )
                assert items == [], (prefix, who)
        assert _audit_records(OTHER_TENANT, fx.people) == []
        other = _table().get_item(
            Key={"PK": f"TENANT#{OTHER_TENANT}", "SK": f"EMP#{fx.manager}"}, ConsistentRead=True
        )
        assert "Item" not in other


def _requests(fx: Fixture) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for who in (fx.report_a, fx.report_b, fx.report_c):
        found += _query_all(
            KeyConditionExpression=Key("PK").eq(f"TENANT#{TENANT}#EMP#{who}")
            & Key("SK").begins_with("REQ#")
        )
    return found


def _bal(who: str) -> int:
    item = _table().get_item(
        Key={"PK": f"TENANT#{TENANT}#EMP#{who}", "SK": "BAL#VACATION"}, ConsistentRead=True
    )["Item"]
    return int(item["hours_available"])


def test_state_machine_runs_both_tenants_without_error() -> None:
    sfn = boto3.client("stepfunctions", region_name=_region())
    started = sfn.start_execution(
        stateMachineArn=MACHINE_ARN,
        name=f"nudgetest-{uuid.uuid4().hex[:12]}",
        input=json.dumps({"tenants": [TENANT, OTHER_TENANT]}),
    )
    done = _wait_execution(started["executionArn"])
    assert done["status"] == "SUCCEEDED", done
    results = json.loads(done["output"])
    assert [r["tenant_id"] for r in results] == [TENANT, OTHER_TENANT]
    assert all(r.get("status") != "ERROR" for r in results), results
    assert all({"checked", "sent", "rate_limited"} <= set(r) for r in results), results
