"""The DynamoDB table, reached with credentials scoped to the caller's tenant.

Every tool Lambda has no DynamoDB permission of its own. It assumes its data
role with a session policy that allows only items whose partition key starts
with the caller's tenant (dynamodb:LeadingKeys). Even a bug that builds a key
for another tenant is then denied by IAM. The effective permission is the
intersection of the session policy and the data role's own policy.

The same tenant is also passed as a session tag. The data role's trust policy
refuses an AssumeRole without that tag, and its own table statement allows only
the keys of the tagged tenant, so dropping the session policy does not widen
access.

The two allowed leading keys are exactly TENANT#<id> and TENANT#<id>#*. A bare
TENANT#<id>* would also match TENANT#<id>-eu, another tenant.

ForAllValues:StringLike alone is also true when a call carries no leading key
(Scan, DescribeTable, PartiQL without a key condition). The Null condition
requires the key to be present, so those calls are denied by the session policy
even if a data role were later granted them.

Credentials are cached per tenant in the Lambda container until 60 seconds
before they expire. They are never logged or returned.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import boto3

from auth.pre_token import Identity, InvalidIdentityError

_TENANT_ID: Final = re.compile(r"[a-z][a-z0-9-]{1,30}")


def valid_tenant_id(value: object) -> bool:
    """True when value is a well-formed tenant id (the pattern the session policy relies on)."""
    return isinstance(value, str) and _TENANT_ID.fullmatch(value) is not None


_SESSION_SECONDS: Final = 900
_REFRESH_MARGIN: Final = timedelta(seconds=60)

# (tenant_id, table_name) -> (credentials expiry, Table built from those credentials)
_CACHE: dict[tuple[str, str], tuple[datetime, Any]] = {}


def clear_cache() -> None:
    _CACHE.clear()


def session_policy(tenant_id: str, table_arn: str) -> dict[str, Any]:
    if not _TENANT_ID.fullmatch(tenant_id):
        raise InvalidIdentityError("tenant id is not valid")
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "dynamodb:*",
                "Resource": [table_arn, f"{table_arn}/index/*"],
                "Condition": {
                    "Null": {"dynamodb:LeadingKeys": "false"},
                    "ForAllValues:StringLike": {
                        "dynamodb:LeadingKeys": [f"TENANT#{tenant_id}", f"TENANT#{tenant_id}#*"]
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


_TABLE_ARN: Final = re.compile(
    r"arn:aws[a-z-]*:dynamodb:([a-z]{2}(?:-[a-z]+)+-\d):\d{12}:table/[\w.-]+"
)


def table_region(table_arn: str) -> str:
    match = _TABLE_ARN.fullmatch(table_arn)
    if match is None:
        raise ValueError("TABLE_ARN is not a DynamoDB table ARN")
    return match.group(1)


def _now() -> datetime:
    return datetime.now(UTC)


def tenant_table(
    identity: Identity,
    table_name: str,
    *,
    tool: str = "tool",
    sts: Any = None,
    clock: Callable[[], datetime] = _now,
) -> Any:
    """The table for the caller's tenant. Call only with an identity already verified."""
    if not isinstance(identity, Identity) or not _TENANT_ID.fullmatch(identity.tenant_id):
        raise InvalidIdentityError("tenant id is not valid")
    tenant = identity.tenant_id
    now = clock()
    cached = _CACHE.get((tenant, table_name))
    if cached is not None and cached[0] - now >= _REFRESH_MARGIN:
        return cached[1]

    policy = session_policy(tenant, os.environ["TABLE_ARN"])
    # The table's region comes from its ARN, so a caller with no default region still works.
    region = table_region(os.environ["TABLE_ARN"])
    client = sts if sts is not None else boto3.client("sts", region_name=region)
    response = client.assume_role(
        RoleArn=os.environ["DATA_ROLE_ARN"],
        RoleSessionName=f"{tool}-{tenant}"[:64],
        Policy=json.dumps(policy, separators=(",", ":")),
        DurationSeconds=_SESSION_SECONDS,
        Tags=[{"Key": "tenant_id", "Value": tenant}],
    )
    creds = response["Credentials"]
    session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )
    table = session.resource("dynamodb").Table(table_name)
    _CACHE[(tenant, table_name)] = (creds["Expiration"], table)
    return table
