"""search_policy tool: search the caller's company handbook.

The S3 Vectors index is shared by all tenants and IAM cannot restrict queries
by metadata, so the tenant filter here is the guard. It is built only by
policy_filter, which takes a verified Identity and nothing else. Hits are
checked again against the caller's tenant before they are returned.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import Any, Final

import boto3

from auth.pre_token import Identity
from ingest.embed import Embedder, TitanEmbedder
from tools.shared.audit import put_audit
from tools.shared.aws_config import TOOL_CLIENT_CONFIG
from tools.shared.errors import guarded
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.tenant_data import tenant_table

TOP_K: Final = 5
MAX_DISTANCE: Final = 0.8  # cosine distance; weaker matches are not policy evidence
MAX_QUERY_CHARS: Final = 500
TOOL: Final = "search_policy"


def policy_filter(identity: Identity) -> dict[str, str]:
    if not isinstance(identity, Identity):
        raise TypeError("policy_filter needs a verified Identity")
    return {"tenant_id": identity.tenant_id}


def search(
    identity: Identity, query: Any, *, embedder: Embedder, vectors: Any, bucket: str, index: str
) -> dict[str, Any]:
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        return {"error": f"query must be text of 1 to {MAX_QUERY_CHARS} characters"}

    response = vectors.query_vectors(
        vectorBucketName=bucket,
        indexName=index,
        queryVector={"float32": embedder.embed(query.strip())},
        topK=TOP_K,
        filter=policy_filter(identity),
        returnMetadata=True,
        returnDistance=True,
    )
    results = [
        {
            "section": hit["metadata"]["section"],
            "text": hit["metadata"]["chunk_text"],
            "distance": round(float(hit["distance"]), 3),
        }
        for hit in response.get("vectors", [])
        if hit.get("metadata", {}).get("tenant_id") == identity.tenant_id
        and float(hit.get("distance", 1.0)) <= MAX_DISTANCE
    ]
    if not results:
        return {"results": [], "message": "No relevant policy found."}
    return {"results": results}


def make_clients() -> tuple[Embedder, Any]:
    return (
        TitanEmbedder(boto3.client("bedrock-runtime", config=TOOL_CLIENT_CONFIG)),
        boto3.client("s3vectors", config=TOOL_CLIENT_CONFIG),
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        embedder, vectors = make_clients()
        result = search(
            identity,
            event.get("query"),
            embedder=embedder,
            vectors=vectors,
            bucket=os.environ["VECTOR_BUCKET"],
            index=os.environ["POLICY_INDEX"],
        )
        query = event.get("query")
        if "error" in result:
            status, sections = "INVALID_INPUT", []
        else:
            sections = [r["section"] for r in result["results"]]
            status = "OK" if sections else "NO_RESULTS"
        put_audit(
            table,
            identity,
            TOOL,
            {"query_chars": len(query) if isinstance(query, str) else 0},
            {"status": status, "sections": sections},
            datetime.now(UTC),
            session_id,
        )
        log_event(
            "tool_call",
            tool=tool_name(context) or TOOL,
            tenant_id=identity.tenant_id,
            results=len(result.get("results", [])),
            latency_ms=elapsed_ms(started),
        )
        return result

    return guarded(
        identity,
        TOOL,
        session_id,
        started,
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="search_policy"),
        run,
    )
