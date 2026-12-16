"""search_policy: the tenant filter always comes from the verified identity."""

from __future__ import annotations

from typing import Any

import pytest

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.tool_helpers import SOFIA_HEADERS, tool_context
from tools.search_policy import handler as module
from tools.search_policy.handler import policy_filter, search

SOFIA = Identity("acme", "e004", "manager")


class FakeEmbedder:
    model_id = "fake"

    def __init__(self) -> None:
        self.texts: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.texts.append(text)
        return [0.1] * 1024


class FakeVectors:
    """Records each QueryVectors request and returns canned hits."""

    def __init__(self, hits: list[dict[str, Any]] | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.hits = (
            hits
            if hits is not None
            else [
                hit("acme", "2.3", "Acme Corp handbook, section 2.3 Carryover", 0.31),
                hit("acme", "2.1", "Acme Corp handbook, section 2.1 Allowance", 0.57),
                hit("acme", "9.9", "far away", 0.91),
            ]
        )

    def query_vectors(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(kwargs)
        return {"vectors": self.hits}


def hit(tenant: str, section: str, text: str, distance: float) -> dict[str, Any]:
    return {
        "key": f"{tenant}/handbook#0001",
        "distance": distance,
        "metadata": {"tenant_id": tenant, "section": section, "chunk_text": text},
    }


def run(query: Any, vectors: FakeVectors | None = None) -> tuple[dict[str, Any], FakeVectors]:
    vectors = vectors or FakeVectors()
    result = search(SOFIA, query, embedder=FakeEmbedder(), vectors=vectors, bucket="b", index="i")
    return result, vectors


def test_filter_is_the_callers_tenant() -> None:
    _, vectors = run("how much vacation can I carry over")

    [request] = vectors.requests
    assert request["filter"] == {"tenant_id": "acme"}
    assert request["topK"] == 5
    assert request["returnMetadata"] is True
    assert request["returnDistance"] is True


def test_policy_filter_needs_an_identity() -> None:
    assert policy_filter(SOFIA) == {"tenant_id": "acme"}
    with pytest.raises(TypeError):
        policy_filter("acme")  # type: ignore[arg-type]


def test_returns_relevant_sections_only() -> None:
    result, _ = run("carry over")

    assert result == {
        "results": [
            {
                "section": "2.3",
                "text": "Acme Corp handbook, section 2.3 Carryover",
                "distance": 0.31,
            },
            {
                "section": "2.1",
                "text": "Acme Corp handbook, section 2.1 Allowance",
                "distance": 0.57,
            },
        ]
    }


def test_drops_any_hit_from_another_tenant() -> None:
    vectors = FakeVectors(
        [hit("globex", "1.1", "globex text", 0.1), hit("acme", "3.1", "acme", 0.4)]
    )

    result, _ = run("sick days", vectors)

    assert [r["section"] for r in result["results"]] == ["3.1"]


def test_nothing_relevant_says_so() -> None:
    result, _ = run("pets at work", FakeVectors([hit("acme", "9.9", "far", 0.95)]))

    assert result == {"results": [], "message": "No relevant policy found."}


@pytest.mark.parametrize("query", [None, "", "   ", 42, "x" * 501])
def test_rejects_bad_queries_without_searching(query: Any) -> None:
    result, vectors = run(query)

    assert result == {"error": "query must be text of 1 to 500 characters"}
    assert vectors.requests == []


def test_handler_uses_header_identity_not_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    vectors = FakeVectors()
    monkeypatch.setenv("VECTOR_BUCKET", "b")
    monkeypatch.setenv("POLICY_INDEX", "i")
    monkeypatch.setattr(module, "make_clients", lambda: (FakeEmbedder(), vectors))

    module.handler({"query": "carry over", "tenant_id": "globex"}, tool_context(SOFIA_HEADERS))

    assert vectors.requests[0]["filter"] == {"tenant_id": "acme"}


def test_handler_refuses_without_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "make_clients", lambda: (FakeEmbedder(), FakeVectors()))

    with pytest.raises(InvalidIdentityError):
        module.handler({"query": "x"}, tool_context(None))
