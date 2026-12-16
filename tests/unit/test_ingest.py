"""Ingest against moto: vector records, reruns, stale chunks, tenant scope, command."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from ingest import run
from ingest.embed import DIMENSIONS, MODEL_ID, TitanEmbedder
from ingest.errors import IngestError
from ingest.store import (
    Document,
    build_vectors,
    doc_version,
    ingest_document,
)
from seed.model import load_handbook

REGION = "us-east-1"
BUCKET = "test-policy-vectors"
INDEX = "policy-chunks"
TABLE = "hr-agent"

THREE_SECTIONS = """# Test handbook

## 1 Leave

### 1.1 Vacation

Fifteen days a year.

### 1.2 Sick

Ten days a year.

### 1.3 Personal

Two days a year.
"""

TWO_SECTIONS = THREE_SECTIONS.split("### 1.3")[0]


class FakeEmbedder:
    """Deterministic vectors, with a count of calls."""

    model_id = "fake-model"

    def __init__(self, dimensions: int = DIMENSIONS) -> None:
        self.dimensions = dimensions
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        seed = hashlib.sha256(text.encode()).digest()
        return [seed[i % len(seed)] / 255 for i in range(self.dimensions)]


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield


@pytest.fixture
def vectors(aws: None) -> Any:
    client = boto3.client("s3vectors")
    client.create_vector_bucket(vectorBucketName=BUCKET)
    client.create_index(
        vectorBucketName=BUCKET,
        indexName=INDEX,
        dataType="float32",
        dimension=DIMENSIONS,
        distanceMetric="cosine",
    )
    return client


@pytest.fixture
def table(aws: None) -> Any:
    return boto3.resource("dynamodb").create_table(
        TableName=TABLE,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def doc(markdown: str = THREE_SECTIONS, tenant_id: str = "acme") -> Document:
    return Document(tenant_id=tenant_id, name="handbook", title="Test handbook", markdown=markdown)


def ingest(vectors: Any, table: Any, document: Document, embedder: Any, force: bool = False) -> Any:
    return ingest_document(
        document,
        embedder=embedder,
        vectors=vectors,
        bucket=BUCKET,
        index=INDEX,
        table=table,
        force=force,
    )


def stored(vectors: Any) -> dict[str, dict[str, Any]]:
    page = vectors.list_vectors(vectorBucketName=BUCKET, indexName=INDEX, returnMetadata=True)
    return {v["key"]: v["metadata"] for v in page["vectors"]}


def record(table: Any, tenant_id: str = "acme") -> dict[str, Any] | None:
    item: dict[str, Any] | None = table.get_item(
        Key={"PK": f"TENANT#{tenant_id}", "SK": "DOC#handbook"}
    ).get("Item")
    return item


# --- building vector records ---


def test_build_vectors_sets_key_and_metadata() -> None:
    from ingest.chunks import Chunk

    chunks = [Chunk("1.1", 0, "a"), Chunk("1.2", 1, "b")]
    records = build_vectors("acme", "acme/handbook", "v1", chunks, [[0.5] * 3, [0.25] * 3])

    assert [r["key"] for r in records] == ["acme/handbook#0000", "acme/handbook#0001"]
    assert records[1]["data"] == {"float32": [0.25] * 3}
    assert records[1]["metadata"] == {
        "tenant_id": "acme",
        "doc_id": "acme/handbook",
        "section": "1.2",
        "doc_version": "v1",
        "chunk_text": "b",
    }


def test_build_vectors_refuses_a_doc_of_another_tenant() -> None:
    from ingest.chunks import Chunk

    with pytest.raises(IngestError, match="does not belong to tenant acme"):
        build_vectors("acme", "acme2/handbook", "v1", [Chunk("1.1", 0, "a")], [[0.5]])


def test_build_vectors_needs_one_embedding_per_chunk() -> None:
    from ingest.chunks import Chunk

    with pytest.raises(IngestError, match="2 chunks but 1 embeddings"):
        build_vectors("acme", "acme/handbook", "v1", [Chunk("1.1", 0, "a")] * 2, [[0.5]])


@pytest.mark.parametrize("tenant_id", ["", "Acme", "acme/x", "a#b", "../acme", "a" * 65])
def test_document_rejects_unsafe_tenant_ids(tenant_id: str) -> None:
    with pytest.raises(IngestError, match="tenant_id"):
        doc(tenant_id=tenant_id)


def test_document_id_includes_tenant() -> None:
    assert doc().doc_id == "acme/handbook"


def test_version_depends_on_text_and_model() -> None:
    assert doc_version("a", "m1") == doc_version("a", "m1")
    assert doc_version("a", "m1") != doc_version("b", "m1")
    assert doc_version("a", "m1") != doc_version("a", "m2")
    assert len(doc_version("a", "m1")) == 16


# --- ingest_document ---


def test_ingest_writes_vectors_and_record(vectors: Any, table: Any) -> None:
    result = ingest(vectors, table, doc(), FakeEmbedder())

    assert (result.status, result.written, result.deleted) == ("ingested", 3, 0)
    found = stored(vectors)
    assert sorted(found) == [f"acme/handbook#000{i}" for i in range(3)]
    assert {m["tenant_id"] for m in found.values()} == {"acme"}
    assert [found[f"acme/handbook#000{i}"]["section"] for i in range(3)] == ["1.1", "1.2", "1.3"]
    assert found["acme/handbook#0001"]["chunk_text"].startswith(
        "Test handbook, section 1.2 Sick (Leave)"
    )
    rec = record(table)
    assert rec is not None
    assert rec["doc_id"] == "acme/handbook"
    assert rec["doc_version"] == result.doc_version
    assert rec["chunk_count"] == 3
    assert rec["embedding_model"] == "fake-model"
    assert rec["ingested_at"].endswith("Z")


def test_rerun_skips_embedding(vectors: Any, table: Any) -> None:
    ingest(vectors, table, doc(), FakeEmbedder())
    embedder = FakeEmbedder()

    result = ingest(vectors, table, doc(), embedder)

    assert (result.status, result.written, result.deleted) == ("unchanged", 0, 0)
    assert embedder.calls == 0


def test_force_reembeds(vectors: Any, table: Any) -> None:
    ingest(vectors, table, doc(), FakeEmbedder())
    embedder = FakeEmbedder()

    result = ingest(vectors, table, doc(), embedder, force=True)

    assert (result.status, result.written) == ("ingested", 3)
    assert embedder.calls == 3


def test_shorter_document_removes_stale_chunks(vectors: Any, table: Any) -> None:
    ingest(vectors, table, doc(), FakeEmbedder())

    result = ingest(vectors, table, doc(TWO_SECTIONS), FakeEmbedder())

    assert (result.written, result.deleted) == (2, 1)
    assert sorted(stored(vectors)) == ["acme/handbook#0000", "acme/handbook#0001"]
    assert {m["doc_version"] for m in stored(vectors).values()} == {result.doc_version}
    rec = record(table)
    assert rec is not None
    assert rec["chunk_count"] == 2


def test_tenants_stay_apart(vectors: Any, table: Any) -> None:
    ingest(vectors, table, doc(), FakeEmbedder())
    before = stored(vectors)

    ingest(vectors, table, doc(TWO_SECTIONS, tenant_id="acme-2"), FakeEmbedder())
    ingest(vectors, table, doc(TWO_SECTIONS, tenant_id="acme-2"), FakeEmbedder(), force=True)

    after = stored(vectors)
    assert {k: v for k, v in after.items() if k.startswith("acme/")} == before
    assert sorted(k for k in after if k.startswith("acme-2/")) == [
        "acme-2/handbook#0000",
        "acme-2/handbook#0001",
    ]
    assert {after[k]["tenant_id"] for k in after if k.startswith("acme-2/")} == {"acme-2"}
    acme_rec = record(table)
    assert acme_rec is not None
    assert acme_rec["chunk_count"] == 3


def test_wrong_embedding_size_writes_nothing(vectors: Any, table: Any) -> None:
    with pytest.raises(IngestError, match="embedding has 3 values, expected 1024"):
        ingest(vectors, table, doc(), FakeEmbedder(dimensions=3))

    assert stored(vectors) == {}
    assert record(table) is None


def test_acme_handbook_is_36_chunks(vectors: Any, table: Any) -> None:
    acme = Document("acme", "handbook", "Acme Corp handbook", load_handbook("acme"))

    result = ingest(vectors, table, acme, FakeEmbedder())

    assert result.written == 36
    assert len(stored(vectors)) == 36


# --- Titan embedder ---


class StubBedrock:
    def __init__(self, length: int = DIMENSIONS) -> None:
        self.length = length
        self.requests: list[dict[str, Any]] = []

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(kwargs)
        body = json.dumps({"embedding": [0.1] * self.length, "inputTextTokenCount": 4})
        return {"body": io.BytesIO(body.encode())}


def test_titan_request() -> None:
    bedrock = StubBedrock()

    vector = TitanEmbedder(bedrock).embed("How many sick days?")

    assert len(vector) == DIMENSIONS
    [request] = bedrock.requests
    assert request["modelId"] == MODEL_ID == "amazon.titan-embed-text-v2:0"
    assert json.loads(request["body"]) == {
        "inputText": "How many sick days?",
        "dimensions": 1024,
        "normalize": True,
    }


def test_titan_rejects_wrong_size() -> None:
    with pytest.raises(IngestError, match="embedding has 8 values, expected 1024"):
        TitanEmbedder(StubBedrock(length=8)).embed("x")


# --- command ---


@pytest.fixture
def fake_titan(monkeypatch: pytest.MonkeyPatch) -> FakeEmbedder:
    embedder = FakeEmbedder()
    monkeypatch.setattr(run, "make_embedder", lambda: embedder)
    return embedder


def main(*args: str) -> int:
    return run.main([*args, "--bucket", BUCKET, "--index", INDEX, "--table", TABLE])


def test_main_ingests_acme(
    vectors: Any, table: Any, fake_titan: FakeEmbedder, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main("acme") == 0
    assert "acme/handbook: 36 chunks written, 0 stale deleted" in capsys.readouterr().out

    assert main("acme") == 0
    assert "acme/handbook: unchanged" in capsys.readouterr().out
    assert fake_titan.calls == 36


def test_main_rejects_unknown_tenant(
    vectors: Any, table: Any, fake_titan: FakeEmbedder, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main("../acme") == 2
    assert "ingest:" in capsys.readouterr().err
    assert stored(vectors) == {}


def test_main_needs_settings(
    aws: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("AGENTIC_HR_VECTOR_BUCKET", "AGENTIC_HR_POLICY_INDEX", "AGENTIC_HR_TABLE_NAME"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit):
        run.main(["acme", "--bucket", BUCKET])
    assert "--index" in capsys.readouterr().err
