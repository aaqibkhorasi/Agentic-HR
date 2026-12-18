"""Acme and Globex share employee ids (e001..). Both real seeds in one table: every read
tool called as e004 returns only that caller's own tenant."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from moto import mock_aws

from auth.pre_token import Identity
from seed.load import seed_table
from seed.model import load_seed
from tests.unit.request_helpers import submit_confirmed as submit
from tools.get_my_requests.handler import my_requests
from tools.get_pto_balance.handler import balances
from tools.list_pending_approvals.handler import list_pending

NOW = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)
ACME_E004 = Identity("acme", "e004", "manager")  # Sofia Marquez, vacation 104 h
GLOBEX_E004 = Identity("globex", "e004", "hr")  # Henrik Vaux
ACME_LIAM = Identity("acme", "e005", "employee")  # reports to Acme e004
GLOBEX_KWAME = Identity("globex", "e006", "employee")  # reports to Globex e005, not e004


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("TABLE_NAME", "hr-agent")
    with mock_aws():
        created = boto3.resource("dynamodb").create_table(
            TableName="hr-agent",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK", "GSI1PK", "GSI1SK")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "GSI1",
                    "KeySchema": [
                        {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                        {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        seed_table(created, load_seed("acme"))
        seed_table(created, load_seed("globex"))
        yield created


def vacation(result: dict[str, Any]) -> str:
    [row] = [b for b in result["balances"] if b["leave_type"] == "VACATION"]
    return str(row["available_hours"])


def book(who: Identity, start: str, end: str, table: Any) -> dict[str, Any]:
    return submit(who, {"start": start, "end": end, "leave_type": "VACATION"}, table, NOW)


def test_each_e004_sees_only_their_own_balance(table: Any) -> None:
    acme = balances(ACME_E004, table)
    globex = balances(GLOBEX_E004, table)

    for tenant, result in (("acme", acme), ("globex", globex)):
        seeded = next(e for e in load_seed(tenant).employees if e.employee_id == "e004")
        assert vacation(result) == f"{seeded.balances['VACATION'] / 100:.2f}"
    assert vacation(acme) != vacation(globex)


def test_each_e004_sees_only_their_own_requests(table: Any) -> None:
    acme = book(ACME_E004, "2027-04-05", "2027-04-06", table)
    globex = book(GLOBEX_E004, "2027-05-03", "2027-05-05", table)
    assert acme["status"] == globex["status"] == "PENDING"

    acme_rows = my_requests(ACME_E004, table)["requests"]
    globex_rows = my_requests(GLOBEX_E004, table)["requests"]

    assert [r["request_id"] for r in acme_rows] == [acme["request_id"]]
    assert [r["request_id"] for r in globex_rows] == [globex["request_id"]]
    assert acme_rows[0]["start"] == "2027-04-05"
    assert globex_rows[0]["start"] == "2027-05-03"


def test_each_e004_approval_queue_holds_only_their_own_tenants_requests(table: Any) -> None:
    liam = book(ACME_LIAM, "2027-04-05", "2027-04-09", table)
    kwame = book(GLOBEX_KWAME, "2027-04-12", "2027-04-16", table)
    assert liam["status"] == kwame["status"] == "PENDING"

    acme_ids = [r["request_id"] for r in list_pending(ACME_E004, table)["requests"]]
    globex = list_pending(GLOBEX_E004, table)

    assert acme_ids == [liam["request_id"]]
    assert globex["requests"] == []
    assert kwame["request_id"] not in acme_ids
    assert Identity("globex", "e005", "manager") != ACME_E004
    globex_manager = [
        r["request_id"]
        for r in list_pending(Identity("globex", "e005", "manager"), table)["requests"]
    ]
    assert globex_manager == [kwame["request_id"]]
