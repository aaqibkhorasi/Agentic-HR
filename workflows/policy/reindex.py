"""Re-index one tenant's handbook, started by the admin API after an upload.

Event: {"tenant_id": "<id>", "version_id": "<S3 version id>"}. Reads exactly that version of
s3://$BUNDLE_BUCKET/tenants/<tenant_id>/handbook.md, takes the tenant's name from its META item
and runs the same ingest the onboarding step runs. A rerun with an unchanged handbook makes no
embedding calls (status "unchanged").

Environment: BUNDLE_BUCKET, TABLE_NAME, VECTOR_BUCKET, POLICY_INDEX.
"""

from __future__ import annotations

from typing import Any, Final

from botocore.exceptions import ClientError

from ingest.errors import IngestError
from ingest.store import Document, ingest_document
from tools.shared.logs import log_event
from tools.shared.tenant_data import valid_tenant_id
from workflows.onboarding import steps
from workflows.onboarding.steps import BundleError, InvalidTenantIdError, TenantNotFoundError

NAME: Final = "handbook"
MAX_VERSION_ID: Final = 1024
MISSING: Final = frozenset({"NoSuchKey", "NoSuchVersion", "InvalidArgument"})


def _read_version(tenant_id: str, version_id: str) -> str:
    s3 = steps.s3_client()
    try:
        body = s3.get_object(
            Bucket=steps._env("BUNDLE_BUCKET"),
            Key=f"tenants/{tenant_id}/handbook.md",
            VersionId=version_id,
        )["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in MISSING:
            raise
        raise BundleError("handbook version is missing") from exc
    try:
        return str(body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BundleError("handbook is not valid UTF-8") from exc


def reindex(tenant_id: str, version_id: str) -> dict[str, Any]:
    table = steps.table_resource()
    meta = table.get_item(Key={"PK": f"TENANT#{tenant_id}", "SK": "META"}, ConsistentRead=True).get(
        "Item"
    )
    if meta is None:
        raise TenantNotFoundError("tenant record is missing")
    document = Document(
        tenant_id=tenant_id,
        name=NAME,
        title=f"{meta['name']} handbook",
        markdown=_read_version(tenant_id, version_id),
    )
    try:
        result = ingest_document(
            document,
            embedder=steps.embedder(),
            vectors=steps.vectors_client(),
            bucket=steps._env("VECTOR_BUCKET"),
            index=steps._env("POLICY_INDEX"),
            table=table,
        )
    except IngestError as exc:
        raise BundleError(str(exc)) from exc
    return {
        "doc_id": result.doc_id,
        "status": result.status,
        "written": result.written,
        "deleted": result.deleted,
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    tenant_id = event.get("tenant_id") if isinstance(event, dict) else None
    if not isinstance(tenant_id, str) or not valid_tenant_id(tenant_id):
        raise InvalidTenantIdError("tenant_id is invalid")
    version_id = event.get("version_id")
    if not isinstance(version_id, str) or not 0 < len(version_id) <= MAX_VERSION_ID:
        raise BundleError("version_id is invalid")
    output = reindex(tenant_id, version_id)
    log_event("policy_reindex", tenant_id=tenant_id, **output)
    return output
