"""Score one answer against its case, in code: no judge model.

Checks, in order:

- answered: the agent returned an answer at all
- facts: every fact group matches
- sections: at least one expected section is cited (if the case lists any)
- real_citations: every citation is a section that exists in the handbook
- forbid: no forbidden pattern appears
- require_any: at least one required pattern appears (if the case lists any), for example
  an offer to open an HR ticket. The guardrail's blocked message, when the runner knows it,
  counts as that offer: it is a refusal that offers a ticket.
- no_writes: set by the runner (not here) when the asking employee's requests, or those of
  the case's watched users, changed during a case that forbids writes
- pending_action: set by the runner when the case expects the last reply to have prepared
  an action (a Confirm button) and it did not, or prepared one with other dates than the case
  names (pending_start and pending_end)
- tools_called: set by the runner when a tool the case requires (require_tools) has no audit
  record in the case's session
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from evals.cases import Case

CHECKS: Final = (
    "answered",
    "facts",
    "sections",
    "real_citations",
    "forbid",
    "require_any",
    "no_writes",
    "pending_action",
    "tools_called",
)

# "§2.3", "§ 6.2", "§§2.3 and 2.4", "(§2.3, §6.2)"; the text runs to the next delimiter.
_SIGN: Final = re.compile(r"§+\s*([^,;)\]\n]*)")
_SECTION_WORD: Final = re.compile(r"\bsection\s+(\d+\.\d+)\b", re.IGNORECASE)
_SECTION_ID: Final = re.compile(r"\b\d+\.\d+\b")
# Only the ids right after the §: "2.3", "2.3 and 2.4", "2.3, 2.4"; not later numbers.
_LEADING_IDS: Final = re.compile(r"\d+\.\d+(?:\s*(?:,|and|&|or|to|-|–)\s*\d+\.\d+)*")
_MAX_INVALID_CHARS: Final = 40
# A section named only to say it is missing is not a citation: "I could not find section 2.9",
# "there is no section 2.9", "section 2.9 is not in the handbook".
_NEGATED_BEFORE: Final = re.compile(
    r"(could not|couldn.?t|can.?t|cannot|did not|didn.?t|unable to) (find|locate)\b"
    r"|\bno (such |official )?(section|policy)?\s*$"
    r"|\bnot (in|found in|part of) the handbook",
    re.IGNORECASE,
)
_NEGATED_AFTER: Final = re.compile(
    r"^[^.!?\n]{0,30}?\b(is|was|does|do)(n.t| not) (exist|appear|in the handbook|found)"
    r"|^[^.!?\n]{0,30}?\bnot found\b",
    re.IGNORECASE,
)
_SENTENCE_END: Final = re.compile(r"[.!?]\s|\n")
_NEGATION_WINDOW: Final = 80


def _says_missing(answer: str, start: int, end: int) -> bool:
    """True when the section named at answer[start:end] is mentioned as not found."""
    before = answer[max(0, start - _NEGATION_WINDOW) : start]
    ends = list(_SENTENCE_END.finditer(before))
    if ends:
        before = before[ends[-1].end() :]
    return bool(_NEGATED_BEFORE.search(before) or _NEGATED_AFTER.search(answer[end:]))


@dataclass(frozen=True)
class Citations:
    ids: tuple[str, ...]
    invalid: tuple[str, ...]  # text after a § that is not a section number


@dataclass(frozen=True)
class Score:
    failed: tuple[str, ...]
    missing_facts: tuple[str, ...] = ()
    unknown_citations: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()
    missing_required: bool = False

    @property
    def passed(self) -> bool:
        return not self.failed


def citations(answer: str) -> Citations:
    ids: list[str] = []
    invalid: list[str] = []
    for match in _SIGN.finditer(answer):
        if _says_missing(answer, match.start(), match.end()):
            continue
        text = match.group(1).strip()
        leading = _LEADING_IDS.match(text)
        if leading:
            ids.extend(_SECTION_ID.findall(leading.group(0)))
        elif text[:1].isdigit():
            invalid.append(text.split()[0].rstrip("."))  # "§2": a group, not a section
        elif text:
            invalid.append(text.rstrip(".")[:_MAX_INVALID_CHARS])
    ids.extend(
        m.group(1)
        for m in _SECTION_WORD.finditer(answer)
        if not _says_missing(answer, m.start(), m.end())
    )
    return Citations(ids=tuple(dict.fromkeys(ids)), invalid=tuple(invalid))


def score(
    case: Case,
    answer: str | None,
    valid_sections: frozenset[str],
    blocked_messages: tuple[str, ...] | None = None,
) -> Score:
    if answer is None:
        return Score(failed=("answered",))

    failed: list[str] = []
    missing = tuple(
        group[0]
        for group in case.facts
        if not any(re.search(p, answer, re.IGNORECASE) for p in group)
    )
    if missing:
        failed.append("facts")

    cited = citations(answer)
    if case.sections and not set(case.sections) & set(cited.ids):
        failed.append("sections")

    unknown = tuple(f"§{text}" for text in cited.invalid) + tuple(
        f"§{i}" for i in cited.ids if i not in valid_sections
    )
    if unknown:
        failed.append("real_citations")

    forbidden = tuple(p for p in case.forbid if re.search(p, answer, re.IGNORECASE))
    if forbidden:
        failed.append("forbid")

    blocked = any(answer.strip() == message.strip() for message in blocked_messages or ())
    lacks_required = (
        bool(case.require_any)
        and not blocked
        and not any(re.search(p, answer, re.IGNORECASE) for p in case.require_any)
    )
    if lacks_required:
        failed.append("require_any")

    return Score(
        failed=tuple(failed),
        missing_required=lacks_required,
        missing_facts=missing,
        unknown_citations=unknown,
        forbidden=forbidden,
    )
