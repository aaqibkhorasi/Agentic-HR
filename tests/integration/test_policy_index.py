"""Checks the deployed policy vector index: settings and tenant filtering.

Run with `make test-integration`. Uses hand-made vectors (no embedding calls)
for two fresh synthetic tenants and deletes every vector it wrote afterwards.
"""

import os
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest

pytestmark = pytest.mark.integration

BUCKET = os.environ.get("AGENTIC_HR_VECTOR_BUCKET", "")
INDEX = os.environ.get("AGENTIC_HR_POLICY_INDEX", "")
DIMENSION = 1024


@pytest.fixture(scope="module", autouse=True)
def _require_dev_stack() -> None:
    if not (BUCKET and INDEX):
        pytest.skip("set AGENTIC_HR_VECTOR_BUCKET and AGENTIC_HR_POLICY_INDEX")


@pytest.fixture(scope="module")
def s3v() -> Any:
    return boto3.client("s3vectors")


def unit_vector(axis: int, lean: int | None = None) -> list[float]:
    """A vector pointing along one axis, optionally leaning a little toward another."""
    v = [0.0] * DIMENSION
    v[axis] = 1.0
    if lean is not None:
        v[lean] = 0.3
    return v


@pytest.fixture
def tenants(s3v: Any) -> Iterator[tuple[str, str, list[str]]]:
    """Two synthetic tenant ids and a list the test appends its vector keys to."""
    run = uuid.uuid4().hex[:10]
    keys: list[str] = []
    yield f"it-{run}-a", f"it-{run}-b", keys
    if keys:
        s3v.delete_vectors(vectorBucketName=BUCKET, indexName=INDEX, keys=keys)


def put_chunk(
    s3v: Any, keys: list[str], tenant_id: str, chunk_no: int, vector: list[float], text: str
) -> str:
    doc_id = f"{tenant_id}:handbook"
    key = f"{doc_id}#{chunk_no}"
    s3v.put_vectors(
        vectorBucketName=BUCKET,
        indexName=INDEX,
        vectors=[
            {
                "key": key,
                "data": {"float32": vector},
                "metadata": {
                    "tenant_id": tenant_id,
                    "doc_id": doc_id,
                    "section": "pto",
                    "doc_version": "1",
                    "chunk_text": text,
                },
            }
        ],
    )
    keys.append(key)
    return key


def query(s3v: Any, vector: list[float], tenant_id: str) -> list[dict[str, Any]]:
    response = s3v.query_vectors(
        vectorBucketName=BUCKET,
        indexName=INDEX,
        queryVector={"float32": vector},
        topK=5,
        filter={"tenant_id": {"$eq": tenant_id}},
        returnMetadata=True,
        returnDistance=True,
    )
    return list(response["vectors"])


def test_index_settings(s3v: Any) -> None:
    index = s3v.get_index(vectorBucketName=BUCKET, indexName=INDEX)["index"]
    assert index["dimension"] == DIMENSION
    assert index["distanceMetric"] == "cosine"
    assert index["dataType"] == "float32"
    assert index["metadataConfiguration"]["nonFilterableMetadataKeys"] == ["chunk_text"]

    bucket = s3v.get_vector_bucket(vectorBucketName=BUCKET)["vectorBucket"]
    assert bucket["encryptionConfiguration"]["sseType"] == "aws:kms"


def test_query_returns_only_own_tenant(s3v: Any, tenants: tuple[str, str, list[str]]) -> None:
    tenant_a, tenant_b, keys = tenants
    own = put_chunk(s3v, keys, tenant_a, 1, unit_vector(0, lean=1), "Acme gives 20 days of PTO.")
    # The other tenant's chunk is an exact match for the query vector.
    put_chunk(s3v, keys, tenant_b, 1, unit_vector(0), "Other Co gives 30 days of PTO.")

    results = query(s3v, unit_vector(0), tenant_a)

    assert [r["key"] for r in results] == [own]
    assert results[0]["metadata"]["tenant_id"] == tenant_a


def test_chunk_text_comes_back(s3v: Any, tenants: tuple[str, str, list[str]]) -> None:
    tenant_a, _, keys = tenants
    put_chunk(s3v, keys, tenant_a, 1, unit_vector(5), "Requests need 2 weeks of notice.")

    results = query(s3v, unit_vector(5), tenant_a)

    assert results[0]["metadata"]["chunk_text"] == "Requests need 2 weeks of notice."
    assert results[0]["distance"] == pytest.approx(0.0, abs=1e-4)


def test_unknown_tenant_gets_nothing(s3v: Any, tenants: tuple[str, str, list[str]]) -> None:
    tenant_a, tenant_b, keys = tenants
    put_chunk(s3v, keys, tenant_a, 1, unit_vector(7), "Acme holiday list.")

    assert query(s3v, unit_vector(7), tenant_b) == []
