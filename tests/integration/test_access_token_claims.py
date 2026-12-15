"""Checks the deployed dev user pool end to end.

Run with `make test-integration`. Each test creates one synthetic user,
signs in through the real web client (SRP) and deletes the user afterwards.
"""

import os
import secrets
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import boto3
import jwt
import pytest
from botocore.exceptions import ClientError
from pycognito import Cognito

pytestmark = pytest.mark.integration

USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
CLIENT_ID = os.environ.get("AGENTIC_HR_CLIENT_ID", "")
REGION = USER_POOL_ID.split("_", 1)[0]

TENANT_ID = "it-acme"
User = tuple[str, str]  # (email, password)


@pytest.fixture(scope="module", autouse=True)
def _require_dev_stack() -> None:
    if not (USER_POOL_ID and CLIENT_ID):
        pytest.skip("set AGENTIC_HR_USER_POOL_ID and AGENTIC_HR_CLIENT_ID (make test-integration)")


@pytest.fixture(scope="module")
def idp() -> Any:
    return boto3.client("cognito-idp", region_name=REGION)


@pytest.fixture
def make_user(idp: Any) -> Iterator[Callable[[str], User]]:
    created: list[str] = []

    def _make(role: str) -> User:
        email = f"it-{uuid.uuid4().hex[:12]}@example.com"
        password = secrets.token_urlsafe(24) + "Aa1!"
        idp.admin_create_user(
            UserPoolId=USER_POOL_ID,
            Username=email,
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
                {"Name": "custom:tenant_id", "Value": TENANT_ID},
                {"Name": "custom:employee_id", "Value": f"emp-it-{uuid.uuid4().hex[:8]}"},
                {"Name": "custom:role", "Value": role},
            ],
        )
        created.append(email)
        idp.admin_set_user_password(
            UserPoolId=USER_POOL_ID, Username=email, Password=password, Permanent=True
        )
        return email, password

    yield _make

    for email in created:
        idp.admin_delete_user(UserPoolId=USER_POOL_ID, Username=email)


def sign_in(user: User) -> Cognito:
    email, password = user
    session = Cognito(USER_POOL_ID, CLIENT_ID, username=email, user_pool_region=REGION)
    session.authenticate(password=password)
    return session


def test_access_token_carries_identity_claims(make_user: Callable[[str], User]) -> None:
    session = sign_in(make_user("manager"))

    # pycognito has already verified the token signature against the pool's JWKS.
    claims = jwt.decode(session.access_token, options={"verify_signature": False})

    assert claims["token_use"] == "access"
    assert claims["client_id"] == CLIENT_ID
    assert claims["tenant_id"] == TENANT_ID
    assert claims["role"] == "manager"
    assert claims["employee_id"].startswith("emp-it-")


def test_user_cannot_change_own_role(idp: Any, make_user: Callable[[str], User]) -> None:
    session = sign_in(make_user("employee"))

    with pytest.raises(ClientError) as exc_info:
        idp.update_user_attributes(
            AccessToken=session.access_token,
            UserAttributes=[{"Name": "custom:role", "Value": "hr"}],
        )

    assert exc_info.value.response["Error"]["Code"] == "NotAuthorizedException"


def test_invalid_role_cannot_sign_in(make_user: Callable[[str], User]) -> None:
    user = make_user("superuser")

    with pytest.raises(ClientError) as exc_info:
        sign_in(user)

    assert exc_info.value.response["Error"]["Code"] == "UserLambdaValidationException"
