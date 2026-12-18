"""search_policy: the tenant filter always comes from the verified identity."""

from __future__ import annotations

from typing import Any

import pytest

from auth.pre_token import Identity, InvalidIdentityError
from tests.unit.request_helpers import audit_items, table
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


__all__ = ["table"]


def test_handler_uses_header_identity_not_arguments(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    vectors = FakeVectors()
    monkeypatch.setenv("VECTOR_BUCKET", "b")
    monkeypatch.setenv("POLICY_INDEX", "i")
    monkeypatch.setattr(module, "make_clients", lambda: (FakeEmbedder(), vectors))

    module.handler({"query": "carry over", "tenant_id": "globex"}, tool_context(SOFIA_HEADERS))

    assert vectors.requests[0]["filter"] == {"tenant_id": "acme"}


def test_handler_refuses_without_identity(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "make_clients", lambda: (FakeEmbedder(), FakeVectors()))

    with pytest.raises(InvalidIdentityError):
        module.handler({"query": "x"}, tool_context(None))


SESSION = "sess-0123456789"
HEADERS = {**SOFIA_HEADERS, "x-session-id": SESSION}


def call(table: Any, monkeypatch: pytest.MonkeyPatch, query: Any, hits: Any = None) -> Any:
    monkeypatch.setenv("VECTOR_BUCKET", "b")
    monkeypatch.setenv("POLICY_INDEX", "i")
    vectors = FakeVectors(hits)
    monkeypatch.setattr(module, "make_clients", lambda: (FakeEmbedder(), vectors))
    return module.handler({"query": query}, tool_context(HEADERS))


def test_every_call_writes_one_audit_record_with_the_session_id(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = call(table, monkeypatch, "how does carryover work?")

    [record] = audit_items(table)
    assert record["tool"] == "search_policy"
    assert record["actor_id"] == "e004"
    assert record["session_id"] == SESSION
    assert record["inputs"] == {"query_chars": 24}
    assert record["result"] == {"status": "OK", "sections": ["2.3", "2.1"]}
    text = str(record)
    assert "how does carryover" not in text
    assert result["results"][0]["text"] not in text


def test_no_match_and_bad_queries_are_audited_too(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    call(table, monkeypatch, "anything", hits=[])
    call(table, monkeypatch, "   ")
    call(table, monkeypatch, 42)

    records = sorted(audit_items(table), key=lambda r: str(r["result"]["status"]))
    assert [r["result"] for r in records] == [
        {"status": "INVALID_INPUT", "sections": []},
        {"status": "INVALID_INPUT", "sections": []},
        {"status": "NO_RESULTS", "sections": []},
    ]
    assert sorted(r["inputs"]["query_chars"] for r in records) == [0, 3, 8]


def test_a_failed_audit_write_fails_the_call(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABLE_NAME", "missing-table")

    result = call(table, monkeypatch, "carryover")

    assert result["status"] == "ERROR"
    assert "results" not in result
