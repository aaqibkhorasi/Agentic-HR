"""Identity for tools: only from verified claims or gateway-propagated headers."""

from __future__ import annotations

import json

import pytest

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.tool_helpers import (
    SOFIA_CLAIMS,
    SOFIA_HEADERS,
    LambdaContext,
    bearer,
    tool_context,
)
from tools.shared.identity import (
    bearer_claims,
    identity_from_claims,
    identity_from_context,
    identity_headers,
)

SOFIA = Identity("acme", "e004", "manager")


def test_bearer_claims_reads_the_payload() -> None:
    assert bearer_claims(bearer(SOFIA_CLAIMS)) == SOFIA_CLAIMS


@pytest.mark.parametrize(
    "value",
    [None, "", "Basic abc", "Bearer only-one-part", "Bearer a.!!!.c", "Bearer a.WzFd.c"],
)
def test_bearer_claims_rejects_bad_tokens(value: str | None) -> None:
    with pytest.raises(InvalidIdentityError, match="bearer token is (missing|malformed)"):
        bearer_claims(value)


def test_identity_from_claims() -> None:
    assert identity_from_claims(SOFIA_CLAIMS) == SOFIA


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("tenant_id", None),
        ("tenant_id", "acme#x"),
        ("tenant_id", 7),
        ("employee_id", ""),
        ("role", "admin"),
    ],
)
def test_identity_from_claims_rejects_bad_values(claim: str, value: object) -> None:
    claims = {**SOFIA_CLAIMS, claim: value}

    with pytest.raises(InvalidIdentityError, match=f"custom:{claim} is (missing|invalid)"):
        identity_from_claims(claims)


def test_headers_round_trip() -> None:
    assert identity_headers(SOFIA) == SOFIA_HEADERS
    assert identity_from_context(tool_context(identity_headers(SOFIA))) == SOFIA


def test_context_headers_are_case_insensitive() -> None:
    headers = {"X-Tenant-Id": "acme", "X-EMPLOYEE-ID": "e004", "x-role": "manager"}

    assert identity_from_context(tool_context(headers)) == SOFIA


def test_context_headers_as_json_string() -> None:
    assert identity_from_context(tool_context(json.dumps(SOFIA_HEADERS))) == SOFIA


@pytest.mark.parametrize(
    "context",
    [
        LambdaContext(None),
        tool_context(None),
        tool_context("not json"),
        tool_context(["x-tenant-id"]),
        tool_context({"x-tenant-id": "acme", "x-role": "manager"}),
    ],
)
def test_missing_or_bad_context_headers_fail(context: LambdaContext) -> None:
    with pytest.raises(InvalidIdentityError):
        identity_from_context(context)


def test_session_id_from_context_validates_the_shape() -> None:
    from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
    from tools.shared.identity import session_id_from_context

    assert (
        session_id_from_context(tool_context({**SOFIA_HEADERS, "X-Session-Id": "s-1:a.b"}))
        == "s-1:a.b"
    )
    assert session_id_from_context(tool_context({**SOFIA_HEADERS, "x-session-id": "a b"})) is None
    assert (
        session_id_from_context(tool_context({**SOFIA_HEADERS, "x-session-id": "x" * 129})) is None
    )
    assert session_id_from_context(tool_context(SOFIA_HEADERS)) is None
    assert session_id_from_context(tool_context(None)) is None
    assert session_id_from_context(object()) is None
