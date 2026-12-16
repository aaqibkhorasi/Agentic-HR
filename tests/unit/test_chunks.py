"""Chunking: one section per chunk, long sections split on paragraph breaks."""

from __future__ import annotations

import pytest

from ingest.chunks import ChunkError, chunk_sections
from ingest.markdown import Section, parse_sections
from seed.model import load_handbook

TITLE = "Acme Corp handbook"


def section(text: str, section_id: str = "2.3") -> Section:
    return Section(section_id=section_id, title="Carryover", group="Vacation", text=text)


def test_one_chunk_per_acme_section() -> None:
    sections = parse_sections(load_handbook("acme"))

    chunks = chunk_sections(TITLE, sections)

    assert len(chunks) == len(sections) == 36
    assert [c.section_id for c in chunks] == [s.section_id for s in sections]
    assert [c.chunk_no for c in chunks] == list(range(36))


def test_chunk_starts_with_heading_line() -> None:
    [chunk] = chunk_sections(TITLE, [section("Up to 5 days carry over.")])

    assert chunk.text == (
        "Acme Corp handbook, section 2.3 Carryover (Vacation)\n\nUp to 5 days carry over."
    )


def test_long_section_splits_on_paragraphs() -> None:
    paragraphs = [f"Paragraph {i}. " + "word " * 30 for i in range(10)]
    long = section("\n\n".join(p.strip() for p in paragraphs))

    chunks = chunk_sections(TITLE, [long, section("Short.", "2.4")], max_chars=400)

    parts = [c for c in chunks if c.section_id == "2.3"]
    assert len(parts) > 1
    assert all(len(c.text) <= 400 for c in chunks)
    assert all(c.text.startswith("Acme Corp handbook, section 2.3 Carryover") for c in parts)
    # Every paragraph lands in exactly one part, in order.
    bodies = "\n\n".join(c.text.split("\n\n", 1)[1] for c in parts)
    assert bodies == long.text
    assert [c.chunk_no for c in chunks] == list(range(len(chunks)))
    assert chunks[-1].section_id == "2.4"


def test_paragraph_too_long_is_an_error() -> None:
    with pytest.raises(ChunkError, match="section 2.3 has a paragraph over 400 characters"):
        chunk_sections(TITLE, [section("x" * 500)], max_chars=400)


def test_no_sections_is_an_error() -> None:
    with pytest.raises(ChunkError, match="no sections"):
        chunk_sections(TITLE, [])
