"""Manager briefing: facts and flags shown to a manager before they decide on a leave request.

Pure functions, no AWS calls. The facts are computed from data and the flags are
decided here, in code; nothing in a briefing says approve or reject. Leave types
the tenant's policy marks as protected get only the label "approve per policy".

Output holds counts, hours text and event names only. It never holds a person's
name or id, because a briefing travels over SNS and the inbox.

A model may add one short summary sentence; validate_summary checks it against
the facts before it is kept.

Flags (fixed order):
- TEAM_OVERLAP: peers off at most on one day >= max(2, half the team rounded up)
- NOTICE_AT_MINIMUM: notice given is at most 2 days above the policy minimum
- TEAM_EVENT: a team event for the department overlaps the request
- LOW_BALANCE_AFTER: under one day of hours left after the request
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final

from rules.calendar import business_days
from rules.engine import notice_requirement
from rules.events import TeamEvent
from rules.policy import LEAVE_TYPES, Policy
from tools.shared.hours import hours as hours_text

PROTECTED_LABEL: Final = "approve per policy"
COUNTED_STATUSES: Final = frozenset({"APPROVED", "PENDING"})
NOTICE_MARGIN_DAYS: Final = 2
MAX_SUMMARY_CHARS: Final = 300

# Stems match from a word start, so "approved", "grants" and "shouldn't" are caught too.
_RECOMMENDATION: Final = re.compile(
    r"\b(?:approv\w*|reject\w*|deny\w*|deni\w*|declin\w*|recommend\w*|suggest\w*"
    r"|should\w*|advis\w*|grant\w*|ought\w*|must\w*|best\s+to\b"
    # Plain paraphrases of approve or reject. "ok" only as a whole word ("booked" is fine).
    r"|accept\w*|allow\w*|\bok(?:ay\w*)?\b|go\s+ahead|sign(?:ed)?\s+off|(?:fine|safe)\s+to\b"
    r"|no\s+concerns?|reasonabl\w*|green[-\s]?light\w*|good\s+to\s+go|rubber[-\s]?stamp\w*)",
    re.I,
)
_SMALL_NUMBERS: Final = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty",
)  # fmt: skip
_NUMBER_WORDS: Final = (
    {w: Decimal(n) for n, w in enumerate(_SMALL_NUMBERS)}
    | {"a dozen": Decimal(12), "no one": Decimal(0), "nobody": Decimal(0), "none": Decimal(0)}
    | {"both": Decimal(2), "couple": Decimal(2), "single": Decimal(1)}
)
# Claims a check cannot tie to the facts: always unsupported.
_UNCHECKABLE: Final = (
    "half", "twice", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    "hundred", "thousand", "million",
)  # fmt: skip
_UNSUPPORTED: Final = Decimal(-1)  # never produced by a digit match, never allowed
_NUMBER_WORD: Final = re.compile(
    r"\b(twenty[-\s]+(?:one|two|three|four|five|six|seven|eight|nine)|"
    + "|".join(
        w.replace(" ", r"\s+")
        for w in sorted(_NUMBER_WORDS | dict.fromkeys(_UNCHECKABLE, 0), key=len, reverse=True)
    )
    + r")\b",
    re.I,
)
_NUMBER: Final = re.compile(r"\d+(?:\.\d+)?")


@dataclass(frozen=True)
class PeerLeave:
    """One leave request of a peer (same manager, not the requester)."""

    peer_id: str  # only used to count distinct peers; never part of the output
    start: date
    end: date
    status: str


@dataclass(frozen=True)
class Notice:
    given: int
    minimum: int
    unit: str  # "days" or "business days"


@dataclass(frozen=True)
class Flag:
    code: str
    text: str


@dataclass(frozen=True)
class BriefingFacts:
    leave_type: str
    start: date
    end: date
    business_days: int
    hours: int  # hours x 100
    peers_off_max: int
    days_with_peers_off: int
    team_size: int
    balance_after: int  # hours x 100, may be negative
    notice: Notice | None
    events: tuple[str, ...]

    @property
    def balance_after_text(self) -> str:
        return hours_text(self.balance_after)

    def display_values(self) -> list[str]:
        """The counts and display text a summary may restate; no dates, no event names."""
        values = [
            self.peers_off_max,
            self.days_with_peers_off,
            self.team_size,
            self.business_days,
        ]
        out = [str(v) for v in values]
        out += [hours_text(self.hours), self.balance_after_text]
        if self.notice is not None:
            out += [str(self.notice.given), str(self.notice.minimum)]
        return out

    def prompt_lines(self) -> list[str]:
        """The facts as labeled lines for the model: no dates, no event names.

        Every number here is one of display_values, so a summary that restates them
        passes validate_summary.
        """
        days = f"{self.business_days} business day{'' if self.business_days == 1 else 's'}"
        lines = [
            f"Requested: {days} ({hours_text(self.hours)} hours)",
            f"Peers off on the busiest day: {self.peers_off_max} of {self.team_size}",
            "Business days with at least one peer off: "
            f"{self.days_with_peers_off} of {self.business_days}",
            f"Balance after this request: {self.balance_after_text} hours",
        ]
        if self.notice is not None:
            lines.append(
                f"Notice given: {self.notice.given} {self.notice.unit} "
                f"(policy minimum {self.notice.minimum} {self.notice.unit})"
            )
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": {
                "leave_type": self.leave_type,
                "start": self.start.isoformat(),
                "end": self.end.isoformat(),
                "business_days": self.business_days,
                "hours": hours_text(self.hours),
            },
            "team_overlap": {
                "peers_off_max": self.peers_off_max,
                "days_with_peers_off": self.days_with_peers_off,
                "team_size": self.team_size,
            },
            "balance_after": self.balance_after_text,
            "notice": (
                None
                if self.notice is None
                else {
                    "given": self.notice.given,
                    "minimum": self.notice.minimum,
                    "unit": self.notice.unit,
                }
            ),
            "team_events": list(self.events),
        }


@dataclass(frozen=True)
class Briefing:
    label: str | None  # PROTECTED_LABEL for protected leave, else None
    facts: BriefingFacts | None
    flags: tuple[Flag, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe form: ints and strings only."""
        if self.facts is None:
            return {"label": self.label}
        return {
            "facts": self.facts.to_dict(),
            "flags": [{"code": f.code, "text": f.text} for f in self.flags],
        }

    def lines(self) -> list[str]:
        """The briefing as plain text lines for a message."""
        return stored_lines(self.to_dict())


def stored_lines(stored: Any) -> list[str]:
    """Plain text lines for a briefing as stored on a request (Briefing.to_dict plus summary).

    Only what is stored is shown: the label for protected leave, otherwise the facts,
    the flags and the summary when there is one. Nothing is added. A stored value of an
    unexpected shape raises (KeyError, TypeError); callers that must not fail catch it.
    """
    if not isinstance(stored, dict):
        raise TypeError("a stored briefing is a mapping")
    label = stored.get("label")
    if stored.get("summary_status") == "protected" or isinstance(label, str) and label:
        return [label] if isinstance(label, str) and label else []
    facts = stored.get("facts")
    if not isinstance(facts, dict):
        return []
    team = facts["team_overlap"]
    out = [
        f"Team: at most {team['peers_off_max']} of {team['team_size']} teammates off on one day; "
        f"{team['days_with_peers_off']} of {facts['request']['business_days']} requested "
        "business days have a teammate off.",
        f"Balance after this request: {facts['balance_after']} hours.",
    ]
    notice = facts.get("notice")
    if notice:
        out.append(
            f"Notice: {notice['given']} {notice['unit']} given; "
            f"policy minimum is {notice['minimum']} {notice['unit']}."
        )
    events = [e for e in facts.get("team_events") or [] if isinstance(e, str)]
    if events:
        out.append(f"Team events: {', '.join(events)}.")
    out.extend(
        flag["text"]
        for flag in stored.get("flags") or []
        if isinstance(flag, dict) and isinstance(flag.get("text"), str)
    )
    summary = stored.get("summary")
    if isinstance(summary, str) and summary:
        out.append(summary)
    return out


def build_briefing(
    policy: Policy,
    *,
    leave_type: str,
    start: date,
    end: date,
    hours: int,
    department: str,
    available_hours: int,
    pending_hours: int,
    peers: Sequence[PeerLeave],
    team_size: int,
    events: Sequence[TeamEvent],
    today: date,
) -> Briefing:
    """Build the briefing for one request.

    hours, available_hours and pending_hours are hours x 100. available_hours is the
    requester's balance and pending_hours the hours held by their other pending
    requests, so the balance after is available - pending - hours. peers are the
    leave requests of the requester's peers; team_size is the number of peers
    (the requester is not counted).
    """
    if leave_type not in LEAVE_TYPES:
        raise ValueError(f"{leave_type} is not a leave type")
    if leave_type in policy.protected_leave_types:
        return Briefing(label=PROTECTED_LABEL, facts=None)

    if team_size < len({p.peer_id for p in peers}):
        raise ValueError("team_size is less than the number of peers given")

    days = business_days(start, end, policy.holidays)
    per_day = _peers_off_per_day(days, peers)
    need = notice_requirement(policy, leave_type, start, len(days), today)
    facts = BriefingFacts(
        leave_type=leave_type,
        start=start,
        end=end,
        business_days=len(days),
        hours=hours,
        peers_off_max=max(per_day.values(), default=0),
        days_with_peers_off=sum(1 for n in per_day.values() if n > 0),
        team_size=team_size,
        balance_after=available_hours - pending_hours - hours,
        notice=(
            None
            if need is None
            else Notice(need.given, need.minimum, "business days" if need.business_days else "days")
        ),
        events=_event_names(days, department, events),
    )
    return Briefing(label=None, facts=facts, flags=_flags(policy, facts))


def validate_summary(text: str, facts: BriefingFacts) -> str | None:
    """None when the summary is acceptable, else a reason code.

    Reasons: EMPTY, TOO_LONG, RECOMMENDATION, UNSUPPORTED_NUMBER.
    """
    if not text.strip():
        return "EMPTY"
    if len(text) >= MAX_SUMMARY_CHARS:
        return "TOO_LONG"
    if _RECOMMENDATION.search(text):
        return "RECOMMENDATION"
    allowed = _numbers([*facts.display_values(), *flag_texts(facts)])
    if not _numbers([text]) <= allowed:
        return "UNSUPPORTED_NUMBER"
    return None


def _peers_off_per_day(days: Sequence[date], peers: Sequence[PeerLeave]) -> Counter[date]:
    off: dict[date, set[str]] = {}
    for peer in peers:
        if peer.status not in COUNTED_STATUSES:
            continue
        for day in days:
            if peer.start <= day <= peer.end:
                off.setdefault(day, set()).add(peer.peer_id)
    return Counter({day: len(ids) for day, ids in off.items()})


def _event_names(
    days: Sequence[date], department: str, events: Sequence[TeamEvent]
) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                e.name
                for e in events
                if e.applies_to(department) and any(e.covers(day) for day in days)
            }
        )
    )


def _overlap_text(facts: BriefingFacts) -> str:
    return (
        f"Up to {facts.peers_off_max} of {facts.team_size} teammates are off "
        "on one day of this request."
    )


def _notice_text(notice: Notice) -> str:
    return (
        f"Notice given is {notice.given} {notice.unit}; the policy minimum is "
        f"{notice.minimum} {notice.unit}."
    )


def _low_balance_text(facts: BriefingFacts) -> str:
    return f"Balance after this request is {facts.balance_after_text} hours."


def flag_texts(facts: BriefingFacts) -> list[str]:
    """The text of every flag that can carry a number, built the way _flags builds it.

    Whichever flags fire, the model is sent these texts, so the numbers in them (such as
    the "one" of "on one day") are numbers a summary may restate. The team event flag is
    left out: its text holds event names, which never count as numbers.
    """
    texts = [_overlap_text(facts), _low_balance_text(facts)]
    if facts.notice is not None:
        texts.append(_notice_text(facts.notice))
    return texts


def _flags(policy: Policy, facts: BriefingFacts) -> tuple[Flag, ...]:
    flags: list[Flag] = []
    threshold = max(2, -(-facts.team_size // 2))
    if facts.peers_off_max >= threshold:
        flags.append(Flag("TEAM_OVERLAP", _overlap_text(facts)))
    notice = facts.notice
    if notice is not None and notice.given - notice.minimum <= NOTICE_MARGIN_DAYS:
        flags.append(Flag("NOTICE_AT_MINIMUM", _notice_text(notice)))
    if facts.events:
        flags.append(Flag("TEAM_EVENT", f"Overlaps team event: {', '.join(facts.events)}."))
    if facts.balance_after < policy.hours_per_day * 100:
        flags.append(Flag("LOW_BALANCE_AFTER", _low_balance_text(facts)))
    return tuple(flags)


def _numbers(texts: Iterable[str]) -> set[Decimal]:
    """Numbers in the texts, as digits or words; 40, 40.0 and 40.00 are the same number."""
    found: set[Decimal] = set()
    for text in texts:
        found.update(Decimal(m).normalize() for m in _NUMBER.findall(text))
        for word in _NUMBER_WORD.findall(text):
            value = _NUMBER_WORDS.get(" ".join(word.lower().split()))
            found.add(_UNSUPPORTED if value is None else value.normalize())
    return found
