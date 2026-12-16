"""Text embeddings with Titan Text Embeddings v2 on Bedrock.

The policy index is 1024-dimensional with cosine distance, so the model and
size here must match it. Changing either needs a new index and a re-ingest.
"""

from __future__ import annotations

import json
from typing import Any, Final, Protocol

from ingest.errors import IngestError

MODEL_ID: Final = "amazon.titan-embed-text-v2:0"
DIMENSIONS: Final = 1024


class Embedder(Protocol):
    model_id: str

    def embed(self, text: str) -> list[float]: ...


def check_size(vector: list[float]) -> list[float]:
    if len(vector) != DIMENSIONS:
        raise IngestError(f"embedding has {len(vector)} values, expected {DIMENSIONS}")
    return vector


class TitanEmbedder:
    model_id: str = MODEL_ID

    def __init__(self, bedrock: Any) -> None:
        self._bedrock = bedrock

    def embed(self, text: str) -> list[float]:
        response = self._bedrock.invoke_model(
            modelId=MODEL_ID,
            contentType="application/json",
            accept="application/json",
            body=json.dumps({"inputText": text, "dimensions": DIMENSIONS, "normalize": True}),
        )
        payload = json.loads(response["body"].read())
        return check_size([float(x) for x in payload["embedding"]])
