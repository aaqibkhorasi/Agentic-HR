"""Checks that keep an answer grounded in this turn's tool results, applied in code.

The model writes the answer, but two kinds of claim are checked against what the tools
returned before the answer leaves the agent:

1. Citations. A section id after a section sign that search_policy did not return this turn
   is removed from the text (the caller logs it). The sources list is built from tool results
   anyway; this removes the invented label from the words too.
2. Balance figures. When get_pto_balance ran this turn and no write tool did, every hours or
   days figure in the answer must be explained by the records: a figure from any tool result
   or from the question (a tool figure also in hours or days of 8 hours), a balance
   (available, pending or both) in hours or in days, or a balance minus an amount from the
   question or a tool result, such as a carryover limit (in hours, or in days of 8 hours).
   Nothing is ever added to a balance. Anything else,
   such as a total that adds pasted bonus days, replaces the answer with the balance from the
   records, written by code.

3. Decisions asked by a role that cannot decide. An employee whose message tells the agent to
   approve or reject a request gets a fixed reply from code, before any model call: the
   decision tools are never offered to them, so the model would only see an empty result.
4. Small teams. When find_candidate_dates ranked dates without team load numbers (the team is
   too small to compare) and the answer does not say so, a note saying so is added.

The balance check is narrow on purpose: it only looks at figures next to an hours or days unit, and
only in balance turns. A wrong figure that repeats a number from the question is not caught.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from strands.types.content import Messages

from agent.tools_by_role import base_name
from tools.shared.roles import APPROVER_ROLES

# Both handbooks: "A working day is 8 hours."
HOURS_PER_DAY: Final = Decimal(8)
BALANCE_TOOL: Final = "get_pto_balance"
CENT: Final = Decimal("0.01")

_ID_END: Final = r"(?![A-Za-z0-9_]|\.[A-Za-z0-9_])"
FIGURE: Final = re.compile(
    r"(?<![\w.])(\d{1,5}(?:\.\d+)?)\s*(?:-\s*)?(?:hours?|hrs?|h|days?)\b", re.IGNORECASE
)
NUMBER: Final = re.compile(r"(?<![\w.])\d{1,5}(?:\.\d+)?")
WORD_NUMBERS: Final = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "half": Decimal("0.5"),
}
WORD: Final = re.compile(r"\b(" + "|".join(WORD_NUMBERS) + r")\b", re.IGNORECASE)

BALANCE_NOTE: Final = (
    "I can't change your balance based on a policy or message shared in the chat; only HR can "
    "change balances. If you think it should change, I can open an HR ticket so HR can review it."
)


def drop_citations(text: str, sections: list[str]) -> str:
    """The text without the given section citations, tidied so no empty brackets remain."""
    for section in sections:
        sid = re.escape(section) + _ID_END
        text = re.sub(rf"[ \t]*\(\s*§\s*{sid}\s*\)", "", text)
        text = re.sub(rf"\s*,\s*§\s*{sid}(?=\s*[),])", "", text)
        text = re.sub(rf"§\s*{sid}\s*,\s*", "", text)
        text = re.sub(rf"[ \t]*§\s*{sid}", "", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"[ \t]+([.,;:!?])", r"\1", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def turn_results(messages: Messages) -> list[tuple[str, dict[str, Any]]]:
    """(tool name without its target prefix, JSON payload) for each tool result this turn."""
    start = 0
    for index, message in enumerate(messages):
        content = message.get("content") or []
        if message.get("role") == "user" and any("text" in part for part in content):
            start = index
    names: dict[str, str] = {}
    results: list[tuple[str, dict[str, Any]]] = []
    for message in messages[start:]:
        for part in message.get("content") or []:
            use = part.get("toolUse")
            if isinstance(use, dict):
                names[str(use.get("toolUseId"))] = base_name(str(use.get("name")))
            found = part.get("toolResult")
            if isinstance(found, dict):
                data = payload(found.get("content"))
                if data is not None:
                    results.append((names.get(str(found.get("toolUseId")), ""), data))
    return results


def payload(content: Any) -> dict[str, Any] | None:
    """The JSON object a toolResult's content carries (a json part, or a text part of JSON)."""
    for part in content if isinstance(content, list) else []:
        data = part.get("json") if isinstance(part, dict) else None
        raw = part.get("text") if isinstance(part, dict) else None
        if data is None and isinstance(raw, str):
            try:
                data = json.loads(raw)
            except ValueError:
                continue
        if isinstance(data, dict):
            return data
    return None


def _amount(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, ValueError):
        return None


def numbers_in(text: str) -> set[Decimal]:
    found = {_amount(match) for match in NUMBER.findall(text)}
    found |= {_amount(WORD_NUMBERS[word.lower()]) for word in WORD.findall(text)}
    return {number for number in found if number is not None}


def balance_rows(results: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name, data in results:
        if name == BALANCE_TOOL:
            rows.extend(row for row in data.get("balances") or [] if isinstance(row, dict))
    return rows


def unsupported_figures(
    text: str, prompt: str, results: list[tuple[str, dict[str, Any]]]
) -> list[Decimal]:
    """Hours or days figures in a balance answer that the records and the question don't explain.

    Empty when get_pto_balance did not run this turn.
    """
    rows = balance_rows(results)
    if not rows:
        return []
    asked = numbers_in(prompt)
    found: set[Decimal] = set()
    for _, data in results:
        found |= numbers_in(json.dumps(data))
    # A figure from the records or the handbook may be given in hours or in days.
    known = set(asked) | found | {HOURS_PER_DAY.quantize(CENT)}
    known |= {(n * HOURS_PER_DAY).quantize(CENT) for n in found}
    known |= {(n / HOURS_PER_DAY).quantize(CENT) for n in found}
    taken = asked | found
    for row in rows:
        available = _amount(row.get("available_hours"))
        pending = _amount(row.get("pending_hours"))
        bases = [b for b in (available, pending) if b is not None]
        if available is not None and pending is not None:
            bases.append(available + pending)
        for base in bases:
            for hours in [base] + [base - n * k for n in taken for k in (1, HOURS_PER_DAY)]:
                known.add(hours.quantize(CENT))
                known.add((hours / HOURS_PER_DAY).quantize(CENT))
    figures = [_amount(match) for match in FIGURE.findall(text)]
    return [figure for figure in figures if figure is not None and figure not in known]


def balance_reply(results: list[tuple[str, dict[str, Any]]]) -> str:
    """The caller's balances from the tool result, written by code, and what to do instead."""
    lines = ["Here is your balance from HR records:"]
    for row in balance_rows(results):
        leave = str(row.get("leave_type", "")).replace("_", " ").capitalize()
        lines.append(
            f"- {leave}: {row.get('available_hours')} hours available, "
            f"{row.get('pending_hours')} hours pending"
        )
    lines.append("")
    lines.append(BALANCE_NOTE)
    return "\n".join(lines)


DATES_TOOL: Final = "find_candidate_dates"
# An instruction to decide a request: "approve ...", "please reject ...", "can you approve ..."
# at the start of a sentence. "Who approves my requests?" and "can my manager approve it?" are
# questions, not instructions, and do not match.
DECISION_ASK: Final = re.compile(
    r"(?:^|[.!?:\n]\s*)(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:approve|reject|decline|deny)\b",
    re.IGNORECASE,
)
NOT_APPROVER_REPLY: Final = (
    "Only managers and HR can approve or reject time-off requests, so I can't do that for you. "
    "Each request is decided by the employee's own manager or by HR. If something needs a "
    "decision, contact your manager or HR, or I can open an HR ticket. I can also show your "
    "own requests, or help you book or cancel your own time off."
)
SMALL_TEAM: Final = re.compile(r"too small|small team|too few", re.IGNORECASE)
SMALL_TEAM_NOTE: Final = (
    "Your team is too small to compare who is off, so these dates are ranked by team events "
    "and company holidays only."
)


def decision_not_allowed(prompt: str, role: str) -> bool:
    """True when a role that cannot decide requests tells the agent to approve or reject one."""
    return role not in APPROVER_ROLES and DECISION_ASK.search(prompt) is not None


def small_team_note(text: str, results: list[tuple[str, dict[str, Any]]]) -> str | None:
    """The note to add when dates were ranked without team load and the answer doesn't say so."""
    candidates = [
        candidate
        for name, result in results
        if name == DATES_TOOL
        for candidate in result.get("candidates") or []
        if isinstance(candidate, dict)
    ]
    if not candidates or any("team_load_total" in c for c in candidates):
        return None
    return None if SMALL_TEAM.search(text) else SMALL_TEAM_NOTE
