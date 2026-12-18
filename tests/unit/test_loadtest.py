"""Load tenant generator, setup idempotency and cleanup, against moto."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from loadtest.clean import clean_items_and_vectors, clean_users
from loadtest.setup import Clients, group_name, setup_all
from loadtest.tenants import (
    DAILY_TOKENS,
    EMPLOYEES_PER_TENANT,
    TENANT_COUNT,
    build_tenant,
    build_tenants,
)
from seed.load import seed_table, write_budget
from seed.model import build_items, load_seed

REGION = "us-east-1"
BUCKET = "load-vectors"
INDEX = "policy"
DIMENSIONS = 1024
PASSWORD = "Load-password-1234"


class FakeEmbedder:
    model_id = "fake-model"

    def embed(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode()).digest()
        return [digest[i % len(digest)] / 255 for i in range(DIMENSIONS)]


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
    return boto3.resource("dynamodb").create_table(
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
def vectors(aws: None) -> Any:
    client = boto3.client("s3vectors")
    client.create_vector_bucket(vectorBucketName=BUCKET)
    client.create_index(
        vectorBucketName=BUCKET,
        indexName=INDEX,
        dataType="float32",
        dimension=DIMENSIONS,
        distanceMetric="cosine",
    )
    return client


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


def run_setup(
    table: Any, vectors: Any, cognito: Any, pool_id: str, count: int = 2, workers: int = 1
) -> Any:
    return setup_all(
        build_tenants(count),
        make_clients=lambda: Clients(table=table, cognito=cognito, vectors=vectors),
        pool_id=pool_id,
        password=PASSWORD,
        bucket=BUCKET,
        index=INDEX,
        embedder=FakeEmbedder(),
        workers=workers,
    )


# --- generator -------------------------------------------------------------


def test_generator_is_deterministic() -> None:
    assert build_tenant(7) == build_tenant(7)
    assert build_tenant(7).employees_json != build_tenant(8).employees_json


def test_generator_shape_and_uniqueness() -> None:
    tenants = build_tenants()
    assert len(tenants) == TENANT_COUNT == 50
    assert [t.tenant_id for t in tenants][:2] == ["load01", "load02"]
    assert tenants[-1].tenant_id == "load50"
    emails: set[str] = set()
    for t in tenants:
        seed = t.seed  # parse_seed validates ids, emails, managers, balances
        assert len(seed.employees) == EMPLOYEES_PER_TENANT
        assert seed.tenant.budget_daily_tokens == DAILY_TOKENS
        assert {e.role for e in seed.employees} == {"hr", "manager", "employee"}
        assert sum(e.role == "hr" for e in seed.employees) == 1
        assert all(e.email.endswith(f"@{t.tenant_id}.example") for e in seed.employees)
        assert all(type(v) is int for e in seed.employees for v in e.balances.values())
        emails.update(e.email for e in seed.employees)
        assert all(i["PK"].startswith(f"TENANT#{t.tenant_id}") for i in build_items(seed))
    assert len(emails) == TENANT_COUNT * EMPLOYEES_PER_TENANT


def test_two_signin_users_per_tenant() -> None:
    for t in build_tenants(5):
        users = t.signin_seed.employees
        assert sorted(e.role for e in users) == ["employee", "manager"]
        assert len({e.employee_id for e in users}) == 2


def test_handbook_names_the_load_tenant() -> None:
    handbook = build_tenant(3).handbook
    assert "Load 03 Corp" in handbook
    assert "Acme" not in handbook
    assert "hr@load03.example" in handbook


# --- setup -----------------------------------------------------------------


def test_setup_writes_everything_and_rerun_writes_nothing(
    table: Any, vectors: Any, cognito: Any, pool_id: str
) -> None:
    first = run_setup(table, vectors, cognito, pool_id)

    assert first.tenants == 2
    assert first.items_written == sum(len(build_items(t.seed)) for t in build_tenants(2))
    assert first.budgets_written == 2
    assert first.users_created == 4
    assert first.vectors_written > 0
    groups = cognito.list_groups(UserPoolId=pool_id)["Groups"]
    assert sorted(g["GroupName"] for g in groups) == [group_name("load01"), group_name("load02")]
    before = table.scan()["Items"]

    second = run_setup(table, vectors, cognito, pool_id)

    assert second.items_written == 0
    assert second.budgets_written == 0
    assert second.vectors_written == 0
    assert second.handbooks_unchanged == 2
    assert second.users_created == 0
    assert second.users_existing == 4
    assert sorted(table.scan()["Items"], key=lambda i: (i["PK"], i["SK"])) == sorted(
        before, key=lambda i: (i["PK"], i["SK"])
    )


def test_setup_with_several_workers_and_a_client_per_thread(
    table: Any, vectors: Any, cognito: Any, pool_id: str
) -> None:
    made: list[Clients] = []

    def make() -> Clients:
        clients = Clients(
            table=boto3.resource("dynamodb").Table("hr-agent"),
            cognito=boto3.client("cognito-idp"),
            vectors=boto3.client("s3vectors"),
        )
        made.append(clients)
        return clients

    result = setup_all(
        build_tenants(4),
        make_clients=make,
        pool_id=pool_id,
        password=PASSWORD,
        bucket=BUCKET,
        index=INDEX,
        embedder=FakeEmbedder(),
        workers=3,
    )

    assert result.tenants == 4
    assert result.users_created == 8
    assert result.items_written == 4 * 401
    assert 1 <= len(made) <= 3  # the pool may reuse one thread; never more than the workers
    assert len({id(c.table) for c in made}) == len(made)


# --- cleanup ---------------------------------------------------------------


def test_clean_removes_only_load_items(
    table: Any, vectors: Any, cognito: Any, pool_id: str
) -> None:
    acme = load_seed("acme")
    seed_table(table, acme)
    write_budget(table, "acme", 1, "t")
    table.put_item(Item={"PK": "TENANT#globex", "SK": "META"})
    lookalikes = ("loader", "load5", "load500", "load60", "load00", "load51")
    for name in lookalikes:  # not generated ids: onboarding may create them
        table.put_item(Item={"PK": f"TENANT#{name}", "SK": "META"})
        table.put_item(Item={"PK": f"TENANT#{name}#EMP#e001", "SK": "BAL#SICK"})
    table.put_item(
        Item={
            "PK": "TENANT#globex",
            "SK": "DOC#handbook",
            "doc_id": "globex/handbook",
            "chunk_count": 1,
        }
    )
    cognito.create_group(UserPoolId=pool_id, GroupName="tenant-acme")
    cognito.admin_create_user(
        UserPoolId=pool_id,
        Username="sofia.marquez@acme.example",
        UserAttributes=[
            {"Name": "custom:tenant_id", "Value": "acme"},
            {"Name": "custom:employee_id", "Value": "e004"},
            {"Name": "custom:role", "Value": "manager"},
        ],
    )
    cognito.admin_add_user_to_group(
        UserPoolId=pool_id, Username="sofia.marquez@acme.example", GroupName="tenant-acme"
    )
    run_setup(table, vectors, cognito, pool_id)
    table.put_item(Item={"PK": "TENANT#load01#EMP#e007", "SK": "REQ#2027-01-10#r_1"})
    table.put_item(Item={"PK": "TENANT#load02#USAGE#2027-01-10", "SK": "TOTAL"})
    survivors = {
        (i["PK"], i["SK"])
        for i in table.scan()["Items"]
        if i["PK"].split("#")[1] not in ("load01", "load02")
    }
    # An unrelated vector that cleanup must keep.
    vectors.put_vectors(
        vectorBucketName=BUCKET,
        indexName=INDEX,
        vectors=[
            {
                "key": "acme/handbook#0000",
                "data": {"float32": [0.1] * DIMENSIONS},
                "metadata": {"tenant_id": "acme"},
            },
            {
                "key": "globex/handbook#0000",
                "data": {"float32": [0.1] * DIMENSIONS},
                "metadata": {"tenant_id": "globex"},
            },
            {  # orphan: no DOC record in the table
                "key": "load09/handbook#0003",
                "data": {"float32": [0.1] * DIMENSIONS},
                "metadata": {"tenant_id": "load09"},
            },
        ],
    )

    items, deleted_vectors = clean_items_and_vectors(table, vectors, BUCKET, INDEX)
    users, groups = clean_users(cognito, pool_id, count=2)

    assert items == 2 * 403 + 2  # items, BUDGET and DOC per tenant, plus two extras
    assert deleted_vectors > 0
    assert (users, groups) == (4, 2)
    assert {(i["PK"], i["SK"]) for i in table.scan()["Items"]} == survivors
    assert any(pk == "TENANT#acme" for pk, _ in survivors)
    for name in lookalikes:
        assert (f"TENANT#{name}", "META") in survivors
        assert (f"TENANT#{name}#EMP#e001", "BAL#SICK") in survivors
    assert ("TENANT#globex", "DOC#handbook") in survivors
    remaining = vectors.list_vectors(vectorBucketName=BUCKET, indexName=INDEX)["vectors"]
    assert sorted(v["key"] for v in remaining) == ["acme/handbook#0000", "globex/handbook#0000"]
    assert [g["GroupName"] for g in cognito.list_groups(UserPoolId=pool_id)["Groups"]] == [
        "tenant-acme"
    ]
    cognito.admin_get_user(UserPoolId=pool_id, Username="sofia.marquez@acme.example")


def test_clean_is_idempotent(table: Any, vectors: Any, cognito: Any, pool_id: str) -> None:
    run_setup(table, vectors, cognito, pool_id)
    clean_items_and_vectors(table, vectors, BUCKET, INDEX)
    clean_users(cognito, pool_id, count=2)

    assert clean_items_and_vectors(table, vectors, BUCKET, INDEX) == (0, 0)
    assert clean_users(cognito, pool_id, count=2) == (0, 0)
