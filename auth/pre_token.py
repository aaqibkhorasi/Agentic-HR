"""Cognito pre token generation trigger (event version 2).

Copies the user's identity attributes into the access token, so API Gateway
and AgentCore can pass them to every tool. Fails closed: if an attribute is
missing or invalid, the handler raises and Cognito refuses the sign-in.

Only `request.userAttributes` is read. Anything the caller can send, such as
`clientMetadata`, is ignored.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

ROLES: Final = frozenset({"employee", "manager", "hr"})

# tenant_id becomes part of every DynamoDB key (TENANT#<tenant_id>), so it must
# never contain '#' or anything else that could change the key's meaning.
_TENANT_ID: Final = re.compile(r"[a-z0-9-]{1,64}")
_EMPLOYEE_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")

_TENANT_ATTR: Final = "custom:tenant_id"
_EMPLOYEE_ATTR: Final = "custom:employee_id"
_ROLE_ATTR: Final = "custom:role"


class InvalidIdentityError(ValueError):
    """The user's identity attributes are missing or invalid. Sign-in must fail."""


@dataclass(frozen=True)
class Identity:
    tenant_id: str
    employee_id: str
    role: str

    def as_claims(self) -> dict[str, str]:
        return {
            "tenant_id": self.tenant_id,
            "employee_id": self.employee_id,
            "role": self.role,
        }


def parse_identity(attributes: Mapping[str, str]) -> Identity:
    """Read and validate the identity attributes.

    Error messages name the attribute but never include its value.
    """
    tenant_id = _require(attributes, _TENANT_ATTR)
    employee_id = _require(attributes, _EMPLOYEE_ATTR)
    role = _require(attributes, _ROLE_ATTR)

    if not _TENANT_ID.fullmatch(tenant_id):
        raise InvalidIdentityError(f"{_TENANT_ATTR} is invalid")
    if not _EMPLOYEE_ID.fullmatch(employee_id):
        raise InvalidIdentityError(f"{_EMPLOYEE_ATTR} is invalid")
    if role not in ROLES:
        raise InvalidIdentityError(f"{_ROLE_ATTR} is invalid")

    return Identity(tenant_id=tenant_id, employee_id=employee_id, role=role)


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    trigger_source = event.get("triggerSource")
    attributes = event.get("request", {}).get("userAttributes") or {}

    try:
        identity = parse_identity(attributes)
    except InvalidIdentityError as exc:
        _log(trigger_source=trigger_source, outcome="denied", reason=str(exc))
        raise

    event["response"] = {
        "claimsAndScopeOverrideDetails": {
            "accessTokenGeneration": {
                "claimsToAddOrOverride": identity.as_claims(),
            },
        },
    }
    _log(
        trigger_source=trigger_source,
        outcome="allowed",
        tenant_id=identity.tenant_id,
        role=identity.role,
    )
    return event


def _require(attributes: Mapping[str, str], name: str) -> str:
    value = attributes.get(name)
    if not value:
        raise InvalidIdentityError(f"{name} is missing")
    return value


def _log(**fields: object) -> None:
    logger.info(json.dumps({"event": "pre_token_generation", **fields}))
