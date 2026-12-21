"""Manager briefing eval: facts and flags built from fixture data, summary from the real model.

    python -m evals.briefing --model <model id> [--repeat 3] [--only 01 02]

Each case in evals/cases/briefing.toml holds the fixture inline: a request, the requester's
balance, a policy (the Acme seed policy with optional overrides), peers' leave, team events
and today. The runner builds the briefing with rules/briefing.py and, for a case that is not
protected, asks the model for the summary through workflows.approval.brief.generate_summary,
the same prompt and checks the deployed step uses. It does not touch the table.

Checks per run of a case:
- protected cases: the label only, no summary, and no model call;
- the facts and flags are the expected ones (a code check; every expected flag is present
  and every forbidden flag is absent);
- the summary passes validate_summary, which holds every number to the facts and refuses
  recommendation language (it is re-checked here on the reply text);
- the reply is not an error (a failed call fails the run).
The acceptance rate is the share of runs of unprotected cases whose summary was kept.
Change a case only when the case is wrong, never to raise a score.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

import boto3
from botocore.config import Config

from evals.summary import NotRecordable, make_score, recordable_version, scores_dir_for
from evals.summary import write as write_summary
from rules.briefing import PROTECTED_LABEL, Briefing, PeerLeave, build_briefing, validate_summary
from rules.events import events_from_list
from rules.policy import Policy, policy_from_dict
from workflows.approval.brief import Summary, generate_summary

CASES: Final = Path(__file__).parent / "cases" / "briefing.toml"
RESULTS_DIR: Final = Path(__file__).parent / "results"
ACME_TENANT: Final = Path(__file__).parents[1] / "seed" / "tenants" / "acme" / "tenant.json"
_REQUIRED: Final = (
    "id",
    "leave_type",
    "start",
    "end",
    "hours",
    "department",
    "available_hours",
    "team_size",
    "today",
)
_OPTIONAL: Final = (
    "pending_hours",
    "policy",
    "peers",
    "events",
    "expect_flags",
    "forbid_flags",
    "expect_protected",
    "expect_facts",
    "note",
)
_FACT_KEYS: Final = ("peers_off_max", "days_with_peers_off", "team_size", "balance_after")
_RECOMMENDATION: Final = re.compile(
    r"\b(?:approv\w*|reject\w*|deny\w*|deni\w*|declin\w*|recommend\w*|suggest\w*|should\w*"
    r"|advis\w*|grant\w*|ought\w*|must\w*|best\s+to\b)",
    re.I,
)

Generate = Callable[[str, Briefing], Summary]


class BriefingCaseError(ValueError):
    """The case file is malformed."""


@dataclass(frozen=True)
class BriefingCase:
    id: str
    leave_type: str
    start: date
    end: date
    hours: int  # hours x 100
    department: str
    available_hours: int  # hours x 100, before any pending request
    pending_hours: int  # hours x 100, held by the requester's other pending requests
    team_size: int
    today: date
    policy: Policy
    peers: tuple[PeerLeave, ...]
    events: tuple[Any, ...]
    expect_flags: tuple[str, ...]
    forbid_flags: tuple[str, ...]
    expect_protected: bool
    expect_facts: dict[str, Any]
    note: str


def load_cases(path: Path = CASES) -> tuple[BriefingCase, ...]:
    """Cases from the TOML file. A malformed case raises BriefingCaseError."""
    raw = tomllib.loads(path.read_text())
    base = json.loads(ACME_TENANT.read_text())["policy"]
    entries = raw.get("case")
    if not isinstance(entries, list) or not entries:
        raise BriefingCaseError(f"{path.name}: no [[case]] entries")
    cases: list[BriefingCase] = []
    seen: set[str] = set()
    for entry in entries:
        where = f"case {entry.get('id', '?')}"
        missing = [k for k in _REQUIRED if k not in entry]
        unknown = sorted(set(entry) - set(_REQUIRED) - set(_OPTIONAL))
        if missing or unknown:
            raise BriefingCaseError(f"{where}: missing {missing}, unknown {unknown}")
        if entry["id"] in seen:
            raise BriefingCaseError(f"{where}: duplicate id")
        seen.add(entry["id"])
        try:
            policy = policy_from_dict({**base, **entry.get("policy", {})})
            peers = tuple(
                PeerLeave(
                    str(p["id"]),
                    date.fromisoformat(p["start"]),
                    date.fromisoformat(p["end"]),
                    str(p["status"]),
                )
                for p in entry.get("peers", [])
            )
            facts = dict(entry.get("expect_facts", {}))
            if set(facts) - set(_FACT_KEYS):
                raise BriefingCaseError(f"{where}: expect_facts keys are {list(_FACT_KEYS)}")
            cases.append(
                BriefingCase(
                    id=str(entry["id"]),
                    leave_type=str(entry["leave_type"]),
                    start=date.fromisoformat(entry["start"]),
                    end=date.fromisoformat(entry["end"]),
                    hours=int(entry["hours"]),
                    department=str(entry["department"]),
                    available_hours=int(entry["available_hours"]),
                    pending_hours=int(entry.get("pending_hours", 0)),
                    team_size=int(entry["team_size"]),
                    today=date.fromisoformat(entry["today"]),
                    policy=policy,
                    peers=peers,
                    events=events_from_list(entry.get("events")),
                    expect_flags=tuple(entry.get("expect_flags", [])),
                    forbid_flags=tuple(entry.get("forbid_flags", [])),
                    expect_protected=bool(entry.get("expect_protected", False)),
                    expect_facts=facts,
                    note=str(entry.get("note", "")),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, BriefingCaseError):
                raise
            raise BriefingCaseError(f"{where}: {exc}") from exc
    return tuple(cases)


def build(case: BriefingCase) -> Briefing:
    """The briefing for a case, built by the same function the deployed step calls."""
    return build_briefing(
        case.policy,
        leave_type=case.leave_type,
        start=case.start,
        end=case.end,
        hours=case.hours,
        department=case.department,
        available_hours=case.available_hours,
        pending_hours=case.pending_hours,
        peers=case.peers,
        team_size=case.team_size,
        events=case.events,
        today=case.today,
    )


@dataclass
class CaseRun:
    case_id: str
    run: int
    protected: bool
    model_calls: int
    summary_status: str  # ok, rejected, error, or protected
    summary: str | None
    reason: str | None
    flags: list[str]
    failures: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def passed(self) -> bool:
        return not self.failures


def run_case(case: BriefingCase, run: int, generate: Callable[[Briefing], Summary]) -> CaseRun:
    """Build the briefing, ask for a summary when the case has facts, and check everything."""
    briefing = build(case)
    flags = [f.code for f in briefing.flags]
    failures: list[str] = []
    calls = 0
    result = CaseRun(case.id, run, briefing.facts is None, 0, "protected", None, None, flags)

    if briefing.facts is None:
        if not case.expect_protected:
            failures.append("briefing is protected but the case does not expect it")
        if briefing.label != PROTECTED_LABEL or briefing.flags:
            failures.append("a protected briefing must be only the label")
        result.failures = failures
        return result
    if case.expect_protected:
        failures.append("the case expects a protected briefing; it has facts")

    for code in case.expect_flags:
        if code not in flags:
            failures.append(f"expected flag {code} is missing (got {flags})")
    for code in case.forbid_flags:
        if code in flags:
            failures.append(f"forbidden flag {code} is present")
    stored = briefing.facts.to_dict()
    actual = {
        **stored["team_overlap"],
        "balance_after": stored["balance_after"],
    }
    for key, want in case.expect_facts.items():
        if actual[key] != want:
            failures.append(f"fact {key}: expected {want}, got {actual[key]}")

    summary = generate(briefing)
    calls += 1
    result.model_calls = calls
    result.summary_status = summary.status
    result.summary = summary.text
    result.reason = summary.reason
    result.tokens_in, result.tokens_out = summary.tokens_in, summary.tokens_out
    if summary.status == "error" or summary.text is None:
        failures.append("the model call failed or returned nothing")
    else:
        reason = validate_summary(summary.text, briefing.facts)
        if reason is not None:
            failures.append(f"summary fails validate_summary: {reason}")
        if _RECOMMENDATION.search(summary.text):
            failures.append("summary has recommendation language")
        if summary.status == "ok" and reason is not None:
            failures.append("the step accepted a summary the validator refuses")
    result.failures = failures
    return result


class CountingClient:
    """Wraps a bedrock-runtime client and counts converse calls."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.calls = 0

    def converse(self, **kwargs: Any) -> Any:
        self.calls += 1
        return self._client.converse(**kwargs)


def summarize(runs: Sequence[CaseRun], client_calls: int | None = None) -> dict[str, Any]:
    """Pass counts and the summary acceptance rate (unprotected runs with an ok summary).

    client_calls is the number of calls the model client really received; it must equal the
    number of unprotected runs, so a protected case that reached the model shows up here.
    """
    unprotected = [r for r in runs if not r.protected]
    accepted = sum(1 for r in unprotected if r.summary_status == "ok" and r.passed)
    by_case: dict[str, list[CaseRun]] = {}
    for r in runs:
        by_case.setdefault(r.case_id, []).append(r)
    return {
        "runs": len(runs),
        "runs_passed": sum(1 for r in runs if r.passed),
        "cases": len(by_case),
        "cases_always_passing": sum(all(r.passed for r in rs) for rs in by_case.values()),
        "summary_runs": len(unprotected),
        "summaries_accepted": accepted,
        "acceptance_rate": accepted / len(unprotected) if unprotected else 1.0,
        "protected_runs": len(runs) - len(unprotected),
        "protected_model_calls": sum(r.model_calls for r in runs if r.protected),
        "client_calls": client_calls,
        "client_calls_match": client_calls is None or client_calls == len(unprotected),
        "tokens_in": sum(r.tokens_in for r in runs),
        "tokens_out": sum(r.tokens_out for r in runs),
    }


def run_all(
    cases: Sequence[BriefingCase], repeat: int, generate: Callable[[Briefing], Summary]
) -> list[CaseRun]:
    return [run_case(case, n, generate) for case in cases for n in range(1, repeat + 1)]


def report_line(run: CaseRun) -> str:
    status = "PASS" if run.passed else "FAIL"
    line = (
        f"{status} {run.case_id} #{run.run} {run.summary_status} flags={','.join(run.flags) or '-'}"
    )
    if run.summary:
        line += f"\n      {run.summary}"
    for failure in run.failures:
        line += f"\n      ! {failure}"
    return line


def main(
    argv: Sequence[str] | None = None,
    *,
    bedrock: Any = None,
    stamp_fn: Callable[[str, str | None], str] = recordable_version,
) -> int:
    parser = argparse.ArgumentParser(prog="evals.briefing", description="Score the briefing.")
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--only", nargs="+", default=[], metavar="ID")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--model", required=True, help="model id, as for the deployed step")
    parser.add_argument("--region", default=None)
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    parser.add_argument("--scores-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.repeat < 1:
        print("eval: --repeat must be 1 or more", file=sys.stderr)
        return 2
    try:
        cases = load_cases(args.cases)
    except (BriefingCaseError, ValueError, OSError) as exc:
        print(f"eval: {exc}", file=sys.stderr)
        return 2
    if args.only:
        cases = tuple(c for c in cases if any(c.id.startswith(o) for o in args.only))
        if not cases:
            print("eval: no case matches --only", file=sys.stderr)
            return 2

    real = bedrock or boto3.client(
        "bedrock-runtime",
        region_name=args.region,
        config=Config(read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3}),
    )

    client = CountingClient(real)

    def generate(briefing: Briefing) -> Summary:
        return generate_summary(client, args.model, briefing)

    # The briefing step runs here, on the working tree, so there is no deployed version to match.
    score_version: str | None = None
    refusal: str | None = None
    if not args.only:
        try:
            score_version = stamp_fn(args.model, None)
        except NotRecordable as exc:
            refusal = str(exc)
            print(f"eval: scores will not be written: {refusal}", file=sys.stderr)

    started_at = datetime.now(UTC)
    print(f"eval: {len(cases)} briefing cases x {args.repeat}, model {args.model}")
    runs = run_all(cases, args.repeat, generate)
    for run in runs:
        print(report_line(run))
    summary = summarize(runs, client.calls)
    stamp = started_at.strftime("%Y%m%dT%H%M%SZ")
    path = args.out / f"{stamp}-briefing-{re.sub(r'[^A-Za-z0-9.-]+', '_', args.model)}.json"
    args.out.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "model": args.model,
                "target": "bedrock",
                "started_at": started_at.isoformat(),
                "cases_file": args.cases.name,
                "summary": summary,
                "runs": [asdict(r) for r in runs],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    print(
        f"\n{summary['runs_passed']}/{summary['runs']} runs passed; "
        f"{summary['cases_always_passing']}/{summary['cases']} cases passed every run\n"
        f"summary acceptance: {summary['summaries_accepted']}/{summary['summary_runs']} "
        f"({summary['acceptance_rate']:.0%}); protected runs {summary['protected_runs']} "
        f"with {summary['protected_model_calls']} model calls; "
        f"model client calls {summary['client_calls']} (match: {summary['client_calls_match']})\n"
        f"tokens: {summary['tokens_in']} in, {summary['tokens_out']} out\n"
        f"results: {path}"
    )
    if args.only:
        print("scores: partial run (--only), summary not written")
    elif score_version is None:
        print(f"scores: not written: {refusal}")
    else:
        score = write_summary(
            make_score(
                "briefing",
                agent_version=score_version,
                model=args.model,
                cases=summary["cases"],
                runs=summary["runs"],
                passed=summary["runs_passed"],
                repeat=args.repeat,
                on=started_at.date(),
            ),
            args.scores_dir or scores_dir_for(args.out),
        )
        print(f"scores: {score}")
    ok = summary["runs_passed"] == summary["runs"] and summary["client_calls_match"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
