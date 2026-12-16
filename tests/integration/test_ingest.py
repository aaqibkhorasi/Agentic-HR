"""Ingest against the deployed dev stack with real Titan embeddings.

Run with `make test-integration`. Uses a fresh synthetic tenant and deletes
its vectors and document record afterwards. Makes a handful of small Bedrock
embedding calls.
"""

import os
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest

from ingest.embed import TitanEmbedder
from ingest.store import Document, ingest_document, vector_key

pytestmark = pytest.mark.integration

BUCKET = os.environ.get("AGENTIC_HR_VECTOR_BUCKET", "")
INDEX = os.environ.get("AGENTIC_HR_POLICY_INDEX", "")
TABLE = os.environ.get("AGENTIC_HR_TABLE_NAME", "")

HANDBOOK = """# Test handbook

## 1 Time off

### 1.1 Vacation

Full-time employees earn fifteen days of paid vacation each calendar year.
Vacation must be approved by your manager before you book travel.

### 1.2 Sick leave

You get ten paid sick days a year for illness, injury or medical appointments.
Tell your manager before the start of your shift if you are unwell.

### 1.3 Remote work

You may work from home up to three days a week with your manager's agreement.
"""

SHORTER = HANDBOOK.split("### 1.3")[0]


@pytest.fixture(scope="module", autouse=True)
def _require_dev_stack() -> None:
    if not (BUCKET and INDEX and TABLE):
        pytest.skip("set AGENTIC_HR_VECTOR_BUCKET, AGENTIC_HR_POLICY_INDEX, AGENTIC_HR_TABLE_NAME")


@pytest.fixture(scope="module")
def s3v() -> Any:
    return boto3.client("s3vectors")


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb").Table(TABLE)


@pytest.fixture(scope="module")
def titan() -> TitanEmbedder:
    return TitanEmbedder(boto3.client("bedrock-runtime"))


@pytest.fixture
def tenant_id(s3v: Any, table: Any) -> Iterator[str]:
    tenant = f"it-{uuid.uuid4().hex[:10]}"
    yield tenant
    keys = [vector_key(f"{tenant}/handbook", n) for n in range(3)]
    s3v.delete_vectors(vectorBucketName=BUCKET, indexName=INDEX, keys=keys)
    table.delete_item(Key={"PK": f"TENANT#{tenant}", "SK": "DOC#handbook"})


def ingest(tenant_id: str, markdown: str, s3v: Any, table: Any, titan: TitanEmbedder) -> Any:
    return ingest_document(
        Document(tenant_id, "handbook", "Test handbook", markdown),
        embedder=titan,
        vectors=s3v,
        bucket=BUCKET,
        index=INDEX,
        table=table,
    )


def test_ingested_handbook_answers_a_question(
    tenant_id: str, s3v: Any, table: Any, titan: TitanEmbedder
) -> None:
    result = ingest(tenant_id, HANDBOOK, s3v, table, titan)
    assert (result.status, result.written) == ("ingested", 3)

    hits = s3v.query_vectors(
        vectorBucketName=BUCKET,
        indexName=INDEX,
        queryVector={"float32": titan.embed("How many sick days do I get?")},
        topK=3,
        filter={"tenant_id": tenant_id},
        returnMetadata=True,
    )["vectors"]

    assert len(hits) == 3
    assert {h["metadata"]["tenant_id"] for h in hits} == {tenant_id}
    assert hits[0]["metadata"]["section"] == "1.2"
    assert hits[0]["metadata"]["chunk_text"].startswith("Test handbook, section 1.2 Sick leave")


def test_rerun_and_shorter_version(
    tenant_id: str, s3v: Any, table: Any, titan: TitanEmbedder
) -> None:
    ingest(tenant_id, HANDBOOK, s3v, table, titan)
    assert ingest(tenant_id, HANDBOOK, s3v, table, titan).status == "unchanged"

    result = ingest(tenant_id, SHORTER, s3v, table, titan)

    assert (result.written, result.deleted) == (2, 1)
    keys = [vector_key(f"{tenant_id}/handbook", n) for n in range(3)]
    found = s3v.get_vectors(vectorBucketName=BUCKET, indexName=INDEX, keys=keys)["vectors"]
    assert sorted(v["key"] for v in found) == keys[:2]
    record = table.get_item(Key={"PK": f"TENANT#{tenant_id}", "SK": "DOC#handbook"})["Item"]
    assert record["chunk_count"] == 2
