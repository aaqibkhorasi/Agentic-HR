"""Tenant onboarding steps, called one at a time by the onboarding state machine.

Event: {"step": "<name>", "tenant_id": "<id>"}. The tenant bundle (tenant.json,
employees.json, handbook.md) is read from s3://$BUNDLE_BUCKET/tenants/<tenant_id>/.

Steps run in this order and each one is safe to run again:
validate, write_records, create_users, index_handbook, set_budget, activate.

What a rerun may change (write_records), per record type:
- tenant META (policy, name, ...) and employee profiles (EMP#): updated to match the bundle;
  META status and onboarded_at are kept.
- balances (BAL#): created once, never overwritten, so a rerun cannot undo hours that
  the tools have booked, held as pending or approved. Existing balances count as unchanged.
- requests, idempotency and audit records: written only by the tools, never touched here.
Removed employees are not removed: onboarding adds and updates only.

Each step returns a small JSON-safe dict of counts and ids, never names, emails
or passwords. Failures raise an OnboardingError subclass, so the Fail state shows
the error name. Users are created with no password and no message.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

import boto3

from ingest.embed import Embedder
from ingest.errors import IngestError
from ingest.run import make_embedder
from ingest.store import Document, ingest_document
from seed.load import conflicting_employees, seed_table, upsert_users
from seed.model import SeedData, SeedError, parse_seed
from tools.shared.logs import log_event

TENANT_ID_PATTERN: Final = re.compile(r"[a-z][a-z0-9-]{1,30}")


class OnboardingError(Exception):
    """Base class; the state machine's Fail state shows the subclass name."""


class InvalidTenantIdError(OnboardingError):
    pass


class UnknownStepError(OnboardingError):
    pass


class BundleError(OnboardingError):
    """The bundle is missing, malformed or inconsistent."""


class TenantMismatchError(BundleError):
    """tenant.json names a different tenant than the bundle folder."""


class UserConflictError(OnboardingError):
    """A bundle email already belongs to another tenant in the user pool."""


class TenantNotFoundError(OnboardingError):
    """The tenant record is missing (write_records has not run)."""


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise OnboardingError(f"{name} is not set")
    return value


def s3_client() -> Any:
    return boto3.client("s3")


def cognito_client() -> Any:
    return boto3.client("cognito-idp")


def table_resource() -> Any:
    return boto3.resource("dynamodb").Table(_env("TABLE_NAME"))


def vectors_client() -> Any:
    return boto3.client("s3vectors")


def embedder() -> Embedder:
    return make_embedder()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- bundle ----------------------------------------------------------------


def _read(tenant_id: str, name: str) -> str:
    s3 = s3_client()
    key = f"tenants/{tenant_id}/{name}"
    try:
        body = s3.get_object(Bucket=_env("BUNDLE_BUCKET"), Key=key)["Body"].read()
    except s3.exceptions.NoSuchKey as exc:
        raise BundleError(f"bundle file {name} is missing") from exc
    try:
        return str(body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BundleError(f"bundle file {name} is not valid UTF-8") from exc


def _load_seed(tenant_id: str) -> SeedData:
    try:
        seed = parse_seed(_read(tenant_id, "tenant.json"), _read(tenant_id, "employees.json"))
    except SeedError as exc:
        raise BundleError(str(exc)) from exc  # seed messages carry employee ids, not emails
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise BundleError(f"bundle is malformed ({type(exc).__name__})") from exc
    if seed.tenant.tenant_id != tenant_id:
        raise TenantMismatchError("tenant.json tenant_id does not match the bundle folder")
    return seed


def _group(tenant_id: str) -> str:
    return f"tenant-{tenant_id}"


def _tenant_key(tenant_id: str) -> dict[str, str]:
    return {"PK": f"TENANT#{tenant_id}", "SK": "META"}


def _check_users(seed: SeedData) -> None:
    clash = conflicting_employees(cognito_client(), _env("USER_POOL_ID"), seed)
    if clash:
        raise UserConflictError(
            f"{len(clash)} bundle users already exist as other users (employee ids: "
            f"{', '.join(clash)})"
        )


# --- steps -----------------------------------------------------------------


def validate(tenant_id: str) -> dict[str, Any]:
    seed = _load_seed(tenant_id)
    _read(tenant_id, "handbook.md")
    _check_users(seed)
    return {"employees": len(seed.employees), "daily_tokens": seed.tenant.budget_daily_tokens}


def write_records(tenant_id: str) -> dict[str, Any]:
    seed = _load_seed(tenant_id)
    table = table_resource()
    result = seed_table(table, seed)
    # Only a tenant with no status yet becomes ONBOARDING; an ACTIVE one stays ACTIVE.
    table.update_item(
        Key=_tenant_key(tenant_id),
        UpdateExpression="SET #s = if_not_exists(#s, :s)",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "ONBOARDING"},
    )
    return {"written": result.written, "unchanged": result.unchanged}


def create_users(tenant_id: str) -> dict[str, Any]:
    seed = _load_seed(tenant_id)
    _check_users(seed)  # before anything is created
    cognito = cognito_client()
    pool_id = _env("USER_POOL_ID")
    group = _group(tenant_id)
    try:
        cognito.get_group(UserPoolId=pool_id, GroupName=group)
    except cognito.exceptions.ResourceNotFoundException:
        cognito.create_group(
            UserPoolId=pool_id, GroupName=group, Description=f"Users of tenant {tenant_id}"
        )
    try:
        result = upsert_users(cognito, pool_id, seed, password=None, group=group)
    except SeedError as exc:
        raise UserConflictError(str(exc)) from exc
    return {"created": result.created, "existing": result.existing, "group": group}


def index_handbook(tenant_id: str) -> dict[str, Any]:
    seed = _load_seed(tenant_id)
    document = Document(
        tenant_id=tenant_id,
        name="handbook",
        title=f"{seed.tenant.name} handbook",
        markdown=_read(tenant_id, "handbook.md"),
    )
    try:
        result = ingest_document(
            document,
            embedder=embedder(),
            vectors=vectors_client(),
            bucket=_env("VECTOR_BUCKET"),
            index=_env("POLICY_INDEX"),
            table=table_resource(),
        )
    except IngestError as exc:
        raise BundleError(str(exc)) from exc
    return {
        "doc_id": result.doc_id,
        "status": result.status,
        "written": result.written,
        "deleted": result.deleted,
    }


def set_budget(tenant_id: str) -> dict[str, Any]:
    tokens = _load_seed(tenant_id).tenant.budget_daily_tokens
    table = table_resource()
    key = {"PK": f"TENANT#{tenant_id}", "SK": "BUDGET"}
    stored = table.get_item(Key=key, ConsistentRead=True).get("Item")
    if stored is not None and stored.get("daily_tokens") == tokens:
        return {"daily_tokens": tokens, "written": 0}
    table.put_item(Item={**key, "daily_tokens": tokens, "updated_at": _now()})
    return {"daily_tokens": tokens, "written": 1}


def activate(tenant_id: str) -> dict[str, Any]:
    table = table_resource()
    stored = table.get_item(Key=_tenant_key(tenant_id), ConsistentRead=True).get("Item")
    if stored is None:
        raise TenantNotFoundError("tenant record is missing; run write_records first")
    if stored.get("status") == "ACTIVE":
        return {"status": "ACTIVE", "changed": False}
    table.update_item(
        Key=_tenant_key(tenant_id),
        UpdateExpression="SET #s = :s, onboarded_at = if_not_exists(onboarded_at, :t)",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "ACTIVE", ":t": _now()},
    )
    return {"status": "ACTIVE", "changed": True}


STEPS: Final[dict[str, Callable[[str], dict[str, Any]]]] = {
    "validate": validate,
    "write_records": write_records,
    "create_users": create_users,
    "index_handbook": index_handbook,
    "set_budget": set_budget,
    "activate": activate,
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    step = event.get("step")
    tenant_id = event.get("tenant_id")
    if not isinstance(tenant_id, str) or not TENANT_ID_PATTERN.fullmatch(tenant_id):
        raise InvalidTenantIdError("tenant_id is invalid")
    if not isinstance(step, str) or step not in STEPS:
        raise UnknownStepError("unknown step")
    output = STEPS[step](tenant_id)
    log_event("onboarding_step", step=step, tenant_id=tenant_id, **output)
    return output
