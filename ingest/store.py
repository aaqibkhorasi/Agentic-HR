"""Write a tenant's policy document into the shared vector index.

Every vector record is built in build_vectors and nowhere else, so every
record carries the tenant_id of the document it came from. search_policy
filters on that tenant_id; IAM cannot, so this is the guard.

A document record in DynamoDB (TENANT#<tenant_id> / DOC#<name>) remembers the
version and chunk count written last. It is how a rerun skips Bedrock when
nothing changed, and how chunks left over from a longer version are found:
S3 Vectors cannot list keys by prefix. The record is written last, so a run
that fails halfway is finished by the next one.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from ingest.chunks import Chunk, chunk_sections
from ingest.embed import Embedder, check_size
from ingest.errors import IngestError
from ingest.markdown import parse_sections

_SAFE_ID: Final = re.compile(r"[a-z0-9-]{1,64}")  # same rule as the access-token trigger
_BATCH: Final = 500  # PutVectors and DeleteVectors limit


@dataclass(frozen=True)
class Document:
    tenant_id: str
    name: str
    title: str
    markdown: str

    def __post_init__(self) -> None:
        if not _SAFE_ID.fullmatch(self.tenant_id):
            raise IngestError(f"tenant_id is invalid: {self.tenant_id!r}")
        if not _SAFE_ID.fullmatch(self.name):
            raise IngestError(f"document name is invalid: {self.name!r}")

    @property
    def doc_id(self) -> str:
        # Tenant ids cannot contain "/", so two tenants' doc ids never collide.
        return f"{self.tenant_id}/{self.name}"


@dataclass(frozen=True)
class IngestResult:
    doc_id: str
    doc_version: str
    status: Literal["ingested", "unchanged"]
    written: int
    deleted: int


def doc_version(markdown: str, model_id: str) -> str:
    return hashlib.sha256(f"{model_id}\n{markdown}".encode()).hexdigest()[:16]


def vector_key(doc_id: str, chunk_no: int) -> str:
    return f"{doc_id}#{chunk_no:04d}"


def build_vectors(
    tenant_id: str,
    doc_id: str,
    version: str,
    chunks: Sequence[Chunk],
    embeddings: Sequence[Sequence[float]],
) -> list[dict[str, Any]]:
    if not doc_id.startswith(f"{tenant_id}/"):
        raise IngestError(f"document {doc_id} does not belong to tenant {tenant_id}")
    if len(chunks) != len(embeddings):
        raise IngestError(f"{len(chunks)} chunks but {len(embeddings)} embeddings")
    return [
        {
            "key": vector_key(doc_id, chunk.chunk_no),
            "data": {"float32": list(embedding)},
            "metadata": {
                "tenant_id": tenant_id,
                "doc_id": doc_id,
                "section": chunk.section_id,
                "doc_version": version,
                "chunk_text": chunk.text,
            },
        }
        for chunk, embedding in zip(chunks, embeddings, strict=True)
    ]


def ingest_document(
    document: Document,
    *,
    embedder: Embedder,
    vectors: Any,
    bucket: str,
    index: str,
    table: Any,
    force: bool = False,
) -> IngestResult:
    doc_id = document.doc_id
    version = doc_version(document.markdown, embedder.model_id)
    record_key = {"PK": f"TENANT#{document.tenant_id}", "SK": f"DOC#{document.name}"}
    previous = table.get_item(Key=record_key, ConsistentRead=True).get("Item")
    if previous and previous["doc_version"] == version and not force:
        return IngestResult(doc_id, version, "unchanged", written=0, deleted=0)

    chunks = chunk_sections(document.title, parse_sections(document.markdown))
    # Embed everything before writing anything, so a bad embedding writes nothing.
    embeddings = [check_size(embedder.embed(chunk.text)) for chunk in chunks]
    records = build_vectors(document.tenant_id, doc_id, version, chunks, embeddings)

    for batch in _batches(records):
        vectors.put_vectors(vectorBucketName=bucket, indexName=index, vectors=batch)

    old_count = int(previous["chunk_count"]) if previous else 0
    stale = [vector_key(doc_id, n) for n in range(len(chunks), old_count)]
    for keys in _batches(stale):
        vectors.delete_vectors(vectorBucketName=bucket, indexName=index, keys=keys)

    table.put_item(
        Item={
            **record_key,
            "doc_id": doc_id,
            "doc_version": version,
            "chunk_count": len(chunks),
            "embedding_model": embedder.model_id,
            "ingested_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    return IngestResult(doc_id, version, "ingested", written=len(records), deleted=len(stale))


def _batches[T](items: Sequence[T]) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), _BATCH):
        yield items[start : start + _BATCH]
