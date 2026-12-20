"""Offboard a whole tenant and return a verification report (operator-started only).

Input {"tenant_id", "confirm_tenant_id"}. Runs on its own admin role: the table Scan below is
the only Scan in the system, because LeadingKeys cannot scope a Scan.

Not found: no table item, no Cognito user and no bundle object means the status is
"not_found", no report is written and the state machine fails.

Refused, with no change, unless confirm_tenant_id equals tenant_id, the id is well formed and
the tenant is not in PROTECTED_TENANTS (comma-separated env var, entries lowercased). The list is
required: a missing or empty list refuses everything (reason protected_list_missing).

Order of work (every step is safe to run again after a failure):
1. Cognito: disable, sign out globally and delete every user whose custom:tenant_id is exactly
   the tenant (ListUsers cannot filter on custom attributes, so every page is read); group
   members with another or no tenant attribute are skipped and counted; then delete the group.
2. Vectors: the keys come from the tenant's DOC# items (doc_id and chunk_count); a doc_id that
   does not start with "<tenant_id>/" is skipped and counted.
3. S3: every object version and delete marker under tenants/<tenant_id>/ in the bundle bucket
   (it is versioned; the trailing slash keeps
   a tenant whose id starts with this one untouched). Earlier reports are kept.
4. Table: every item whose PK is TENANT#<t> or starts with TENANT#<t>#, found by a paginated
   consistent Scan. The META item goes last of all, so a rerun still knows the tenant, and the
   DOC# items stay until the vectors are gone. Index items vanish with their base items.
5. Verification: every store is read again. `verified` is true only when all are empty.
6. The report is written to the bundle bucket under offboarding-reports/<tenant_id>/.

The report holds counts and check results only: no emails, names or employee ids.

Limits (data this step cannot reach): workflow execution history, log groups (short
retention), notifications already delivered, and table backups.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import boto3

from tools.shared.logs import log_event
from tools.shared.tenant_data import valid_tenant_id

TOOL: Final = "offboard-tenant"
REPORT_PREFIX: Final = "offboarding-reports"
_VECTOR_BATCH: Final = 500  # DeleteVectors and GetVectors limit
_WRITE_BATCH: Final = 25  # BatchWriteItem limit
_S3_BATCH: Final = 1000  # DeleteObjects limit
_UNPROCESSED_TRIES: Final = 8
_BACKOFF_START: Final = 0.05  # seconds, doubled each try
_BACKOFF_CAP: Final = 5.0


def _sleep(seconds: float) -> None:
    """The wait between tries; tests replace it."""
    time.sleep(seconds)


REASON_CONFIRM: Final = "confirm_tenant_id does not match tenant_id"
REASON_PROTECTED: Final = "tenant is protected and cannot be offboarded"
REASON_PROTECTED_MISSING: Final = "protected_list_missing"

_PARTITION_KINDS: Final = {
    "EMP": {"REQ": "requests", "BAL": "balances", "TICKET": "tickets"},
    "AUDIT": {},
    "IDEM": {},
    "NUDGE": {},
}
_TENANT_KINDS: Final = {
    "META": "tenant_record",
    "DOC": "documents",
    "EMP": "employees",
    "CONFIRM": "confirmations",
}


@dataclass(frozen=True)
class Config:
    pool_id: str
    bundle_bucket: str
    vector_bucket: str
    policy_index: str
    protected: frozenset[str]


def config_from_env() -> Config:
    return Config(
        pool_id=os.environ["USER_POOL_ID"],
        bundle_bucket=os.environ["BUNDLE_BUCKET"],
        vector_bucket=os.environ["VECTOR_BUCKET"],
        policy_index=os.environ["POLICY_INDEX"],
        protected=frozenset(
            t.strip().lower()
            for t in os.environ.get("PROTECTED_TENANTS", "").split(",")
            if t.strip()
        ),
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


def _batches[T](items: list[T], size: int) -> list[list[T]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


# --- Cognito -------------------------------------------------------------------------------


def _group(tenant_id: str) -> str:
    return f"tenant-{tenant_id}"


def _attrs(user: dict[str, Any]) -> dict[str, str]:
    return {a["Name"]: a["Value"] for a in user.get("Attributes", [])}


def _tenant_users(cognito: Any, pool_id: str, tenant_id: str) -> tuple[list[str], int]:
    """(usernames whose custom:tenant_id is exactly the tenant, count of foreign group members).

    The attribute is the only test: a member of the tenant's group with another tenant's id, or
    none, is left alone and counted.
    """
    found: set[str] = set()
    kwargs: dict[str, Any] = {"UserPoolId": pool_id}
    while True:
        page = cognito.list_users(**kwargs)
        for user in page["Users"]:
            if _attrs(user).get("custom:tenant_id") == tenant_id:
                found.add(user["Username"])
        token = page.get("PaginationToken")
        if not token:
            break
        kwargs["PaginationToken"] = token
    skipped: set[str] = set()
    members: dict[str, Any] = {"UserPoolId": pool_id, "GroupName": _group(tenant_id)}
    while True:
        try:
            page = cognito.list_users_in_group(**members)
        except cognito.exceptions.ResourceNotFoundException:
            break
        for user in page["Users"]:
            if user["Username"] not in found and _attrs(user).get("custom:tenant_id") != tenant_id:
                skipped.add(user["Username"])
        token = page.get("NextToken")
        if not token:
            break
        members["NextToken"] = token
    return sorted(found), len(skipped)


def _group_exists(cognito: Any, pool_id: str, tenant_id: str) -> bool:
    try:
        cognito.get_group(UserPoolId=pool_id, GroupName=_group(tenant_id))
    except cognito.exceptions.ResourceNotFoundException:
        return False
    return True


def _delete_users(cognito: Any, pool_id: str, tenant_id: str) -> tuple[int, int]:
    """Cut off access for every user first, then delete them and the group."""
    usernames, skipped = _tenant_users(cognito, pool_id, tenant_id)
    for username in usernames:
        try:
            cognito.admin_disable_user(UserPoolId=pool_id, Username=username)
            cognito.admin_user_global_sign_out(UserPoolId=pool_id, Username=username)
        except cognito.exceptions.UserNotFoundException:
            continue
    for username in usernames:
        try:
            cognito.admin_delete_user(UserPoolId=pool_id, Username=username)
        except cognito.exceptions.UserNotFoundException:
            continue
    with contextlib.suppress(cognito.exceptions.ResourceNotFoundException):
        cognito.delete_group(UserPoolId=pool_id, GroupName=_group(tenant_id))
    return len(usernames), skipped


# --- Table scan and vectors ---------------------------------------------------------------


def _scan(table: Any, tenant_id: str) -> list[dict[str, Any]]:
    """Every item of the tenant: PK is TENANT#t or starts with TENANT#t# (keys only)."""
    kwargs: dict[str, Any] = {
        "FilterExpression": "PK = :p OR begins_with(PK, :prefix)",
        "ExpressionAttributeValues": {
            ":p": f"TENANT#{tenant_id}",
            ":prefix": f"TENANT#{tenant_id}#",
        },
        "ProjectionExpression": "PK, SK, chunk_count, doc_id",
        "ConsistentRead": True,
    }
    items: list[dict[str, Any]] = []
    while True:
        page = table.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _vector_keys(items: list[dict[str, Any]], tenant_id: str) -> tuple[list[str], int]:
    """Keys as ingest writes them (<doc_id>#<chunk_no:04d>) and the count of DOC# items skipped.

    The index is shared by all tenants, so a doc_id that does not start with "<tenant>/" (or a
    missing one) is skipped, never deleted.
    """
    keys: list[str] = []
    skipped = 0
    for item in items:
        if item["PK"] == f"TENANT#{tenant_id}" and str(item["SK"]).startswith("DOC#"):
            doc_id = item.get("doc_id")
            if not isinstance(doc_id, str) or not doc_id.startswith(f"{tenant_id}/"):
                skipped += 1
                continue
            keys.extend(f"{doc_id}#{n:04d}" for n in range(int(item.get("chunk_count", 0))))
    return keys, skipped


def _delete_vectors(vectors: Any, cfg: Config, keys: list[str]) -> None:
    for batch in _batches(keys, _VECTOR_BATCH):
        vectors.delete_vectors(
            vectorBucketName=cfg.vector_bucket, indexName=cfg.policy_index, keys=batch
        )


def _vectors_left(vectors: Any, cfg: Config, keys: list[str]) -> int:
    left = 0
    for batch in _batches(keys, _VECTOR_BATCH):
        found = vectors.get_vectors(
            vectorBucketName=cfg.vector_bucket, indexName=cfg.policy_index, keys=batch
        )
        left += len(found.get("vectors", []))
    return left


# --- S3 ------------------------------------------------------------------------------------


def _bundle_prefix(tenant_id: str) -> str:
    return f"tenants/{tenant_id}/"


def _s3_versions(s3: Any, bucket: str, prefix: str) -> list[dict[str, str]]:
    """Every object version and delete marker under the prefix (the bucket is versioned)."""
    found: list[dict[str, str]] = []
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
    while True:
        page = s3.list_object_versions(**kwargs)
        for entry in (*page.get("Versions", []), *page.get("DeleteMarkers", [])):
            found.append({"Key": entry["Key"], "VersionId": entry["VersionId"]})
        if not page.get("IsTruncated"):
            return found
        kwargs["KeyMarker"] = page["NextKeyMarker"]
        if page.get("NextVersionIdMarker"):
            kwargs["VersionIdMarker"] = page["NextVersionIdMarker"]
        else:
            kwargs.pop("VersionIdMarker", None)


def _delete_versions(s3: Any, bucket: str, versions: list[dict[str, str]]) -> None:
    for batch in _batches(versions, _S3_BATCH):
        result = s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
        if result.get("Errors"):
            raise RuntimeError(f"{len(result['Errors'])} object versions could not be deleted")


# --- Table ---------------------------------------------------------------------------------


def _kind(item: dict[str, Any], tenant_id: str) -> str:
    pk, sk = str(item["PK"]), str(item["SK"])
    sk_head = sk.split("#")[0]
    if pk == f"TENANT#{tenant_id}":
        return _TENANT_KINDS.get(sk_head, "other")
    segment = pk.removeprefix(f"TENANT#{tenant_id}#").split("#")[0]
    if segment in _PARTITION_KINDS:
        return (
            _PARTITION_KINDS[segment].get(sk_head)
            or {
                "EMP": "other",
                "AUDIT": "audit",
                "IDEM": "idempotency",
                "NUDGE": "nudges",
            }[segment]
        )
    return "other"


def _delete_items(table: Any, items: list[dict[str, Any]]) -> None:
    """BatchWriteItem in chunks of 25; UnprocessedItems are sent again with a growing wait."""
    client = table.meta.client
    for chunk in _batches(items, _WRITE_BATCH):
        pending: list[dict[str, Any]] = [
            {"DeleteRequest": {"Key": {"PK": i["PK"], "SK": i["SK"]}}} for i in chunk
        ]
        for attempt in range(_UNPROCESSED_TRIES):
            if attempt:
                wait = min(_BACKOFF_CAP, _BACKOFF_START * 2 ** (attempt - 1))
                _sleep(wait * random.uniform(0.5, 1.0))  # noqa: S311
            response = client.batch_write_item(RequestItems={table.name: pending})
            pending = response.get("UnprocessedItems", {}).get(table.name, [])
            if not pending:
                break
        else:
            raise RuntimeError("table items were left unprocessed")


def _delete_table_items(table: Any, items: list[dict[str, Any]], tenant_id: str) -> None:
    """Everything but META first, META last of all."""
    meta_pk = f"TENANT#{tenant_id}"
    meta = [i for i in items if i["PK"] == meta_pk and i["SK"] == "META"]
    rest = [i for i in items if not (i["PK"] == meta_pk and i["SK"] == "META")]
    _delete_items(table, rest)
    _delete_items(table, meta)


# --- Entry points --------------------------------------------------------------------------


def _refused(tenant_id: str, reason: str) -> dict[str, Any]:
    log_event("tenant_offboarding_refused", tenant_id=tenant_id, reason=reason)
    return {"tenant_id": tenant_id, "status": "refused", "reason": reason, "verified": False}


def offboard_tenant(
    table: Any,
    cognito: Any,
    s3: Any,
    vectors: Any,
    cfg: Config,
    tenant_id: str,
    confirm_tenant_id: str,
    now: datetime,
) -> dict[str, Any]:
    if not valid_tenant_id(tenant_id):
        raise ValueError("tenant_id is not a valid tenant id")
    if not cfg.protected:
        return _refused(tenant_id, REASON_PROTECTED_MISSING)
    if confirm_tenant_id != tenant_id:
        return _refused(tenant_id, REASON_CONFIRM)
    if tenant_id.lower() in cfg.protected:
        return _refused(tenant_id, REASON_PROTECTED)

    # 1. Users and group.
    users, skipped_users = _delete_users(cognito, cfg.pool_id, tenant_id)

    # 2. Vectors, from the DOC# items, which stay in the table until the vectors are gone.
    items = _scan(table, tenant_id)
    first_items = len(items)
    vector_keys, skipped_docs = _vector_keys(items, tenant_id)
    _delete_vectors(vectors, cfg, vector_keys)

    # 3. The tenant's bundle objects.
    prefix = _bundle_prefix(tenant_id)
    objects = _s3_versions(s3, cfg.bundle_bucket, prefix)
    _delete_versions(s3, cfg.bundle_bucket, objects)

    # 4. Table items, META last. Read again: items may have been added since the first read.
    items = _scan(table, tenant_id)
    late_keys, _ = _vector_keys(items, tenant_id)
    already = set(vector_keys)
    late_keys = [k for k in late_keys if k not in already]
    _delete_vectors(vectors, cfg, late_keys)  # a DOC item added since the first read
    vector_keys = vector_keys + late_keys
    table_counts: dict[str, int] = {}
    for item in items:
        kind = _kind(item, tenant_id)
        table_counts[kind] = table_counts.get(kind, 0) + 1
    _delete_table_items(table, items, tenant_id)

    # 5. Verify by reading everything again.
    checks = {
        "cognito_users_gone": not _tenant_users(cognito, cfg.pool_id, tenant_id)[0],
        "cognito_group_gone": not _group_exists(cognito, cfg.pool_id, tenant_id),
        "vectors_gone": _vectors_left(vectors, cfg, vector_keys) == 0,
        "s3_prefix_empty": not _s3_versions(s3, cfg.bundle_bucket, prefix),
        "table_empty": not _scan(table, tenant_id),
    }
    found = bool(first_items or users or objects or table_counts)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    report: dict[str, Any] = {
        "tenant_id": tenant_id,
        "status": "offboarded" if found else "not_found",
        "finished_at": now.isoformat(timespec="seconds"),
        "deleted": {
            "cognito_users": users,
            "vectors": len(vector_keys),
            "s3_objects": len(objects),  # versions and delete markers
            "table_items": sum(table_counts.values()),
            "table_items_by_kind": dict(sorted(table_counts.items())),
        },
        "skipped_foreign_users": skipped_users,
        "skipped_foreign_documents": skipped_docs,
        "vector_keys_checked": len(vector_keys),
        "checks": checks,
        "verified": all(checks.values()),
    }

    if not found:  # a wrong id: nothing was deleted, so no report is written
        log_event("tenant_not_found", tenant_id=tenant_id)
        return report

    # 6. The report (counts only) goes to the bundle bucket, outside the deleted prefix. If the
    #    write fails the counts would be lost, so they are logged first (counts only).
    report_key = f"{REPORT_PREFIX}/{tenant_id}/{stamp}.json"
    try:
        s3.put_object(
            Bucket=cfg.bundle_bucket,
            Key=report_key,
            Body=json.dumps(report, sort_keys=True).encode(),
            ContentType="application/json",
        )
    except Exception:
        log_event(
            "tenant_report_write_failed",
            tenant_id=tenant_id,
            report_key=report_key,
            deleted=report["deleted"],
            checks=checks,
            verified=report["verified"],
        )
        raise
    report["report_key"] = report_key
    log_event("tenant_offboarded", tenant_id=tenant_id, verified=report["verified"])
    return report


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    tenant_id = event.get("tenant_id")
    confirm = event.get("confirm_tenant_id")
    if not isinstance(tenant_id, str) or not valid_tenant_id(tenant_id):
        raise ValueError("tenant_id is required and must be a valid tenant id")
    if not isinstance(confirm, str):
        raise ValueError("confirm_tenant_id is required")
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return offboard_tenant(
        table,
        boto3.client("cognito-idp"),
        boto3.client("s3"),
        boto3.client("s3vectors"),
        config_from_env(),
        tenant_id,
        confirm,
        utc_now(),
    )
