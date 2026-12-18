"""Create the synthetic load tenants in dev.

    python -m loadtest.setup [--tenants 50]

Per tenant: items and balances (through seed.load), the BUDGET item, the
tenant-<id> group with two Cognito users (one employee, one manager) and the
handbook in the shared policy index. A rerun writes nothing new: items and vectors
are skipped when unchanged and users are only updated. The password comes from
AGENTIC_HR_DEMO_PASSWORD and is never printed; only counts are.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import boto3

from ingest.embed import Embedder, TitanEmbedder
from ingest.store import Document, ingest_document
from loadtest.tenants import TENANT_COUNT, LoadTenant, build_tenants
from seed.load import MIN_PASSWORD_LENGTH, PASSWORD_ENV, seed_table, upsert_users, write_budget
from seed.model import SeedError

WORKERS: Final = 8


def group_name(tenant_id: str) -> str:
    return f"tenant-{tenant_id}"


@dataclass(frozen=True)
class Clients:
    """AWS objects for one thread (boto3 resources are not thread-safe)."""

    table: Any
    cognito: Any
    vectors: Any


def aws_clients(table_name: str) -> Callable[[], Clients]:
    def make() -> Clients:
        session = boto3.session.Session()
        return Clients(
            table=session.resource("dynamodb").Table(table_name),
            cognito=session.client("cognito-idp"),
            vectors=session.client("s3vectors"),
        )

    return make


@dataclass(frozen=True)
class SetupResult:
    tenants: int
    items_written: int
    items_unchanged: int
    budgets_written: int
    users_created: int
    users_existing: int
    vectors_written: int
    handbooks_unchanged: int


def _ensure_group(cognito: Any, pool_id: str, tenant_id: str) -> str:
    group = group_name(tenant_id)
    try:
        cognito.get_group(UserPoolId=pool_id, GroupName=group)
    except cognito.exceptions.ResourceNotFoundException:
        cognito.create_group(
            UserPoolId=pool_id, GroupName=group, Description=f"Users of tenant {tenant_id}"
        )
    return group


def setup_tenant(
    tenant: LoadTenant,
    *,
    table: Any,
    cognito: Any,
    pool_id: str,
    password: str,
    vectors: Any,
    bucket: str,
    index: str,
    embedder: Embedder,
) -> SetupResult:
    seed = tenant.seed
    items = seed_table(table, seed)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    budget = write_budget(table, tenant.tenant_id, seed.tenant.budget_daily_tokens, stamp)
    group = _ensure_group(cognito, pool_id, tenant.tenant_id)
    users = upsert_users(cognito, pool_id, tenant.signin_seed, password=password, group=group)
    document = Document(
        tenant_id=tenant.tenant_id,
        name="handbook",
        title=f"{seed.tenant.name} handbook",
        markdown=tenant.handbook,
    )
    indexed = ingest_document(
        document, embedder=embedder, vectors=vectors, bucket=bucket, index=index, table=table
    )
    return SetupResult(
        tenants=1,
        items_written=items.written,
        items_unchanged=items.unchanged,
        budgets_written=budget,
        users_created=users.created,
        users_existing=users.existing,
        vectors_written=indexed.written,
        handbooks_unchanged=1 if indexed.status == "unchanged" else 0,
    )


def setup_all(
    tenants: Sequence[LoadTenant],
    *,
    make_clients: Callable[[], Clients],
    pool_id: str,
    password: str,
    bucket: str,
    index: str,
    embedder: Embedder,
    workers: int = WORKERS,
) -> SetupResult:
    local = threading.local()

    def one(tenant: LoadTenant) -> SetupResult:
        if not hasattr(local, "clients"):
            local.clients = make_clients()
        clients: Clients = local.clients
        return setup_tenant(
            tenant,
            table=clients.table,
            cognito=clients.cognito,
            pool_id=pool_id,
            password=password,
            vectors=clients.vectors,
            bucket=bucket,
            index=index,
            embedder=embedder,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, tenants))
    return SetupResult(
        tenants=len(results),
        items_written=sum(r.items_written for r in results),
        items_unchanged=sum(r.items_unchanged for r in results),
        budgets_written=sum(r.budgets_written for r in results),
        users_created=sum(r.users_created for r in results),
        users_existing=sum(r.users_existing for r in results),
        vectors_written=sum(r.vectors_written for r in results),
        handbooks_unchanged=sum(r.handbooks_unchanged for r in results),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loadtest.setup", description="Create load tenants.")
    parser.add_argument("--tenants", type=int, default=TENANT_COUNT)
    parser.add_argument("--table", default=os.environ.get("AGENTIC_HR_TABLE_NAME"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--bucket", default=os.environ.get("AGENTIC_HR_VECTOR_BUCKET"))
    parser.add_argument("--index", default=os.environ.get("AGENTIC_HR_POLICY_INDEX"))
    args = parser.parse_args(argv)
    for name in ("table", "user_pool_id", "bucket", "index"):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required")
    password = os.environ.get(PASSWORD_ENV, "")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"loadtest: set {PASSWORD_ENV} ({MIN_PASSWORD_LENGTH}+ characters)", file=sys.stderr)
        return 2
    if not 1 <= args.tenants <= TENANT_COUNT:
        parser.error(f"--tenants must be between 1 and {TENANT_COUNT}")

    try:
        r = setup_all(
            build_tenants(args.tenants),
            make_clients=aws_clients(args.table),
            pool_id=args.user_pool_id,
            password=password,
            bucket=args.bucket,
            index=args.index,
            embedder=TitanEmbedder(boto3.client("bedrock-runtime")),
        )
    except SeedError as exc:
        print(f"loadtest: {exc}", file=sys.stderr)
        return 2
    print(
        f"{r.tenants} tenants: {r.items_written} items written, {r.items_unchanged} unchanged, "
        f"{r.budgets_written} budgets written"
    )
    print(f"users: {r.users_created} created, {r.users_existing} already existed")
    print(f"vectors: {r.vectors_written} written, {r.handbooks_unchanged} handbooks unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
