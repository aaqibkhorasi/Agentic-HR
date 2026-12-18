"""Remove everything the load setup created.

    python -m loadtest.clean

Deletes the load tenants' vectors (found through their DOC# records), every
DynamoDB item whose partition key is TENANT#loadNN or starts with TENANT#loadNN#
(items, usage, audit, idempotency), the sign-in users and the tenant-loadNN
groups. Other tenants are never touched. A rerun finds nothing and prints zeros.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Attr

from ingest.store import vector_key
from loadtest.setup import group_name
from loadtest.tenants import TENANT_COUNT, TENANT_PREFIX, build_tenants, tenant_ids

_MAX_HANDBOOK_CHUNKS: Final = 100  # orphan sweep: well above the 36 chunks a handbook has
_BATCH: Final = 500


@dataclass(frozen=True)
class CleanResult:
    items_deleted: int
    vectors_deleted: int
    users_deleted: int
    groups_deleted: int


def _is_load_pk(pk: str, ids: frozenset[str]) -> bool:
    """True only for the generated tenants, so load00, load51 or loader are never matched."""
    tenant, _, _ = pk.removeprefix("TENANT#").partition("#")
    return pk.startswith("TENANT#") and tenant in ids


def _load_items(table: Any, ids: frozenset[str]) -> Iterator[dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "FilterExpression": Attr("PK").begins_with(f"TENANT#{TENANT_PREFIX}"),
        "ProjectionExpression": "#pk, #sk, doc_id, chunk_count",
        "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
    }
    while True:
        page = table.scan(**kwargs)
        for item in page["Items"]:
            if _is_load_pk(item["PK"], ids):
                yield item
        if "LastEvaluatedKey" not in page:
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _vector_keys(vectors: Any, bucket: str, index: str) -> Iterator[str]:
    kwargs: dict[str, Any] = {"vectorBucketName": bucket, "indexName": index}
    while True:
        page = vectors.list_vectors(**kwargs)
        for vector in page.get("vectors", []):
            yield str(vector["key"])
        if not page.get("nextToken"):
            return
        kwargs["nextToken"] = page["nextToken"]


def clean_items_and_vectors(table: Any, vectors: Any, bucket: str, index: str) -> tuple[int, int]:
    ids = frozenset(tenant_ids(TENANT_COUNT))
    items = list(_load_items(table, ids))
    # Vectors with no DOC record (a setup that stopped halfway) are swept too; deleting a key
    # that does not exist is harmless.
    keys: list[str] = [
        vector_key(f"{t}/handbook", n) for t in sorted(ids) for n in range(_MAX_HANDBOOK_CHUNKS)
    ]
    for item in items:
        if str(item["SK"]).startswith("DOC#"):
            doc_id = str(item["doc_id"])
            keys.extend(vector_key(doc_id, n) for n in range(int(item["chunk_count"])))
    keys = list(dict.fromkeys(keys))
    wanted = set(keys)
    deleted = sum(1 for k in _vector_keys(vectors, bucket, index) if k in wanted)
    for start in range(0, len(keys), _BATCH):
        batch_keys = keys[start : start + _BATCH]
        vectors.delete_vectors(vectorBucketName=bucket, indexName=index, keys=batch_keys)
    with table.batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
    return len(items), deleted


def clean_users(cognito: Any, pool_id: str, count: int = TENANT_COUNT) -> tuple[int, int]:
    users = groups = 0
    for tenant in build_tenants(count):
        for employee in tenant.signin_seed.employees:
            try:
                cognito.admin_delete_user(UserPoolId=pool_id, Username=employee.email)
                users += 1
            except cognito.exceptions.UserNotFoundException:
                pass
        try:
            cognito.delete_group(UserPoolId=pool_id, GroupName=group_name(tenant.tenant_id))
            groups += 1
        except cognito.exceptions.ResourceNotFoundException:
            pass
    return users, groups


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loadtest.clean", description="Remove load tenants.")
    parser.add_argument("--table", default=os.environ.get("AGENTIC_HR_TABLE_NAME"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--bucket", default=os.environ.get("AGENTIC_HR_VECTOR_BUCKET"))
    parser.add_argument("--index", default=os.environ.get("AGENTIC_HR_POLICY_INDEX"))
    args = parser.parse_args(argv)
    for name in ("table", "user_pool_id", "bucket", "index"):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required")

    items, vector_count = clean_items_and_vectors(
        boto3.resource("dynamodb").Table(args.table),
        boto3.client("s3vectors"),
        args.bucket,
        args.index,
    )
    users, groups = clean_users(boto3.client("cognito-idp"), args.user_pool_id)
    print(f"{items} items deleted, {vector_count} vectors deleted")
    print(f"{users} users deleted, {groups} groups deleted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
