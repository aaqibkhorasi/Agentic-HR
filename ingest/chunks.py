"""Turn handbook sections into chunks for embedding.

One section is one chunk. A section longer than max_chars is split on
paragraph breaks, and every part repeats the heading line, so each chunk can
be cited on its own. A single paragraph that does not fit is an error: cutting
mid-sentence would change what the policy says.

Chunk text starts with a heading line such as
"Acme Corp handbook, section 2.3 Carryover (Vacation)". It is embedded with the
text, which helps short sections match, and it tells the model what to cite.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from ingest.markdown import Section

MAX_CHARS: Final = 2000
_BREAK: Final = "\n\n"


class ChunkError(ValueError):
    """The sections cannot be chunked."""


@dataclass(frozen=True)
class Chunk:
    section_id: str
    chunk_no: int
    text: str


def chunk_sections(
    doc_title: str, sections: Sequence[Section], max_chars: int = MAX_CHARS
) -> list[Chunk]:
    if not sections:
        raise ChunkError("the document has no sections")
    chunks: list[Chunk] = []
    for section in sections:
        heading = f"{doc_title}, section {section.section_id} {section.title} ({section.group})"
        for body in _split(section, heading, max_chars):
            chunks.append(Chunk(section.section_id, len(chunks), heading + _BREAK + body))
    return chunks


def _split(section: Section, heading: str, max_chars: int) -> list[str]:
    room = max_chars - len(heading) - len(_BREAK)
    parts: list[str] = []
    current = ""
    for paragraph in section.text.split(_BREAK):
        if len(paragraph) > room:
            raise ChunkError(
                f"section {section.section_id} has a paragraph over {max_chars} characters"
            )
        candidate = current + _BREAK + paragraph if current else paragraph
        if len(candidate) <= room:
            current = candidate
        else:
            parts.append(current)
            current = paragraph
    parts.append(current)
    return parts
