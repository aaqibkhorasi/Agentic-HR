"""Operator script: upload, concurrency guard, polling, summary and demo passwords."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from scripts import onboard
from scripts.onboard import OnboardError
from seed.model import load_seed

REGION = "us-east-1"
BUCKET = "test-onboarding"
PASSWORD = "Demo-password-1234"


class FakeSfn:
    def __init__(self, running: list[str] | None = None, statuses: list[str] | None = None) -> None:
        self.running = running or []
        self.statuses = list(statuses or ["SUCCEEDED"])
        self.started: list[dict[str, Any]] = []
        self.output = json.dumps(
            {
                "tenant_id": "globex",
                "results": {
                    "validate": {"Payload": {"employees": 12, "daily_tokens": 2000000}},
                    "activate": {
                        "Payload": {"status": "ACTIVE", "changed": 1, "who": "a@b.example"}
                    },
                },
            }
        )
        self.error: str | None = None
        self.cause: str | None = None

    def get_paginator(self, name: str) -> Any:
        assert name == "list_executions"
        running = self.running

        class Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                assert kwargs["statusFilter"] == "RUNNING"
                return [{"executions": [{"name": n} for n in running]}]

        return Paginator()

    def start_execution(self, **kwargs: Any) -> dict[str, str]:
        self.started.append(kwargs)
        return {"executionArn": f"arn:aws:states:us-east-1:1:execution:m:{kwargs['name']}"}

    def describe_execution(self, executionArn: str) -> dict[str, Any]:  # noqa: N803
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        result: dict[str, Any] = {"status": status}
        if status == "SUCCEEDED":
            result["output"] = self.output
        if self.error:
            result["error"] = self.error
            result["cause"] = self.cause
        return result


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield


def no_sleep(_: float) -> None:
    return None


def test_upload_puts_three_files_with_kms(aws: None) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)

    keys = onboard.upload_bundle(s3, BUCKET, "globex")

    assert keys == [f"tenants/globex/{n}" for n in onboard.BUNDLE_FILES]
    for key in keys:
        head = s3.head_object(Bucket=BUCKET, Key=key)
        assert head["ServerSideEncryption"] == "aws:kms"


def test_upload_refuses_a_missing_bundle(aws: None) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)
    with pytest.raises(OnboardError, match="missing bundle file"):
        onboard.upload_bundle(s3, BUCKET, "nosuch")


@pytest.mark.parametrize("bad", ["Globex", "../x", "g", "a b", ""])
def test_tenant_id_is_validated(bad: str) -> None:
    with pytest.raises(OnboardError):
        onboard.check_tenant_id(bad)


def test_refuses_when_the_tenant_is_already_running() -> None:
    sfn = FakeSfn(running=["acme-20260101000000", "globex-20260101000000"])
    with pytest.raises(OnboardError, match="already running"):
        onboard.start_execution(sfn, "arn", "globex")
    assert sfn.started == []


def test_another_tenant_running_does_not_block_and_prefix_is_exact() -> None:
    sfn = FakeSfn(running=["acme-20260101000000", "globex2-20260101000000"])
    onboard.start_execution(sfn, "arn", "globex")
    assert len(sfn.started) == 1
    assert sfn.started[0]["name"].startswith("globex-")
    assert json.loads(sfn.started[0]["input"]) == {"tenant_id": "globex"}


def test_exact_tenant_match_ignores_longer_tenant_names() -> None:
    sfn = FakeSfn(running=["globex-corp-20260101000000", "globex-2026"])
    assert onboard.running_executions(sfn, "arn", "globex") == []
    sfn = FakeSfn(running=["globex-20260101000000"])
    assert onboard.running_executions(sfn, "arn", "globex") == ["globex-20260101000000"]


def test_a_refused_run_uploads_nothing(aws: None) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)
    sfn = FakeSfn(running=["globex-20260101000000"])

    with pytest.raises(OnboardError, match="already running"):
        onboard.run_onboarding("globex", BUCKET, "arn", s3, sfn, 1, 10, no_sleep)

    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)
    assert sfn.started == []


def test_execution_name_uses_utc_stamp() -> None:
    from datetime import UTC, datetime

    assert onboard.execution_name("globex", datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)) == (
        "globex-20260304050607"
    )


def test_wait_polls_until_done_and_times_out() -> None:
    sfn = FakeSfn(statuses=["RUNNING", "RUNNING", "SUCCEEDED"])
    assert onboard.wait_for(sfn, "arn", 1, 10, no_sleep)["status"] == "SUCCEEDED"

    stuck = FakeSfn(statuses=["RUNNING"])
    with pytest.raises(OnboardError, match="timed out"):
        onboard.wait_for(stuck, "arn", 1, 3, no_sleep)


def test_run_succeeds_prints_counts_only(aws: None, capsys: pytest.CaptureFixture[str]) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)
    sfn = FakeSfn(statuses=["RUNNING", "SUCCEEDED"])

    code = onboard.run_onboarding("globex", BUCKET, "arn", s3, sfn, 1, 10, no_sleep)

    out = capsys.readouterr().out
    assert code == 0
    assert "status: SUCCEEDED" in out
    assert "validate: employees=12, daily_tokens=2000000" in out
    assert "activate: status=ACTIVE, changed=1" in out
    assert "@" not in out and "a@b" not in out


def test_run_fails_with_nonzero_and_shows_error_name(
    aws: None, capsys: pytest.CaptureFixture[str]
) -> None:
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket=BUCKET)
    sfn = FakeSfn(statuses=["FAILED"])
    sfn.error, sfn.cause = "UserConflictError", "An onboarding step failed."

    code = onboard.run_onboarding("globex", BUCKET, "arn", s3, sfn, 1, 10, no_sleep)

    assert code == 1
    out = capsys.readouterr().out
    assert "status: FAILED" in out and "error: UserConflictError" in out


def test_main_reports_errors_on_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    code = onboard.main(["run", "Bad_Id", "--bucket", "b", "--state-machine", "arn"])
    assert code == 1
    assert "tenant id must match" in capsys.readouterr().err


# ---- demo passwords -----------------------------------------------------


@pytest.fixture
def pool(aws: None) -> tuple[Any, str]:
    cognito = boto3.client("cognito-idp")
    pool_id = cognito.create_user_pool(
        PoolName="t",
        Schema=[
            {"Name": "tenant_id", "AttributeDataType": "String", "Mutable": False},
            {"Name": "employee_id", "AttributeDataType": "String", "Mutable": False},
            {"Name": "role", "AttributeDataType": "String", "Mutable": True},
        ],
    )["UserPool"]["Id"]
    return cognito, pool_id


def add_user(cognito: Any, pool_id: str, email: str, tenant: str, emp: str) -> None:
    cognito.admin_create_user(
        UserPoolId=pool_id,
        Username=email,
        MessageAction="SUPPRESS",
        UserAttributes=[
            {"Name": "email", "Value": email},
            {"Name": "custom:tenant_id", "Value": tenant},
            {"Name": "custom:employee_id", "Value": emp},
        ],
    )


def test_demo_passwords_sets_permanent_password_for_tenant_users(
    pool: tuple[Any, str], capsys: pytest.CaptureFixture[str]
) -> None:
    cognito, pool_id = pool
    seed = load_seed("globex")
    for e in seed.employees:
        add_user(cognito, pool_id, e.email, "globex", e.employee_id)

    assert onboard.set_demo_passwords(cognito, pool_id, "globex", PASSWORD) == 0

    first = seed.employees[0].email
    assert cognito.admin_get_user(UserPoolId=pool_id, Username=first)["UserStatus"] == "CONFIRMED"
    captured = capsys.readouterr()
    assert PASSWORD not in captured.out + captured.err
    assert f"{len(seed.employees)} users" in captured.out


def test_demo_passwords_refuses_a_foreign_user_and_changes_nothing(
    pool: tuple[Any, str],
) -> None:
    cognito, pool_id = pool
    seed = load_seed("globex")
    for i, e in enumerate(seed.employees):
        add_user(
            cognito,
            pool_id,
            e.email,
            "acme" if i == len(seed.employees) - 1 else "globex",
            e.employee_id,
        )

    with pytest.raises(OnboardError, match="another tenant"):
        onboard.set_demo_passwords(cognito, pool_id, "globex", PASSWORD)

    first = seed.employees[0].email
    status = cognito.admin_get_user(UserPoolId=pool_id, Username=first)["UserStatus"]
    assert status == "FORCE_CHANGE_PASSWORD"


def test_demo_passwords_refuses_missing_users_and_short_passwords(pool: tuple[Any, str]) -> None:
    cognito, pool_id = pool
    with pytest.raises(OnboardError, match="no such user"):
        onboard.set_demo_passwords(cognito, pool_id, "globex", PASSWORD)
    with pytest.raises(OnboardError, match="at least"):
        onboard.set_demo_passwords(cognito, pool_id, "globex", "short")


def test_main_demo_passwords_needs_the_env_var(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(onboard.PASSWORD_ENV, raising=False)
    assert onboard.main(["demo-passwords", "globex", "--user-pool-id", "p"]) == 1
    assert onboard.PASSWORD_ENV in capsys.readouterr().err
