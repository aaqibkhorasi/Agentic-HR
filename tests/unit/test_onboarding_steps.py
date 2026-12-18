"""Onboarding steps against moto: each step, a full rerun, and the refusals."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

import tools.decide_request.handler as decide_module
from auth.pre_token import Identity
from ingest.embed import DIMENSIONS
from seed.model import TENANTS_DIR
from tests.unit.request_helpers import decide_confirmed as decide
from tests.unit.request_helpers import submit_confirmed as submit
from workflows.onboarding import steps
from workflows.onboarding.steps import (
    BundleError,
    InvalidTenantIdError,
    TenantMismatchError,
    TenantNotFoundError,
    UnknownStepError,
    UserConflictError,
    handler,
)

REGION = "us-east-1"
BUCKET = "test-onboarding"
VECTORS = "test-policy-vectors"
INDEX = "policy-chunks"
ORDER = ["validate", "write_records", "create_users", "index_handbook", "set_budget", "activate"]


class FakeEmbedder:
    model_id = "fake-model"

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        seed = hashlib.sha256(text.encode()).digest()
        return [seed[i % len(seed)] / 255 for i in range(DIMENSIONS)]


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield


@pytest.fixture
def env(aws: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)
    table = boto3.resource("dynamodb").create_table(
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
    cognito = boto3.client("cognito-idp")
    pool = cognito.create_user_pool(
        PoolName="test",
        UsernameAttributes=["email"],
        Schema=[
            {"Name": "tenant_id", "AttributeDataType": "String", "Mutable": False},
            {"Name": "employee_id", "AttributeDataType": "String", "Mutable": False},
            {"Name": "role", "AttributeDataType": "String", "Mutable": True},
        ],
    )["UserPool"]["Id"]
    vectors = boto3.client("s3vectors")
    vectors.create_vector_bucket(vectorBucketName=VECTORS)
    vectors.create_index(
        vectorBucketName=VECTORS,
        indexName=INDEX,
        dataType="float32",
        dimension=DIMENSIONS,
        distanceMetric="cosine",
    )
    fake = FakeEmbedder()
    monkeypatch.setenv("BUNDLE_BUCKET", BUCKET)
    monkeypatch.setenv("TABLE_NAME", "hr-agent")
    monkeypatch.setenv("USER_POOL_ID", pool)
    monkeypatch.setenv("VECTOR_BUCKET", VECTORS)
    monkeypatch.setenv("POLICY_INDEX", INDEX)
    monkeypatch.setattr(steps, "embedder", lambda: fake)
    yield {"s3": s3, "table": table, "cognito": cognito, "pool": pool, "embedder": fake}


def upload(env: dict[str, Any], tenant: str, folder: str | None = None) -> None:
    for name in ("tenant.json", "employees.json", "handbook.md"):
        body = (TENANTS_DIR / tenant / name).read_bytes()
        env["s3"].put_object(Bucket=BUCKET, Key=f"tenants/{folder or tenant}/{name}", Body=body)


def run(step: str, tenant: str = "globex") -> dict[str, Any]:
    return handler({"step": step, "tenant_id": tenant}, None)


def run_all(tenant: str = "globex") -> dict[str, dict[str, Any]]:
    return {step: run(step, tenant) for step in ORDER}


def meta(env: dict[str, Any], tenant: str = "globex") -> dict[str, Any]:
    return dict(env["table"].get_item(Key={"PK": f"TENANT#{tenant}", "SK": "META"})["Item"])


def user_count(env: dict[str, Any]) -> int:
    return len(env["cognito"].list_users(UserPoolId=env["pool"])["Users"])


# --- steps -----------------------------------------------------------------


def test_validate_returns_counts_only(env: dict[str, Any]) -> None:
    upload(env, "globex")
    out = run("validate")
    assert out == {"employees": 12, "daily_tokens": 2000000}
    assert "@" not in str(out)
    assert env["table"].scan()["Items"] == []


def test_write_records_sets_onboarding(env: dict[str, Any]) -> None:
    upload(env, "globex")
    out = run("write_records")
    assert out["written"] > 0
    assert meta(env)["status"] == "ONBOARDING"
    assert all(i["PK"].startswith("TENANT#globex") for i in env["table"].scan()["Items"])


def test_create_users_group_no_password(env: dict[str, Any]) -> None:
    upload(env, "globex")
    out = run("create_users")
    assert out == {"created": 12, "existing": 0, "group": "tenant-globex"}
    users = env["cognito"].list_users(UserPoolId=env["pool"])["Users"]
    assert len(users) == 12
    assert {u["UserStatus"] for u in users} == {"FORCE_CHANGE_PASSWORD"}
    members = env["cognito"].list_users_in_group(UserPoolId=env["pool"], GroupName="tenant-globex")
    assert len(members["Users"]) == 12


def test_no_password_is_ever_set(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    upload(env, "globex")
    real = steps.cognito_client()
    calls: list[str] = []

    class Spy:
        exceptions = real.exceptions

        def __getattr__(self, name: str) -> Any:
            calls.append(name)
            return getattr(real, name)

    monkeypatch.setattr(steps, "cognito_client", lambda: Spy())
    run_all()
    assert "admin_set_user_password" not in calls
    assert "admin_create_user" in calls


def test_index_handbook_writes_vectors(env: dict[str, Any]) -> None:
    upload(env, "globex")
    out = run("index_handbook")
    assert out["doc_id"] == "globex/handbook"
    assert out["status"] == "ingested"
    assert out["written"] > 0


def test_set_budget_writes_item(env: dict[str, Any]) -> None:
    upload(env, "globex")
    out = run("set_budget")
    item = env["table"].get_item(Key={"PK": "TENANT#globex", "SK": "BUDGET"})["Item"]
    assert out["written"] == 1
    assert item["daily_tokens"] == out["daily_tokens"]
    assert int(item["daily_tokens"]) == out["daily_tokens"]
    assert item["updated_at"]


def test_activate_sets_status_and_time(env: dict[str, Any]) -> None:
    upload(env, "globex")
    run("write_records")
    assert run("activate") == {"status": "ACTIVE", "changed": True}
    item = meta(env)
    assert item["status"] == "ACTIVE"
    assert item["onboarded_at"]


def test_activate_needs_the_tenant_record(env: dict[str, Any]) -> None:
    with pytest.raises(TenantNotFoundError):
        run("activate")


# --- idempotence -----------------------------------------------------------


def test_whole_sequence_twice_changes_nothing(env: dict[str, Any]) -> None:
    upload(env, "globex")
    first = run_all()
    assert first["write_records"]["written"] > 0
    snapshot = sorted(env["table"].scan()["Items"], key=lambda i: (i["PK"], i["SK"]))
    calls = env["embedder"].calls

    second = run_all()

    assert second["write_records"]["written"] == 0
    assert second["create_users"]["created"] == 0
    assert second["create_users"]["existing"] == 12
    assert second["index_handbook"]["status"] == "unchanged"
    assert second["set_budget"]["written"] == 0
    assert second["activate"]["changed"] is False
    assert env["embedder"].calls == calls
    assert meta(env)["status"] == "ACTIVE"
    assert user_count(env) == 12
    after = sorted(env["table"].scan()["Items"], key=lambda i: (i["PK"], i["SK"]))
    assert after == snapshot


def test_write_records_does_not_demote_an_active_tenant(env: dict[str, Any]) -> None:
    upload(env, "globex")
    run_all()
    run("write_records")
    assert meta(env)["status"] == "ACTIVE"


# --- refusals --------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "G", "1abc", "a", "Globex", "glo/bex", "a" * 32, "x_y"])
def test_bad_tenant_id_refused_before_any_aws_call(
    bad: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> Any:
        raise AssertionError("AWS client created")

    for name in ("s3_client", "cognito_client", "table_resource", "vectors_client"):
        monkeypatch.setattr(steps, name, boom)
    with pytest.raises(InvalidTenantIdError):
        handler({"step": "validate", "tenant_id": bad}, None)


def test_missing_tenant_id_and_unknown_step(env: dict[str, Any]) -> None:
    with pytest.raises(InvalidTenantIdError):
        handler({"step": "validate"}, None)
    with pytest.raises(UnknownStepError):
        handler({"step": "explode", "tenant_id": "globex"}, None)


def test_bundle_tenant_id_must_match_folder(env: dict[str, Any]) -> None:
    upload(env, "acme", folder="globex")  # acme's files under globex's folder
    with pytest.raises(TenantMismatchError):
        run("validate")


def test_missing_bundle_file(env: dict[str, Any]) -> None:
    with pytest.raises(BundleError):
        run("validate")


def test_malformed_bundle(env: dict[str, Any]) -> None:
    upload(env, "globex")
    env["s3"].put_object(Bucket=BUCKET, Key="tenants/globex/employees.json", Body=b"[{}]")
    with pytest.raises(BundleError):
        run("validate")


def add_user(env: dict[str, Any], email: str, tenant: str, employee: str = "e001") -> None:
    env["cognito"].admin_create_user(
        UserPoolId=env["pool"],
        Username=email,
        MessageAction="SUPPRESS",
        UserAttributes=[
            {"Name": "email", "Value": email},
            {"Name": "custom:tenant_id", "Value": tenant},
            {"Name": "custom:employee_id", "Value": employee},
            {"Name": "custom:role", "Value": "employee"},
        ],
    )


def last_globex_email() -> str:
    employees = json.loads((Path(TENANTS_DIR) / "globex" / "employees.json").read_text())
    return str(employees[-1]["email"])


def test_other_tenants_email_refused_before_any_write(env: dict[str, Any]) -> None:
    upload(env, "globex")
    add_user(env, last_globex_email(), "acme")
    with pytest.raises(UserConflictError):
        run("validate")
    with pytest.raises(UserConflictError):
        run("create_users")
    assert user_count(env) == 1  # nothing else created
    assert env["cognito"].list_groups(UserPoolId=env["pool"])["Groups"] == []
    assert env["table"].scan()["Items"] == []


def test_foreign_user_is_left_unmodified(env: dict[str, Any]) -> None:
    upload(env, "globex")
    email = last_globex_email()
    add_user(env, email, "acme", employee="e077")
    before = env["cognito"].admin_get_user(UserPoolId=env["pool"], Username=email)
    with pytest.raises(UserConflictError):
        run("create_users")
    after = env["cognito"].admin_get_user(UserPoolId=env["pool"], Username=email)
    assert after["UserAttributes"] == before["UserAttributes"]


def test_same_tenant_different_employee_id_refused_before_any_write(env: dict[str, Any]) -> None:
    upload(env, "globex")
    add_user(env, last_globex_email(), "globex", employee="e999")
    with pytest.raises(UserConflictError):
        run("validate")
    with pytest.raises(UserConflictError):
        run("create_users")
    assert user_count(env) == 1
    assert env["cognito"].list_groups(UserPoolId=env["pool"])["Groups"] == []
    assert env["table"].scan()["Items"] == []


def test_errors_carry_no_emails(env: dict[str, Any]) -> None:
    upload(env, "globex")
    add_user(env, last_globex_email(), "acme")
    with pytest.raises(UserConflictError) as conflict:
        run("create_users")
    assert "@" not in str(conflict.value)

    employees = json.loads((TENANTS_DIR / "globex" / "employees.json").read_text())
    employees[1]["email"] = employees[0]["email"]
    env["s3"].put_object(
        Bucket=BUCKET, Key="tenants/globex/employees.json", Body=json.dumps(employees).encode()
    )
    with pytest.raises(BundleError) as duplicate:
        run("validate")
    assert "@" not in str(duplicate.value)
    assert "duplicate email" in str(duplicate.value)


def test_non_utf8_and_bad_json_map_to_bundle_error(env: dict[str, Any]) -> None:
    upload(env, "globex")
    key = "tenants/globex/tenant.json"
    env["s3"].put_object(Bucket=BUCKET, Key=key, Body=b"\xff\xfe\x00bad")
    with pytest.raises(BundleError):
        run("validate")
    env["s3"].put_object(Bucket=BUCKET, Key=key, Body=b"{not json")
    with pytest.raises(BundleError):
        run("validate")
    env["s3"].put_object(Bucket=BUCKET, Key="tenants/globex/handbook.md", Body=b"\xff\xfe")
    upload(env, "globex")  # restore the bundle, then break only the handbook
    env["s3"].put_object(Bucket=BUCKET, Key="tenants/globex/handbook.md", Body=b"\xff\xfe")
    with pytest.raises(BundleError):
        run("index_handbook")


# --- rerun on a live tenant --------------------------------------------------

KWAME = Identity("globex", "e006", "employee")  # Engineering, manager e005
INGRID = Identity("globex", "e005", "manager")
BOOKING = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}
BOOKED_AT = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)


class DecideSfn:
    def send_task_success(self, **kwargs: Any) -> dict[str, Any]:
        return {}


def vacation(env: dict[str, Any]) -> dict[str, Any]:
    key = {"PK": "TENANT#globex#EMP#e006", "SK": "BAL#VACATION"}
    return dict(env["table"].get_item(Key=key, ConsistentRead=True)["Item"])


def kwame_requests(env: dict[str, Any]) -> list[dict[str, Any]]:
    return list(
        env["table"].query(
            KeyConditionExpression=Key("PK").eq("TENANT#globex#EMP#e006")
            & Key("SK").begins_with("REQ#")
        )["Items"]
    )


def test_rerun_keeps_pending_hours_and_the_request_can_still_be_decided(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    upload(env, "globex")
    run_all()
    booked = submit(KWAME, BOOKING, env["table"], BOOKED_AT)
    assert booked["status"] == "PENDING"
    before = vacation(env)
    assert (before["hours_available"], before["hours_pending"]) == (17600 - 4000, 4000)
    request_before = kwame_requests(env)

    again = run_all()

    assert vacation(env) == before
    assert kwame_requests(env) == request_before
    assert again["write_records"]["written"] == 0
    monkeypatch.setattr(decide_module, "_sfn_client", lambda: DecideSfn())
    decided = decide(
        INGRID, {"request_id": booked["request_id"], "decision": "APPROVE"}, env["table"], BOOKED_AT
    )
    assert decided["status"] == "APPROVED"
    after = vacation(env)
    assert (after["hours_available"], after["hours_pending"]) == (17600 - 4000, 0)


def test_rerun_keeps_approved_hours(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    upload(env, "globex")
    run_all()
    booked = submit(KWAME, BOOKING, env["table"], BOOKED_AT)
    monkeypatch.setattr(decide_module, "_sfn_client", lambda: DecideSfn())
    decide(
        INGRID, {"request_id": booked["request_id"], "decision": "APPROVE"}, env["table"], BOOKED_AT
    )
    before = vacation(env)
    assert (before["hours_available"], before["hours_pending"]) == (17600 - 4000, 0)

    run_all()

    assert vacation(env) == before
    assert [r["status"] for r in kwame_requests(env)] == ["APPROVED"]


def test_rerun_still_updates_the_tenant_and_employee_profiles(env: dict[str, Any]) -> None:
    upload(env, "globex")
    run_all()
    env["table"].update_item(
        Key={"PK": "TENANT#globex", "SK": "EMP#e006"},
        UpdateExpression="SET title = :t",
        ExpressionAttributeValues={":t": "Intern"},
    )

    out = run("write_records")

    assert out["written"] == 1
    item = env["table"].get_item(Key={"PK": "TENANT#globex", "SK": "EMP#e006"})["Item"]
    assert item["title"] == "Principal Engineer"
    assert meta(env)["status"] == "ACTIVE"


def test_a_missing_balance_is_created_on_rerun(env: dict[str, Any]) -> None:
    upload(env, "globex")
    run_all()
    key = {"PK": "TENANT#globex#EMP#e006", "SK": "BAL#SICK"}
    env["table"].delete_item(Key=key)

    assert run("write_records")["written"] == 1
    assert env["table"].get_item(Key=key)["Item"]["hours_available"] == 6400


def upload_with_team_events(env: dict[str, Any], events: list[dict[str, Any]] | None) -> None:
    upload(env, "globex")
    raw = json.loads((TENANTS_DIR / "globex" / "tenant.json").read_text())
    if events is None:
        raw.pop("team_events", None)
    else:
        raw["team_events"] = events
    env["s3"].put_object(Bucket=BUCKET, Key="tenants/globex/tenant.json", Body=json.dumps(raw))


def test_write_records_writes_team_events_like_the_policy(env: dict[str, Any]) -> None:
    event = {"name": "Audit week", "start": "2027-05-03", "end": "2027-05-07"}
    upload_with_team_events(env, [event])

    run("write_records")

    assert meta(env)["team_events"] == [event]
    assert "policy" in meta(env)


def test_write_records_without_team_events_writes_none(env: dict[str, Any]) -> None:
    upload_with_team_events(env, None)
    run("write_records")
    assert "team_events" not in meta(env)


def test_rerun_removes_team_events_dropped_from_the_bundle(env: dict[str, Any]) -> None:
    event = {"name": "Audit week", "start": "2027-05-03", "end": "2027-05-07"}
    upload_with_team_events(env, [event])
    run_all()
    upload_with_team_events(env, None)

    run("write_records")

    assert "team_events" not in meta(env)
    assert meta(env)["status"] == "ACTIVE"


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "Audit week", "start": "2027-05-07", "end": "2027-05-03"},
        {"name": "Audit week", "start": "2027-05-03", "end": "2027-05-07", "departments": ["Nope"]},
    ],
)
def test_validate_refuses_bad_team_events_before_any_write(
    env: dict[str, Any], bad: dict[str, Any]
) -> None:
    upload_with_team_events(env, [bad])

    with pytest.raises(BundleError):
        run("validate")

    assert env["table"].scan()["Items"] == []
