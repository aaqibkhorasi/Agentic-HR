import json
import logging
from typing import Any

import pytest

from auth.pre_token import Identity, InvalidIdentityError, handler, parse_identity

VALID_ATTRIBUTES = {
    "sub": "0f1e2d3c-0000-4000-8000-000000000001",
    "email": "jane.doe@example.com",
    "email_verified": "true",
    "custom:tenant_id": "acme",
    "custom:employee_id": "emp-123",
    "custom:role": "manager",
}


def make_event(
    attributes: dict[str, str] | None = None,
    trigger_source: str = "TokenGeneration_Authentication",
    client_metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "userAttributes": dict(VALID_ATTRIBUTES if attributes is None else attributes),
        "groupConfiguration": {
            "groupsToOverride": [],
            "iamRolesToOverride": [],
            "preferredRole": None,
        },
        "scopes": ["aws.cognito.signin.user.admin"],
    }
    if client_metadata is not None:
        request["clientMetadata"] = client_metadata
    return {
        "version": "2",
        "triggerSource": trigger_source,
        "region": "us-east-1",
        "userPoolId": "us-east-1_TestPool",
        "userName": VALID_ATTRIBUTES["sub"],
        "callerContext": {"awsSdkVersion": "test", "clientId": "test-client"},
        "request": request,
        "response": {"claimsAndScopeOverrideDetails": None},
    }


def access_token_claims(event: dict[str, Any]) -> dict[str, str]:
    details = event["response"]["claimsAndScopeOverrideDetails"]
    claims: dict[str, str] = details["accessTokenGeneration"]["claimsToAddOrOverride"]
    return claims


def without(key: str) -> dict[str, str]:
    return {k: v for k, v in VALID_ATTRIBUTES.items() if k != key}


def with_value(key: str, value: str) -> dict[str, str]:
    return {**VALID_ATTRIBUTES, key: value}


# --- valid users ---------------------------------------------------------


def test_adds_identity_claims_to_access_token() -> None:
    result = handler(make_event(), None)

    assert access_token_claims(result) == {
        "tenant_id": "acme",
        "employee_id": "emp-123",
        "role": "manager",
    }


def test_leaves_id_token_unchanged() -> None:
    result = handler(make_event(), None)

    assert "idTokenGeneration" not in result["response"]["claimsAndScopeOverrideDetails"]


@pytest.mark.parametrize(
    "trigger_source",
    [
        "TokenGeneration_Authentication",
        "TokenGeneration_RefreshTokens",
        "TokenGeneration_NewPasswordChallenge",
        "TokenGeneration_HostedAuth",
        "TokenGeneration_AuthenticateDevice",
    ],
)
def test_every_trigger_source_gets_claims(trigger_source: str) -> None:
    result = handler(make_event(trigger_source=trigger_source), None)

    assert access_token_claims(result)["tenant_id"] == "acme"


@pytest.mark.parametrize("role", ["employee", "manager", "hr"])
def test_accepts_each_allowed_role(role: str) -> None:
    assert parse_identity(with_value("custom:role", role)).role == role


def test_accepts_longest_allowed_ids() -> None:
    identity = parse_identity(
        {
            **VALID_ATTRIBUTES,
            "custom:tenant_id": "a" * 64,
            "custom:employee_id": "E" * 64,
        }
    )

    assert identity == Identity(tenant_id="a" * 64, employee_id="E" * 64, role="manager")


# --- caller-supplied data is never trusted -------------------------------


def test_ignores_client_metadata() -> None:
    event = make_event(
        client_metadata={"tenant_id": "globex", "role": "hr", "custom:tenant_id": "globex"}
    )

    claims = access_token_claims(handler(event, None))

    assert claims["tenant_id"] == "acme"
    assert claims["role"] == "manager"


# --- fails closed: no token without a valid identity ---------------------


@pytest.mark.parametrize("key", ["custom:tenant_id", "custom:employee_id", "custom:role"])
def test_missing_attribute_refuses_sign_in(key: str) -> None:
    with pytest.raises(InvalidIdentityError):
        handler(make_event(without(key)), None)


def test_missing_user_attributes_refuses_sign_in() -> None:
    event = make_event()
    del event["request"]["userAttributes"]

    with pytest.raises(InvalidIdentityError):
        handler(event, None)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("custom:tenant_id", ""),
        ("custom:tenant_id", "acme#globex"),
        ("custom:tenant_id", "TENANT#acme"),
        ("custom:tenant_id", "Acme"),
        ("custom:tenant_id", "acme corp"),
        ("custom:tenant_id", "acme\n"),
        ("custom:tenant_id", "a" * 65),
        ("custom:employee_id", ""),
        ("custom:employee_id", "emp#123"),
        ("custom:employee_id", "emp 123"),
        ("custom:employee_id", "e" * 65),
        ("custom:role", ""),
        ("custom:role", "admin"),
        ("custom:role", "Manager"),
        ("custom:role", "hr "),
    ],
)
def test_invalid_attribute_refuses_sign_in(key: str, value: str) -> None:
    with pytest.raises(InvalidIdentityError):
        handler(make_event(with_value(key, value)), None)


def test_error_names_the_attribute_but_not_the_value() -> None:
    with pytest.raises(InvalidIdentityError) as exc_info:
        parse_identity(with_value("custom:role", "superuser"))

    assert "custom:role" in str(exc_info.value)
    assert "superuser" not in str(exc_info.value)


# --- logging -------------------------------------------------------------


def test_logs_one_json_line_without_personal_data(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="auth.pre_token"):
        handler(make_event(), None)

    assert len(caplog.records) == 1
    entry = json.loads(caplog.records[0].getMessage())
    assert entry == {
        "event": "pre_token_generation",
        "trigger_source": "TokenGeneration_Authentication",
        "outcome": "allowed",
        "tenant_id": "acme",
        "role": "manager",
    }
    assert "jane.doe" not in caplog.text


def test_logs_denial_with_reason(caplog: pytest.LogCaptureFixture) -> None:
    with (
        caplog.at_level(logging.INFO, logger="auth.pre_token"),
        pytest.raises(InvalidIdentityError),
    ):
        handler(make_event(with_value("custom:role", "admin")), None)

    entry = json.loads(caplog.records[0].getMessage())
    assert entry["outcome"] == "denied"
    assert entry["reason"] == "custom:role is invalid"
    assert "jane.doe" not in caplog.text
