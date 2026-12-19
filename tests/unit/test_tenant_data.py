"""tenant_table: session policy shape, refusal before STS, and the per-tenant credential cache."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.request_helpers import table as table  # noqa: PLC0414
from tools.shared import tenant_data
from tools.shared.tenant_data import session_policy, tenant_table

TABLE_ARN = "arn:aws:dynamodb:us-east-1:123456789012:table/hr-agent"
ROLE_ARN = "arn:aws:iam::123456789012:role/hr-data-test"
START = datetime(2027, 3, 1, 9, 0, tzinfo=UTC)
ACME = Identity("acme", "e005", "employee")
GLOBEX = Identity("globex", "e001", "manager")


def _sts() -> Any:
    return boto3.client(
        "sts",
        region_name="us-east-1",
        aws_access_key_id="x",
        aws_secret_access_key="x",  # noqa: S106
    )


def _response(expires: datetime, marker: str = "A") -> dict[str, Any]:
    return {
        "Credentials": {
            "AccessKeyId": f"ASIATESTKEY0000000{marker}",
            "SecretAccessKey": f"secret{marker}",
            "SessionToken": f"token{marker}",
            "Expiration": expires,
        },
        "AssumedRoleUser": {"AssumedRoleId": "AROA:s", "Arn": "arn:aws:sts::1:assumed-role/r/s"},
    }


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def test_session_policy_is_exactly_this() -> None:
    assert session_policy("acme", TABLE_ARN) == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "dynamodb:*",
                "Resource": [TABLE_ARN, TABLE_ARN + "/index/*"],
                "Condition": {
                    "Null": {"dynamodb:LeadingKeys": "false"},
                    "ForAllValues:StringLike": {
                        "dynamodb:LeadingKeys": ["TENANT#acme", "TENANT#acme#*"]
                    },
                },
            },
            {
                "Effect": "Allow",
                "Action": ["kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey"],
                "Resource": "*",
            },
        ],
    }


@pytest.mark.parametrize("tenant", ["", "Acme", "a", "acme#x", "acme*", "*", "1acme", "a" * 40])
def test_invalid_tenant_is_refused_before_sts(tenant: str) -> None:
    sts = _sts()
    with Stubber(sts) as stub:  # no responses queued: any STS call fails the test
        with pytest.raises(InvalidIdentityError):
            tenant_table(Identity(tenant, "e1", "employee"), "hr-agent", sts=sts)
        stub.assert_no_pending_responses()


def test_non_identity_is_refused_before_sts() -> None:
    sts = _sts()
    with Stubber(sts), pytest.raises(InvalidIdentityError):
        tenant_table("acme", "hr-agent", sts=sts)  # type: ignore[arg-type]


def test_assume_role_gets_the_policy_role_session_name_and_duration() -> None:
    sts = _sts()
    clock = Clock()
    expected = {
        "RoleArn": ROLE_ARN,
        "RoleSessionName": "get_pto_balance-acme",
        "Policy": json.dumps(session_policy("acme", TABLE_ARN), separators=(",", ":")),  # noqa: E501
        "DurationSeconds": 900,
        "Tags": [{"Key": "tenant_id", "Value": "acme"}],
    }
    with Stubber(sts) as stub:
        stub.add_response("assume_role", _response(START + timedelta(minutes=15)), expected)
        table = tenant_table(ACME, "hr-agent", tool="get_pto_balance", sts=sts, clock=clock)
        stub.assert_no_pending_responses()
    assert table.name == "hr-agent"


def test_session_name_is_capped_at_64_characters() -> None:
    captured: dict[str, Any] = {}

    class Fake:
        def assume_role(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return _response(START + timedelta(minutes=15))

    tenant_table(ACME, "hr-agent", tool="t" * 80, sts=Fake(), clock=Clock())
    assert re.fullmatch(r"[\w+=,.@-]{2,64}", captured["RoleSessionName"])


def test_cache_is_per_tenant_and_reused_until_near_expiry() -> None:
    calls: list[str] = []

    class Fake:
        def assume_role(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs["RoleSessionName"])
            return _response(clock.now + timedelta(minutes=15), marker=str(len(calls)))

    clock = Clock()
    fake = Fake()
    first = tenant_table(ACME, "hr-agent", tool="x", sts=fake, clock=clock)
    again = tenant_table(ACME, "hr-agent", tool="x", sts=fake, clock=clock)
    assert again is first and len(calls) == 1

    other = tenant_table(GLOBEX, "hr-agent", tool="x", sts=fake, clock=clock)
    assert other is not first and len(calls) == 2  # never reuses acme's session for globex
    assert calls == ["x-acme", "x-globex"]

    clock.now = START + timedelta(minutes=14)  # 60 s left: still reused
    assert tenant_table(ACME, "hr-agent", tool="x", sts=fake, clock=clock) is first
    clock.now = START + timedelta(minutes=14, seconds=1)  # under 60 s left: refreshed
    refreshed = tenant_table(ACME, "hr-agent", tool="x", sts=fake, clock=clock)
    assert refreshed is not first and len(calls) == 3


def test_the_table_uses_the_assumed_credentials() -> None:
    class Fake:
        def assume_role(self, **kwargs: Any) -> dict[str, Any]:
            return _response(START + timedelta(minutes=15), marker="Q")

    scoped = tenant_table(ACME, "hr-agent", sts=Fake(), clock=Clock())
    creds = scoped.meta.client._request_signer._credentials  # noqa: SLF001
    assert creds.access_key == "ASIATESTKEY0000000Q"


def test_credentials_are_never_logged_or_returned(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    sts = _sts()
    with Stubber(sts) as stub:
        stub.add_response("assume_role", _response(START + timedelta(minutes=15), marker="Z"))
        scoped = tenant_table(ACME, "hr-agent", sts=sts, clock=Clock())
    for secret in ("secretZ", "tokenZ"):
        assert secret not in caplog.text
        assert secret not in repr(scoped)
        assert secret not in json.dumps(tenant_data.session_policy("acme", TABLE_ARN))


def test_cache_is_keyed_by_table_name_too() -> None:
    class Fake:
        def assume_role(self, **kwargs: Any) -> dict[str, Any]:
            return _response(START + timedelta(minutes=15))

    one = tenant_table(ACME, "hr-agent", sts=Fake(), clock=Clock())
    two = tenant_table(ACME, "other", sts=Fake(), clock=Clock())
    assert one is not two and two.name == "other"


def test_missing_env_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATA_ROLE_ARN")
    with pytest.raises(KeyError):
        tenant_table(ACME, "hr-agent", sts=_sts(), clock=Clock())


@pytest.mark.parametrize(
    "module",
    [
        "search_policy",
        "get_pto_balance",
        "submit_pto_request",
        "cancel_pto_request",
        "escalate_to_hr",
        "get_my_requests",
        "list_pending_approvals",
        "decide_request",
        "get_team_calendar",
        "find_candidate_dates",
        "inbox_api",
    ],
)
def test_every_handler_gets_its_table_from_tenant_table(module: str) -> None:
    import importlib
    import pathlib

    source = pathlib.Path(importlib.import_module(f"tools.{module}.handler").__file__ or "")
    text = source.read_text()
    assert f'tenant_table(identity, os.environ["TABLE_NAME"], tool="{module}")' in text
    assert 'boto3.resource("dynamodb")' not in text


@pytest.mark.parametrize(
    "module",
    [
        "search_policy",
        "get_pto_balance",
        "submit_pto_request",
        "cancel_pto_request",
        "escalate_to_hr",
        "get_my_requests",
        "list_pending_approvals",
        "decide_request",
        "get_team_calendar",
        "find_candidate_dates",
    ],
)
def test_handler_scopes_the_table_to_the_context_identity(
    module: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    from tests.unit.tool_helpers import tool_context

    handler_module = importlib.import_module(f"tools.{module}.handler")
    seen: list[tuple[Identity, str]] = []

    class Stop(Exception):
        pass

    def fake(identity: Identity, name: str, *, tool: str) -> Any:
        seen.append((identity, tool))
        raise Stop

    monkeypatch.setenv("TABLE_NAME", "hr-agent")
    monkeypatch.setattr(handler_module, "tenant_table", fake)
    headers = {"x-tenant-id": "acme", "x-employee-id": "e005", "x-role": "employee"}
    forged = {"tenant_id": "globex", "employee_id": "e001", "role": "manager"}
    with pytest.raises(Stop):
        handler_module.handler(forged, tool_context(headers))
    assert seen == [(Identity("acme", "e005", "employee"), module)]


def test_handler_with_invalid_identity_never_reaches_tenant_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.tool_helpers import tool_context
    from tools.get_my_requests import handler as module

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tenant_table must not be called")

    monkeypatch.setattr(module, "tenant_table", boom)
    with pytest.raises(InvalidIdentityError):
        module.handler({}, tool_context(None))


@pytest.mark.parametrize("identity", [ACME, GLOBEX])
def test_the_session_tag_is_the_tenant_the_policy_is_built_for(identity: Identity) -> None:
    captured: dict[str, Any] = {}

    class Fake:
        def assume_role(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return _response(START + timedelta(minutes=15))

    tenant_table(identity, "hr-agent", tool="t", sts=Fake(), clock=Clock())

    assert captured["Tags"] == [{"Key": "tenant_id", "Value": identity.tenant_id}]
    leading = json.loads(captured["Policy"])["Statement"][0]["Condition"]["ForAllValues:StringLike"]
    assert leading["dynamodb:LeadingKeys"][0] == f"TENANT#{identity.tenant_id}"


def test_the_table_arn_region_is_used_with_no_default_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("TABLE_ARN", "arn:aws:dynamodb:eu-west-1:123456789012:table/hr-agent")

    class Fake:
        def assume_role(self, **_: Any) -> dict[str, Any]:
            return _response(START + timedelta(minutes=15))

    table = tenant_table(ACME, "hr-agent", sts=Fake(), clock=Clock())

    assert table.meta.client.meta.region_name == "eu-west-1"


@pytest.mark.parametrize("arn", ["", "hr-agent", "arn:aws:dynamodb::123456789012:table/x"])
def test_a_malformed_table_arn_is_refused_clearly(
    monkeypatch: pytest.MonkeyPatch, arn: str
) -> None:
    monkeypatch.setenv("TABLE_ARN", arn)

    with pytest.raises(ValueError, match="not a DynamoDB table ARN"):
        tenant_table(ACME, "hr-agent", sts=object(), clock=Clock())


def test_valid_tenant_id() -> None:
    from tools.shared.tenant_data import valid_tenant_id

    assert valid_tenant_id("acme") and valid_tenant_id("acme-eu")
    for bad in ("", "A", "a", "acme#x", "acme*", 7, None):
        assert not valid_tenant_id(bad)
