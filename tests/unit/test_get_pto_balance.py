"""get_pto_balance: the caller's own balances only, as exact decimal strings."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from auth.pre_token import Identity, InvalidIdentityError
from seed.load import seed_table
from seed.model import load_seed
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.get_pto_balance.handler import balances, handler, hours

SOFIA = Identity("acme", "e004", "manager")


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
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        seed_table(created, load_seed("acme"))
        # Same employee id in a tenant whose id starts with "acme", and in another tenant.
        for pk in ("TENANT#acme2#EMP#e004", "TENANT#globex#EMP#e004"):
            created.put_item(
                Item={
                    "PK": pk,
                    "SK": "BAL#VACATION",
                    "leave_type": "VACATION",
                    "hours_available": 99900,
                    "hours_pending": 0,
                    "accrual_rate": 1,
                    "version": 1,
                }
            )
        yield created


def test_returns_only_the_callers_balances(table: Any) -> None:
    result = balances(SOFIA, table)

    assert result == {
        "balances": [
            {
                "leave_type": "PERSONAL",
                "available_hours": "8.00",
                "pending_hours": "0.00",
                "accrual_hours_per_year": "16.00",
            },
            {
                "leave_type": "SICK",
                "available_hours": "72.00",
                "pending_hours": "0.00",
                "accrual_hours_per_year": "80.00",
            },
            {
                "leave_type": "VACATION",
                "available_hours": "104.00",
                "pending_hours": "0.00",
                "accrual_hours_per_year": "200.00",
            },
        ]
    }


def test_unknown_employee_gets_a_message(table: Any) -> None:
    result = balances(Identity("acme", "e999", "employee"), table)

    assert result == {"balances": [], "message": "No leave balances found. Please contact HR."}


@pytest.mark.parametrize(
    ("value", "text"),
    [(0, "0.00"), (5, "0.05"), (10400, "104.00"), (1234, "12.34"), (-150, "-1.50")],
)
def test_hours_are_exact(value: int, text: str) -> None:
    assert hours(value) == text


def test_handler_uses_header_identity_and_ignores_arguments(table: Any) -> None:
    forged_args = {"tenant_id": "globex", "employee_id": "e005"}

    result = handler(forged_args, tool_context(SOFIA_HEADERS))

    vacation = [b for b in result["balances"] if b["leave_type"] == "VACATION"]
    assert vacation[0]["available_hours"] == "104.00"


def test_handler_refuses_without_identity_headers(table: Any) -> None:
    with pytest.raises(InvalidIdentityError):
        handler({}, tool_context(None))
