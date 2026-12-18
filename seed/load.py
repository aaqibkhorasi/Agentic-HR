"""Load a synthetic tenant into DynamoDB and, optionally, Cognito.

    python -m seed.load acme [--reset] [--users]

- Tenant (META) and employee (EMP#) items are written only when they differ from
  what is stored, so a rerun reports 0 written and leaves the table as it was.
  Onboarding fields on META (status, onboarded_at) are kept.
- Balance items (BAL#) are created once, with a conditional put, and never
  overwritten: once a tenant is in use they carry live hours, and the pending hours
  of open requests. An existing balance counts as unchanged, even if the seed now
  says something else. To start balances over, use --reset. Requests, idempotency and
  audit records are written by the tools and are never touched here.
- The tenant's BUDGET item (daily_tokens) is written by the command line after the items above,
  when missing or different; the agent falls back to its own default when there is none.
- --reset first deletes the tenant's tenant and employee partitions (including
  requests the tools created). It queries those partitions by exact key and
  never scans, so other tenants are never read or touched. Audit and usage
  partitions are kept, and so are ingest's DOC# records, which track the
  vectors in the policy index.
- --users creates or updates one Cognito user per employee. The demo password
  comes from AGENTIC_HR_DEMO_PASSWORD and is never printed.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from seed.model import SeedData, SeedError, build_items, load_seed

PASSWORD_ENV: Final = "AGENTIC_HR_DEMO_PASSWORD"
MIN_PASSWORD_LENGTH: Final = 12
ONBOARDING_FIELDS: Final = frozenset({"status", "onboarded_at"})


@dataclass(frozen=True)
class TableResult:
    written: int
    unchanged: int
    deleted: int


@dataclass(frozen=True)
class UserResult:
    created: int
    existing: int


def seed_table(table: Any, seed: SeedData, reset: bool = False) -> TableResult:
    deleted = _reset(table, seed) if reset else 0
    written = unchanged = 0
    # Note: the read-then-put on the tenant record is not atomic. Onboarding is run by an
    # operator, one execution per tenant at a time (the state machine names executions by tenant).
    for item in build_items(seed):
        if str(item["SK"]).startswith("BAL#"):
            try:
                table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                unchanged += 1
            else:
                written += 1
            continue
        stored = table.get_item(Key={"PK": item["PK"], "SK": item["SK"]}, ConsistentRead=True)
        current = stored.get("Item")
        # Onboarding state lives on the tenant record; a reseed must not erase it.
        kept = {k: v for k, v in (current or {}).items() if k in ONBOARDING_FIELDS}
        if current is not None and {k: v for k, v in current.items() if k not in kept} == item:
            unchanged += 1
            continue
        table.put_item(Item={**item, **kept})
        written += 1
    return TableResult(written=written, unchanged=unchanged, deleted=deleted)


def write_budget(table: Any, tenant_id: str, daily_tokens: int, updated_at: str) -> int:
    """Puts TENANT#<t> / BUDGET when it is missing or holds a different daily_tokens.

    Returns 1 when written, 0 when the stored budget already matched.
    """
    key = {"PK": f"TENANT#{tenant_id}", "SK": "BUDGET"}
    stored = table.get_item(Key=key, ConsistentRead=True).get("Item")
    if stored is not None and stored.get("daily_tokens") == daily_tokens:
        return 0
    table.put_item(Item={**key, "daily_tokens": daily_tokens, "updated_at": updated_at})
    return 1


def _reset(table: Any, seed: SeedData) -> int:
    tenant_pk = f"TENANT#{seed.tenant.tenant_id}"
    partitions = [tenant_pk] + [f"{tenant_pk}#EMP#{e.employee_id}" for e in seed.employees]
    deleted = 0
    with table.batch_writer() as batch:
        for pk in partitions:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("PK").eq(pk),
                "ProjectionExpression": "PK, SK",
            }
            while True:
                page = table.query(**kwargs)
                for item in page["Items"]:
                    if item["SK"].startswith("DOC#"):
                        continue
                    batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
                    deleted += 1
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return deleted


def seed_users(cognito: Any, pool_id: str, seed: SeedData, password: str) -> UserResult:
    return upsert_users(cognito, pool_id, seed, password=password)


def conflicting_employees(cognito: Any, pool_id: str, seed: SeedData) -> list[str]:
    """Employee ids whose bundle email already exists in the pool as someone else.

    "Someone else" means a different custom:tenant_id or custom:employee_id.
    Returns ids only, so the result is safe to put in an error message.
    """
    tenant_id = seed.tenant.tenant_id
    found: list[str] = []
    for e in seed.employees:
        user = _get_user(cognito, pool_id, e.email)
        if user is None:
            continue
        attrs = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
        if (
            attrs.get("custom:tenant_id") != tenant_id
            or attrs.get("custom:employee_id") != e.employee_id
        ):
            found.append(e.employee_id)
    return found


def _get_user(cognito: Any, pool_id: str, email: str) -> Any:
    try:
        return cognito.admin_get_user(UserPoolId=pool_id, Username=email)
    except cognito.exceptions.UserNotFoundException:
        return None


def upsert_users(
    cognito: Any,
    pool_id: str,
    seed: SeedData,
    password: str | None = None,
    group: str | None = None,
) -> UserResult:
    """Create or update one user per employee.

    A password is set only when one is given (the local loader); the onboarding
    workflow passes None, so users get no password and no message is sent. With a
    group name, every user is added to that (existing) group.
    """
    tenant_id = seed.tenant.tenant_id
    created = existing = 0
    for e in seed.employees:
        user = _get_user(cognito, pool_id, e.email)

        if user is None:
            cognito.admin_create_user(
                UserPoolId=pool_id,
                Username=e.email,
                MessageAction="SUPPRESS",
                UserAttributes=[
                    {"Name": "email", "Value": e.email},
                    {"Name": "email_verified", "Value": "true"},
                    {"Name": "name", "Value": e.name},
                    {"Name": "custom:tenant_id", "Value": tenant_id},
                    {"Name": "custom:employee_id", "Value": e.employee_id},
                    {"Name": "custom:role", "Value": e.role},
                ],
            )
            created += 1
        else:
            # tenant_id and employee_id are immutable in the pool; never reuse
            # a login that belongs to someone else.
            attrs = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
            for name, expected in (("tenant_id", tenant_id), ("employee_id", e.employee_id)):
                if attrs.get(f"custom:{name}") != expected:
                    raise SeedError(f"{e.employee_id}: user already exists with a different {name}")
            cognito.admin_update_user_attributes(
                UserPoolId=pool_id,
                Username=e.email,
                UserAttributes=[
                    {"Name": "email_verified", "Value": "true"},
                    {"Name": "name", "Value": e.name},
                    {"Name": "custom:role", "Value": e.role},
                ],
            )
            existing += 1

        if password is not None:
            cognito.admin_set_user_password(
                UserPoolId=pool_id, Username=e.email, Password=password, Permanent=True
            )
        if group is not None:
            cognito.admin_add_user_to_group(UserPoolId=pool_id, Username=e.email, GroupName=group)
    return UserResult(created=created, existing=existing)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m seed.load", description="Load a tenant.")
    parser.add_argument("tenant", help="folder name under seed/tenants, for example acme")
    parser.add_argument("--table", default=os.environ.get("AGENTIC_HR_TABLE_NAME"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--reset", action="store_true", help="delete the tenant's items first")
    parser.add_argument("--users", action="store_true", help="create or update Cognito users")
    args = parser.parse_args(argv)

    try:
        seed = load_seed(args.tenant)
        if not args.table:
            raise SeedError("set --table or AGENTIC_HR_TABLE_NAME")
        password = ""
        if args.users:
            if not args.user_pool_id:
                raise SeedError("set --user-pool-id or AGENTIC_HR_USER_POOL_ID to create users")
            password = os.environ.get(PASSWORD_ENV, "")
            if not password:
                raise SeedError(f"set {PASSWORD_ENV} to create users")
            if len(password) < MIN_PASSWORD_LENGTH:
                raise SeedError(f"{PASSWORD_ENV} must be at least {MIN_PASSWORD_LENGTH} characters")

        table = boto3.resource("dynamodb").Table(args.table)
        result = seed_table(table, seed, reset=args.reset)
        line = f"{args.tenant}: {result.written} items written, {result.unchanged} unchanged"
        if args.reset:
            line += f", {result.deleted} deleted first"
        print(line)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        budget = seed.tenant.budget_daily_tokens
        wrote = write_budget(table, args.tenant, budget, stamp)
        print(
            f"{args.tenant}: budget {budget} tokens a day ({'written' if wrote else 'unchanged'})"
        )

        if args.users:
            users = seed_users(boto3.client("cognito-idp"), args.user_pool_id, seed, password)
            print(f"{args.tenant}: {users.created} users created, {users.existing} already existed")
    except SeedError as exc:
        print(f"seed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
