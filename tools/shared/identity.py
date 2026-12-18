"""The caller's verified identity, for the gateway interceptor, the tools and the agent.

Identity always comes from the Cognito access token, never from tool
arguments the model fills in:

- The gateway interceptor reads the token's claims and writes them into the
  x-tenant-id, x-employee-id and x-role headers, overwriting anything the
  caller sent (identity_from_claims, identity_headers).
- Each tool Lambda reads those headers from the Lambda client context, where
  the gateway puts allowlisted headers (identity_from_context).

Every value is checked with the same rules as sign-in (auth.pre_token), so a
tenant id can never contain '#' or anything else that changes a key's meaning.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from typing import Any, Final

from auth.pre_token import Identity, InvalidIdentityError, parse_identity

TENANT_HEADER: Final = "x-tenant-id"
EMPLOYEE_HEADER: Final = "x-employee-id"
ROLE_HEADER: Final = "x-role"
IDENTITY_HEADERS: Final = (TENANT_HEADER, EMPLOYEE_HEADER, ROLE_HEADER)
SESSION_HEADER: Final = "x-session-id"
_SESSION_ID: Final = re.compile(r"[A-Za-z0-9._:-]{1,128}")

_PROPAGATED: Final = "bedrockAgentCorePropagatedHeaders"


def bearer_claims(authorization: str | None) -> dict[str, Any]:
    """Claims of a bearer token whose signature a caller has already verified.

    Only AgentCore Runtime and Gateway call paths use this: both check the
    token's signature, issuer and client id before our code runs.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise InvalidIdentityError("bearer token is missing")
    parts = authorization.removeprefix("Bearer ").strip().split(".")
    if len(parts) != 3:
        raise InvalidIdentityError("bearer token is malformed")
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload)
    except (binascii.Error, ValueError) as exc:
        raise InvalidIdentityError("bearer token is malformed") from exc
    if not isinstance(claims, dict):
        raise InvalidIdentityError("bearer token is malformed")
    return claims


def identity_from_claims(claims: Mapping[str, Any]) -> Identity:
    return parse_identity(
        {
            "custom:tenant_id": _text(claims.get("tenant_id")),
            "custom:employee_id": _text(claims.get("employee_id")),
            "custom:role": _text(claims.get("role")),
        }
    )


def identity_headers(identity: Identity) -> dict[str, str]:
    return {
        TENANT_HEADER: identity.tenant_id,
        EMPLOYEE_HEADER: identity.employee_id,
        ROLE_HEADER: identity.role,
    }


def identity_from_headers(headers: Mapping[str, Any]) -> Identity:
    lowered = {str(k).lower(): v for k, v in headers.items()}
    return identity_from_claims(
        {
            "tenant_id": lowered.get(TENANT_HEADER),
            "employee_id": lowered.get(EMPLOYEE_HEADER),
            "role": lowered.get(ROLE_HEADER),
        }
    )


def identity_from_context(context: Any) -> Identity:
    """Identity from the headers the gateway propagated to a Lambda tool.

    The tool's event (the model's arguments) is never read here.
    """
    client_context = getattr(context, "client_context", None)
    custom = getattr(client_context, "custom", None) or {}
    headers = custom.get(_PROPAGATED) if isinstance(custom, Mapping) else None
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except ValueError as exc:
            raise InvalidIdentityError("identity headers are malformed") from exc
    if not isinstance(headers, Mapping):
        raise InvalidIdentityError("identity headers are missing")
    return identity_from_headers(headers)


def valid_session_id(value: object) -> str | None:
    """The agent session id if it has the expected shape, else None.

    A session id only correlates audit records and logs. It is never identity
    and never an access decision, so a bad one is dropped, not an error.
    """
    if isinstance(value, str) and _SESSION_ID.fullmatch(value):
        return value
    return None


def session_id_from_context(context: Any) -> str | None:
    """The session id header the gateway propagated to a Lambda tool, if valid."""
    client_context = getattr(context, "client_context", None)
    custom = getattr(client_context, "custom", None) or {}
    headers = custom.get(_PROPAGATED) if isinstance(custom, Mapping) else None
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except ValueError:
            return None
    if not isinstance(headers, Mapping):
        return None
    return valid_session_id(header(headers, SESSION_HEADER))


def header(headers: Mapping[str, Any], name: str) -> str | None:
    """Case-insensitive header lookup."""
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return value if isinstance(value, str) else None
    return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""
