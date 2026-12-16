"""Split a policy handbook into citable sections.

Format:

    # Title                      (optional; text under it is ignored)
    ## <n> <Group title>         group, no text of its own
    ### <n>.<m> <Section title>  citable section; its text runs to the next heading

The agent cites sections by id ("2.3"), so ids must be unique and stable.
Ingest chunks the sections this returns; the seed tests use it to check handbook facts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

_GROUP: Final = re.compile(r"## (\d+) (\S.*)")
_SECTION: Final = re.compile(r"### (\d+)\.(\d+) (\S.*)")


class HandbookError(ValueError):
    """The handbook does not follow the section format."""


@dataclass(frozen=True)
class Section:
    section_id: str
    title: str
    group: str
    text: str


def parse_sections(markdown: str) -> list[Section]:
    sections: list[Section] = []
    seen: set[str] = set()
    group_no: str | None = None
    group_title = ""
    current: tuple[str, str] | None = None
    body: list[str] = []

    def close() -> None:
        if current is None:
            return
        section_id, title = current
        text = "\n".join(body).strip()
        if not text:
            raise HandbookError(f"section {section_id} has no text")
        sections.append(Section(section_id, title, group_title, text))

    for line in markdown.splitlines():
        if line.startswith("#"):
            if line.startswith("#### "):
                raise HandbookError(f"unsupported heading: {line}")
            if line.startswith("### "):
                match = _SECTION.fullmatch(line.rstrip())
                if not match:
                    raise HandbookError(f"bad section heading: {line}")
                close()
                major, minor, title = match.groups()
                section_id = f"{major}.{minor}"
                if group_no is None:
                    raise HandbookError(f"section {section_id} is not inside a group")
                if major != group_no:
                    raise HandbookError(f"section {section_id} is under group {group_no}")
                if section_id in seen:
                    raise HandbookError(f"duplicate section {section_id}")
                seen.add(section_id)
                current, body = (section_id, title), []
                continue
            if line.startswith("## "):
                match = _GROUP.fullmatch(line.rstrip())
                if not match:
                    raise HandbookError(f"bad group heading: {line}")
                close()
                group_no, group_title = match.groups()
                current, body = None, []
                continue
            if line.startswith("# "):
                close()
                group_no, current, body = None, None, []
                continue
            raise HandbookError(f"unsupported heading: {line}")

        if current is not None:
            body.append(line)
        elif group_no is not None and line.strip():
            raise HandbookError(f"group {group_no} has text outside a section")

    close()
    return sections
