"""Seed loader against moto: writes, reruns, reset scope and Cognito users."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

from seed.load import main, seed_table, seed_users, write_budget
from seed.model import SeedData, SeedError, build_items, load_seed

PASSWORD = "Demo-password-1234"
SOFIA = "sofia.marquez@acme.example"
REGION = "us-east-1"


@pytest.fixture(scope="module")
def acme() -> SeedData:
    return load_seed("acme")


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield


@pytest.fixture
def table(aws: None) -> Any:
    ddb = boto3.resource("dynamodb")
    return ddb.create_table(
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


@pytest.fixture
def cognito(aws: None) -> Any:
    return boto3.client("cognito-idp")


@pytest.fixture
def pool_id(cognito: Any) -> str:
    pool = cognito.create_user_pool(
        PoolName="test",
        UsernameAttributes=["email"],
        Schema=[
            {"Name": "tenant_id", "AttributeDataType": "String", "Mutable": False},
            {"Name": "employee_id", "AttributeDataType": "String", "Mutable": False},
            {"Name": "role", "AttributeDataType": "String", "Mutable": True},
        ],
    )
    return str(pool["UserPool"]["Id"])


def all_items(table: Any) -> list[dict[str, Any]]:
    return list(table.scan()["Items"])


def user_attributes(cognito: Any, pool_id: str, email: str) -> dict[str, str]:
    user = cognito.admin_get_user(UserPoolId=pool_id, Username=email)
    return {a["Name"]: a["Value"] for a in user["UserAttributes"]}


# --- table -----------------------------------------------------------------


def test_seed_writes_every_item(table: Any, acme: SeedData) -> None:
    result = seed_table(table, acme)

    expected = build_items(acme)
    assert result.written == len(expected)
    assert result.unchanged == 0
    assert {(i["PK"], i["SK"]) for i in all_items(table)} == {(i["PK"], i["SK"]) for i in expected}


def test_rerun_changes_nothing(table: Any, acme: SeedData) -> None:
    seed_table(table, acme)
    before = all_items(table)

    result = seed_table(table, acme)

    assert result.written == 0
    assert result.unchanged == len(before)
    assert all_items(table) == before


def test_seed_writes_team_events_on_the_tenant_record(table: Any, acme: SeedData) -> None:
    seed_table(table, acme)

    meta = table.get_item(Key={"PK": "TENANT#acme", "SK": "META"})["Item"]

    assert [e["name"] for e in meta["team_events"]] == [
        "Platform release freeze",
        "Quarter-end close",
        "Platform release freeze",
        "Quarter-end close",
    ]
    assert meta["team_events"][0]["departments"] == ["Engineering"]


def test_rerun_drops_team_events_removed_from_the_seed(table: Any, acme: SeedData) -> None:
    import dataclasses

    seed_table(table, acme)
    bare = dataclasses.replace(acme, tenant=dataclasses.replace(acme.tenant, team_events=()))

    result = seed_table(table, bare)

    assert result.written == 1
    meta = table.get_item(Key={"PK": "TENANT#acme", "SK": "META"})["Item"]
    assert "team_events" not in meta


def test_rerun_keeps_a_changed_balance(table: Any, acme: SeedData) -> None:
    seed_table(table, acme)
    key = {"PK": "TENANT#acme#EMP#e005", "SK": "BAL#VACATION"}
    table.update_item(
        Key=key,
        UpdateExpression="SET hours_available = :h",
        ExpressionAttributeValues={":h": 1},
    )

    result = seed_table(table, acme)

    assert result.written == 0
    assert table.get_item(Key=key)["Item"]["hours_available"] == 1


def test_rerun_still_updates_an_employee_profile(table: Any, acme: SeedData) -> None:
    seed_table(table, acme)
    key = {"PK": "TENANT#acme", "SK": "EMP#e005"}
    table.update_item(
        Key=key, UpdateExpression="SET title = :t", ExpressionAttributeValues={":t": "x"}
    )

    result = seed_table(table, acme)

    assert result.written == 1
    assert table.get_item(Key=key)["Item"]["title"] != "x"


def test_reset_clears_only_this_tenant(table: Any, acme: SeedData) -> None:
    seed_table(table, acme)
    extra = {"PK": "TENANT#acme#EMP#e005", "SK": "REQ#2027-01-10#r_1"}
    other_tenant = {"PK": "TENANT#globex", "SK": "META"}
    similar_tenant = {"PK": "TENANT#acme2", "SK": "META"}
    similar_employee = {"PK": "TENANT#acme2#EMP#e005", "SK": "BAL#VACATION"}
    for item in (extra, other_tenant, similar_tenant, similar_employee):
        table.put_item(Item=item)

    result = seed_table(table, acme, reset=True)

    assert result.deleted == len(build_items(acme)) + 1
    assert "Item" not in table.get_item(Key=extra)
    for item in (other_tenant, similar_tenant, similar_employee):
        assert "Item" in table.get_item(Key=item)
    assert len(table.query(KeyConditionExpression=Key("PK").eq("TENANT#acme"))["Items"]) == 21


def test_reset_keeps_ingested_document_records(table: Any, acme: SeedData) -> None:
    # The DOC# record belongs to ingest: it tracks which vectors exist.
    doc_record = {"PK": "TENANT#acme", "SK": "DOC#handbook", "chunk_count": 36}
    table.put_item(Item=doc_record)
    seed_table(table, acme)

    result = seed_table(table, acme, reset=True)

    assert result.deleted == len(build_items(acme))
    assert table.get_item(Key={"PK": "TENANT#acme", "SK": "DOC#handbook"})["Item"] == doc_record


# --- Cognito users ---------------------------------------------------------


def test_seed_users_creates_everyone(cognito: Any, pool_id: str, acme: SeedData) -> None:
    result = seed_users(cognito, pool_id, acme, PASSWORD)

    assert (result.created, result.existing) == (20, 0)
    attrs = user_attributes(cognito, pool_id, SOFIA)
    assert attrs["custom:tenant_id"] == "acme"
    assert attrs["custom:employee_id"] == "e004"
    assert attrs["custom:role"] == "manager"
    assert attrs["email_verified"] == "true"
    assert attrs["name"] == "Sofia Marquez"


def test_seed_users_rerun_updates_role(cognito: Any, pool_id: str, acme: SeedData) -> None:
    seed_users(cognito, pool_id, acme, PASSWORD)
    cognito.admin_update_user_attributes(
        UserPoolId=pool_id,
        Username="sofia.marquez@acme.example",
        UserAttributes=[{"Name": "custom:role", "Value": "employee"}],
    )

    result = seed_users(cognito, pool_id, acme, PASSWORD)

    assert (result.created, result.existing) == (0, 20)
    assert user_attributes(cognito, pool_id, SOFIA)["custom:role"] == "manager"


def test_seed_users_refuses_identity_mismatch(cognito: Any, pool_id: str, acme: SeedData) -> None:
    cognito.admin_create_user(
        UserPoolId=pool_id,
        Username="sofia.marquez@acme.example",
        UserAttributes=[
            {"Name": "email", "Value": "sofia.marquez@acme.example"},
            {"Name": "custom:tenant_id", "Value": "globex"},
            {"Name": "custom:employee_id", "Value": "e004"},
            {"Name": "custom:role", "Value": "manager"},
        ],
        MessageAction="SUPPRESS",
    )

    with pytest.raises(SeedError, match="user already exists with a different tenant_id"):
        seed_users(cognito, pool_id, acme, PASSWORD)


# --- command line ----------------------------------------------------------


def run(*args: str) -> int:
    return main(["acme", "--table", "hr-agent", *args])


def test_main_seeds_table_and_users(
    table: Any,
    cognito: Any,
    pool_id: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENTIC_HR_DEMO_PASSWORD", PASSWORD)

    assert run("--users", "--user-pool-id", pool_id) == 0

    out = capsys.readouterr().out
    assert "acme: 81 items written, 0 unchanged" in out
    assert "20 users created, 0 already existed" in out
    assert PASSWORD not in out
    assert len(all_items(table)) == 82  # the 81 seed items and the BUDGET item


def test_main_without_password_writes_nothing(
    table: Any, pool_id: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENTIC_HR_DEMO_PASSWORD", raising=False)

    assert run("--users", "--user-pool-id", pool_id) == 2

    assert "AGENTIC_HR_DEMO_PASSWORD" in capsys.readouterr().err
    assert all_items(table) == []


def test_main_rejects_short_password(
    table: Any, pool_id: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENTIC_HR_DEMO_PASSWORD", "short")

    assert run("--users", "--user-pool-id", pool_id) == 2

    err = capsys.readouterr().err
    assert "at least 12 characters" in err
    assert "short" not in err.replace("at least", "")
    assert all_items(table) == []


def test_main_users_needs_pool_id(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTIC_HR_DEMO_PASSWORD", PASSWORD)
    monkeypatch.delenv("AGENTIC_HR_USER_POOL_ID", raising=False)

    assert run("--users") == 2
    assert all_items(table) == []


def test_main_needs_table(aws: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTIC_HR_TABLE_NAME", raising=False)
    assert main(["acme"]) == 2


def test_main_rejects_unknown_tenant(table: Any) -> None:
    assert main(["../acme", "--table", "hr-agent"]) == 2


def test_reseed_keeps_onboarding_state(table: Any, acme: SeedData) -> None:
    seed_table(table, acme)
    key = {"PK": "TENANT#acme", "SK": "META"}
    table.update_item(
        Key=key,
        UpdateExpression="SET #s = :s, onboarded_at = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "ACTIVE", ":t": "2026-01-01T00:00:00Z"},
    )

    result = seed_table(table, acme)
    assert result.written == 0

    table.update_item(
        Key=key,
        UpdateExpression="SET #n = :n",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={":n": "Changed"},
    )
    result = seed_table(table, acme)
    assert result.written == 1
    item = table.get_item(Key=key)["Item"]
    assert item["status"] == "ACTIVE"
    assert item["onboarded_at"] == "2026-01-01T00:00:00Z"
    assert item["name"] == acme.tenant.name


def budget_item(table: Any, tenant: str = "acme") -> dict[str, Any]:
    key = {"PK": f"TENANT#{tenant}", "SK": "BUDGET"}
    return table.get_item(Key=key).get("Item", {})


def test_main_writes_the_budget_item(table: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run() == 0

    item = budget_item(table)
    assert item["daily_tokens"] == 200000
    assert item["updated_at"].endswith("Z")
    assert "budget 200000 tokens a day (written)" in capsys.readouterr().out


def test_main_rerun_leaves_the_budget_alone_and_fixes_a_different_one(table: Any) -> None:
    run()
    first = budget_item(table)["updated_at"]
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": "BUDGET"},
        UpdateExpression="SET updated_at = :u",
        ExpressionAttributeValues={":u": "2020-01-01T00:00:00Z"},
    )
    run()
    assert budget_item(table)["updated_at"] == "2020-01-01T00:00:00Z"  # unchanged, not rewritten
    assert first

    table.put_item(Item={"PK": "TENANT#acme", "SK": "BUDGET", "daily_tokens": 5})
    run()
    assert budget_item(table)["daily_tokens"] == 200000


def test_write_budget_returns_whether_it_wrote(table: Any) -> None:
    assert write_budget(table, "acme", 10, "t1") == 1
    assert write_budget(table, "acme", 10, "t2") == 0
    assert write_budget(table, "acme", 11, "t3") == 1
    assert budget_item(table) == {
        "PK": "TENANT#acme",
        "SK": "BUDGET",
        "daily_tokens": 11,
        "updated_at": "t3",
    }
