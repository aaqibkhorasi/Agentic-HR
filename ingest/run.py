"""Ingest a synthetic tenant's handbook into the policy index.

    python -m ingest.run acme [--force]

Reads seed/tenants/<tenant>/handbook.md, embeds each chunk with Titan Text
Embeddings v2 and writes the vectors with the tenant's id. A rerun with an
unchanged handbook makes no Bedrock calls; --force re-embeds anyway.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import boto3

from ingest.embed import Embedder, TitanEmbedder
from ingest.store import Document, ingest_document
from seed.model import load_handbook, load_seed


def make_embedder() -> Embedder:
    return TitanEmbedder(boto3.client("bedrock-runtime"))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ingest.run", description="Ingest a tenant handbook.")
    parser.add_argument("tenant")
    parser.add_argument("--bucket", default=os.environ.get("AGENTIC_HR_VECTOR_BUCKET"))
    parser.add_argument("--index", default=os.environ.get("AGENTIC_HR_POLICY_INDEX"))
    parser.add_argument("--table", default=os.environ.get("AGENTIC_HR_TABLE_NAME"))
    parser.add_argument("--force", action="store_true", help="re-embed even if unchanged")
    args = parser.parse_args(argv)
    for name in ("bucket", "index", "table"):
        if not getattr(args, name):
            parser.error(f"--{name} is required")

    try:
        seed = load_seed(args.tenant)
        document = Document(
            tenant_id=seed.tenant.tenant_id,
            name="handbook",
            title=f"{seed.tenant.name} handbook",
            markdown=load_handbook(args.tenant),
        )
        result = ingest_document(
            document,
            embedder=make_embedder(),
            vectors=boto3.client("s3vectors"),
            bucket=args.bucket,
            index=args.index,
            table=boto3.resource("dynamodb").Table(args.table),
            force=args.force,
        )
    except ValueError as exc:
        print(f"ingest: {exc}", file=sys.stderr)
        return 2

    if result.status == "unchanged":
        print(f"{result.doc_id}: unchanged (version {result.doc_version})")
    else:
        print(
            f"{result.doc_id}: {result.written} chunks written, "
            f"{result.deleted} stale deleted (version {result.doc_version})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
