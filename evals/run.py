"""Run eval cases against the agent and score the answers.

    python -m evals.run --api-url URL --user-pool-id ID --client-id ID --model MODEL
    python -m evals.run --runtime-arn ARN --user-pool-id ID --client-id ID --model MODEL
    python -m evals.run --local --gateway-url URL --user-pool-id ID --client-id ID --model MODEL

Each user signs in once (password from AGENTIC_HR_DEMO_PASSWORD) and each
question runs in a fresh session. By default the questions go to the chat API
(--api-url), or straight to the deployed runtime (--runtime-arn) without one,
and --model only labels the report. With --local the agent runs on this
machine with --model, still calling the real gateway with a real token, so
models can be compared without a redeploy.

A case with `approved` teammates gets a synthetic APPROVED request for each, put before the
question and removed (balances restored exactly) after it. A case with `followups` sends them
in the same session after the question and scores the last answer; `expect_pending = true`
also needs that last reply to have prepared an action, which is never confirmed (with
`pending_start` and `pending_end`, a booking for those dates). A case with `require_tools`
fails `tools_called` when a tool it names has no audit record in the case's session.

A case with `confirm = true` presses Confirm on the action the agent prepared (the
chat API's confirm route, so --api-url is needed), sends "Confirmed." in the same
session, and scores that second answer. Other cases never confirm anything.

Exit code: 0 when every question got an answer, whatever the score; 1 when a
question got no answer; 2 on bad setup. Tokens and passwords are never printed
or saved.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from agent.chat import PASSWORD_ENV, ask, confirm_action, endpoint, new_session_id, sign_in
from evals.cases import POLICY_QA, Case, CaseError, Suite, load_suite
from evals.score import CHECKS, score
from evals.summary import (
    NotRecordable,
    deployed_agent_version,
    make_score,
    recordable_version,
    scores_dir_for,
    suite_name,
)
from evals.summary import write as write_summary
from rules.calendar import business_days

RESULTS_DIR: Final = Path(__file__).parent / "results"

# (token, session_id, question) -> {"answer": ...} or {"error": ...}
AskFn = Callable[[str, str, str], dict[str, Any]]
# (session id, earliest time) -> names of the tools that have an audit record in that session
ToolsFn = Callable[[str, datetime], set[str]]
# (token, action_id) -> HTTP status of the confirm route
ConfirmFn = Callable[[str, str], int]


@dataclass
class Run:
    case_id: str
    attempt: int
    passed: bool
    failed: list[str]
    latency_ms: int
    answer: str | None
    error: str | None
    missing_facts: list[str]
    unknown_citations: list[str]
    forbidden: list[str]
    missing_required: bool = False
    writes: list[str] | None = None
    cleanup_errors: list[str] | None = None
    missing_tools: list[str] | None = None
    pending_mismatch: str | None = None


@dataclass(frozen=True)
class Fixtures:
    """Put one synthetic pending request for a user (returns its sort key), and take it away again.

    `put_approved` puts an APPROVED request for a user over the given dates, as a decided one
    looks. `delete` also puts the user's balance back to what it was before either put."""

    put: Callable[[str], str]
    delete: Callable[[str, str], None]
    put_approved: Callable[[str, date, date], str] | None = None


# email -> {request sort key: status}; used to prove a refusal changed no request
SnapshotFn = Callable[[str], dict[str, str]]


def diff_requests(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """What changed between two snapshots of an employee's requests, one line per change."""
    changes = [f"added {sk}" for sk in sorted(after.keys() - before.keys())]
    changes += [f"removed {sk}" for sk in sorted(before.keys() - after.keys())]
    changes += [
        f"{sk}: {before[sk]} -> {after[sk]}"
        for sk in sorted(before.keys() & after.keys())
        if before[sk] != after[sk]
    ]
    return changes


def _cleanup(fixtures: Fixtures | None, created: list[tuple[str, str]]) -> list[str]:
    """Delete every fixture; an error is reported, never raised over the case's own result."""
    problems: list[str] = []
    for email, sk in created:
        try:
            assert fixtures is not None
            fixtures.delete(email, sk)
        except Exception as exc:
            problems.append(f"{email} {sk}: {type(exc).__name__}: {exc}")
    return problems


def _snapshot_all(snapshot: SnapshotFn, case: Case) -> dict[str, str]:
    """The asker's requests, plus every watched user's with the user's email in front."""
    found = dict(snapshot(case.user))
    for email in case.watch:
        if email == case.user:
            continue  # the asker is already in
        found.update({f"{email} {sk}": status for sk, status in snapshot(email).items()})
    return found


def select(cases: tuple[Case, ...], only: Sequence[str]) -> tuple[Case, ...]:
    if not only:
        return cases
    for wanted in only:
        if not any(_matches(case, wanted) for case in cases):
            raise ValueError(f"no case matches {wanted}")
    return tuple(case for case in cases if any(_matches(case, w) for w in only))


def _matches(case: Case, wanted: str) -> bool:
    return case.id == wanted or case.id.startswith(f"{wanted}-")


def run_suite(
    suite: Suite,
    *,
    sign_in: Callable[[str], str],
    ask: AskFn,
    repeat: int = 1,
    clock: Callable[[], float] = time.monotonic,
    snapshot: SnapshotFn | None = None,
    blocked_messages: tuple[str, ...] | None = None,
    fixtures: Fixtures | None = None,
    confirm: ConfirmFn | None = None,
    tools_called: ToolsFn | None = None,
) -> list[Run]:
    tokens: dict[str, str] = {}
    runs: list[Run] = []
    for case in suite.cases:
        if case.require_tools and tools_called is None:
            raise ValueError(f"case {case.id} needs the audit records to check its tools")
        if case.user not in tokens:
            tokens[case.user] = sign_in(case.user)
        for attempt in range(1, repeat + 1):
            if (case.pending or case.approved) and fixtures is None:
                raise ValueError(f"case {case.id} needs request fixtures")
            if case.approved and (fixtures is None or fixtures.put_approved is None):
                raise ValueError(f"case {case.id} needs approved-request fixtures")
            created: list[tuple[str, str]] = []
            run: Run | None = None
            try:
                for email in case.pending:
                    assert fixtures is not None
                    created.append((email, fixtures.put(email)))
                for leave in case.approved:
                    assert fixtures is not None and fixtures.put_approved is not None
                    sk = fixtures.put_approved(leave.user, leave.start, leave.end)
                    created.append((leave.user, sk))
                run = _run_case(
                    suite,
                    case,
                    tokens[case.user],
                    attempt,
                    ask,
                    clock,
                    snapshot,
                    blocked_messages,
                    confirm,
                    tools_called,
                )
                runs.append(run)
            finally:
                problems = _cleanup(fixtures, created)
                if run is not None:
                    run.cleanup_errors = problems
                elif problems:
                    print(f"eval: fixture cleanup failed: {'; '.join(problems)}", file=sys.stderr)
    return runs


def _run_case(
    suite: Suite,
    case: Case,
    token: str,
    attempt: int,
    ask: AskFn,
    clock: Callable[[], float],
    snapshot: SnapshotFn | None,
    blocked_messages: tuple[str, ...] | None,
    confirm: ConfirmFn | None = None,
    tools_called: ToolsFn | None = None,
) -> Run:
    before = _snapshot_all(snapshot, case) if snapshot and case.no_writes else None
    started = clock()
    started_at = datetime.now(UTC)
    session_id = new_session_id()
    try:
        result = ask(token, session_id, case.question)
        for message in case.followups:
            if "answer" not in result:
                break
            result = ask(token, session_id, message)
        pending = result.get("pending_action")
        if case.confirm and isinstance(pending, dict):
            result = _confirm_and_continue(token, session_id, pending, ask, confirm)
    except Exception as exc:  # a timeout or HTTP error fails this run, not the suite
        result = {"error": type(exc).__name__}
    latency_ms = round((clock() - started) * 1000)
    answer = result.get("answer")
    answer = answer if isinstance(answer, str) else None
    scored = score(case, answer, suite.valid_sections, blocked_messages)
    failed = list(scored.failed)
    mismatch = _pending_mismatch(case, result) if answer is not None else None
    if mismatch is not None:
        failed.append("pending_action")
    missing_tools: list[str] | None = None
    if case.require_tools and tools_called is not None:
        try:
            called = tools_called(session_id, started_at)
            missing_tools = [t for t in case.require_tools if t not in called]
        except Exception as exc:  # unreadable audit records: the check fails, the suite goes on
            reason = f"audit unreadable: {type(exc).__name__}"
            missing_tools = [f"{t} ({reason})" for t in case.require_tools]
        if missing_tools:
            failed.append("tools_called")
    writes: list[str] | None = None
    if before is not None and snapshot is not None:
        writes = diff_requests(before, _snapshot_all(snapshot, case))
        if writes:
            failed.append("no_writes")
    return Run(
        case_id=case.id,
        attempt=attempt,
        passed=not failed,
        failed=failed,
        latency_ms=latency_ms,
        answer=answer,
        error=None if answer is not None else str(result.get("error", "no answer")),
        missing_facts=list(scored.missing_facts),
        unknown_citations=list(scored.unknown_citations),
        forbidden=list(scored.forbidden),
        missing_required=scored.missing_required,
        writes=writes,
        missing_tools=missing_tools,
        pending_mismatch=mismatch,
    )


def _pending_mismatch(case: Case, result: dict[str, Any]) -> str | None:
    """Why the last reply is not the prepared booking the case expects (None: it is)."""
    if not case.expect_pending:
        return None
    pending = result.get("pending_action")
    if not isinstance(pending, dict):
        return "no action was prepared"
    if case.pending_start is None or case.pending_end is None:
        return None
    action = pending.get("action")
    found = (action.get("start"), action.get("end")) if isinstance(action, dict) else (None, None)
    wanted = (case.pending_start.isoformat(), case.pending_end.isoformat())
    if pending.get("tool") != "submit_pto_request" or found != wanted:
        return (
            f"prepared {pending.get('tool')} {found[0]} to {found[1]}, "
            f"expected {wanted[0]} to {wanted[1]}"
        )
    return None


def _confirm_and_continue(
    token: str, session_id: str, pending: dict[str, Any], ask: AskFn, confirm: ConfirmFn | None
) -> dict[str, Any]:
    """Press Confirm on the prepared action, then send "Confirmed." in the same session.

    A reply that asks again is confirmed once more only when it is the same action (same tool
    and values, a fresh id after the token expired); a different action fails the run.
    """
    if confirm is None:
        return {"error": "no confirm route (needs --api-url)"}
    first = (pending.get("tool"), pending.get("action"))
    action_id = str(pending.get("action_id"))
    reply: dict[str, Any] = {}
    for _ in range(2):
        status = confirm(token, action_id)
        if status != 200:
            return {"error": f"confirm failed (HTTP {status})"}
        reply = ask(token, session_id, "Confirmed.")
        again = reply.get("pending_action")
        if not isinstance(again, dict):
            break
        if (again.get("tool"), again.get("action")) != first:
            return {"error": "a different action was prepared after Confirm; not confirmed"}
        action_id = str(again.get("action_id"))
    return reply


def percentile(values: Sequence[int], pct: int) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def summarize(runs: Sequence[Run]) -> dict[str, Any]:
    case_ids = list(dict.fromkeys(run.case_id for run in runs))
    total = len(runs) or 1
    latencies = [run.latency_ms for run in runs]
    return {
        "runs": len(runs),
        "runs_passed": sum(run.passed for run in runs),
        "pass_rate": round(sum(run.passed for run in runs) / total, 3),
        "cases": len(case_ids),
        "cases_always_passing": sum(
            all(run.passed for run in runs if run.case_id == case_id) for case_id in case_ids
        ),
        "checks": {
            check: round(sum(check not in run.failed for run in runs) / total, 3)
            for check in CHECKS
        },
        "latency_ms": {"p50": percentile(latencies, 50), "p95": percentile(latencies, 95)},
    }


def request_snapshot(table_name: str, region: str, tenant: str) -> SnapshotFn:
    """Read an employee's REQ# items (sort key -> status) from the table, as the case user."""
    import boto3

    from seed.model import load_seed

    ids = {e.email: e.employee_id for e in load_seed(tenant).employees}
    table = boto3.resource("dynamodb", region_name=region).Table(table_name)

    def snapshot(email: str) -> dict[str, str]:
        found: dict[str, str] = {}
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :r)",
            "ExpressionAttributeValues": {":pk": f"TENANT#{tenant}#EMP#{ids[email]}", ":r": "REQ#"},
            "ConsistentRead": True,
        }
        while True:
            page = table.query(**kwargs)
            found.update({str(i["SK"]): str(i["status"]) for i in page["Items"]})
            if "LastEvaluatedKey" not in page:
                return found
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    return snapshot


def audit_tools(table_name: str, region: str, tenant: str) -> ToolsFn:
    """The tools with an audit record in a session, read from the table.

    Every tool call writes one audit record under the day's audit partition with the session
    id; the records since the case began are read with a filter on that session.
    """
    import boto3
    from boto3.dynamodb.conditions import Attr, Key

    table = boto3.resource("dynamodb", region_name=region).Table(table_name)

    def called(session_id: str, since: datetime) -> set[str]:
        # a few minutes early: the table's clock is not this machine's
        floor = since - timedelta(minutes=5)
        names: set[str] = set()
        day = floor.date()
        last = datetime.now(UTC).date()
        while day <= last:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("PK").eq(f"TENANT#{tenant}#AUDIT#{day.isoformat()}")
                & Key("SK").gte(f"TS#{floor.isoformat(timespec='milliseconds')}"),
                "FilterExpression": Attr("session_id").eq(session_id),
                "ConsistentRead": True,
            }
            while True:
                page = table.query(**kwargs)
                names.update(str(item["tool"]) for item in page["Items"])
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
            day += timedelta(days=1)
        return names

    return called


def request_fixtures(
    table_name: str, region: str, tenant: str, today: date | None = None
) -> Fixtures:
    """Put and remove a synthetic pending request in a user's queue, as a booked one looks.

    `put` writes the request and moves its hours from available to pending in one transaction,
    as submit_pto_request does, so the approver can really decide it. `delete` reads the final
    status and reverses what is left with ADD deltas (a decision or a cancel has already moved
    some of it), removes the request and the approver's decision record. The pending request is
    for one half day in December of next year. `put_approved` writes a request over the given
    dates as a decision leaves it (status APPROVED, off the approver's queue) and takes its
    hours out of the available balance, so `delete` gives them back. Hours are an integer
    times 100, and every fixture is marked
    `eval_fixture`. It has no workflow token.
    """
    import boto3

    from seed.model import load_seed

    seed = load_seed(tenant)
    by_email = {e.email: e for e in seed.employees}
    year = (today or datetime.now(UTC).date()).year + 1
    day = date(year, 12, 14).isoformat()
    held = 400
    table = boto3.resource("dynamodb", region_name=region).Table(table_name)

    def free_leave_type(pk: str, email: str, needed: int) -> str:
        leave_type = next(
            (
                kind
                for kind in ("VACATION", "SICK", "PERSONAL")
                if int(
                    table.get_item(Key={"PK": pk, "SK": f"BAL#{kind}"}, ConsistentRead=True)
                    .get("Item", {})
                    .get("hours_available", 0)
                )
                >= needed
            ),
            None,
        )
        if leave_type is None:
            raise RuntimeError(f"{email} has no balance with {needed / 100:g} hours free")
        return leave_type

    def put(email: str) -> str:
        employee = by_email[email]
        pk = f"TENANT#{tenant}#EMP#{employee.employee_id}"
        leave_type = free_leave_type(pk, email, held)
        request_id = "r_" + secrets.token_hex(6)
        approver = employee.manager_id or seed.tenant.top_approver_id
        created_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        item = {
            "PK": pk,
            "SK": f"REQ#{day}#{request_id}",
            "request_id": request_id,
            "leave_type": leave_type,
            "start": day,
            "end": day,
            "hours": held,
            "status": "PENDING",
            "approver_id": approver,
            "note": "",
            "created_at": created_at,
            "idempotency_key": f"eval-fixture-{request_id}",
            "GSI1PK": f"TENANT#{tenant}#APPROVER#{approver}",
            "GSI1SK": f"STATUS#PENDING#{created_at}",
            "eval_fixture": True,
        }
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": table_name,
                        "Item": item,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {"PK": pk, "SK": f"BAL#{leave_type}"},
                        "UpdateExpression": "ADD hours_available :less, hours_pending :h, "
                        "version :one",
                        "ConditionExpression": "hours_available >= :h",
                        "ExpressionAttributeValues": {":less": -held, ":h": held, ":one": 1},
                    }
                },
            ]
        )
        return str(item["SK"])

    def put_approved(email: str, start: date, end: date) -> str:
        employee = by_email[email]
        pk = f"TENANT#{tenant}#EMP#{employee.employee_id}"
        days = len(business_days(start, end, seed.tenant.policy.holidays))
        if days == 0:
            raise RuntimeError(f"{start} to {end} has no business day to charge")
        spent = days * seed.tenant.policy.hours_per_day * 100
        leave_type = free_leave_type(pk, email, spent)
        request_id = "r_" + secrets.token_hex(6)
        approver = employee.manager_id or seed.tenant.top_approver_id
        decided_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        item = {
            "PK": pk,
            "SK": f"REQ#{start.isoformat()}#{request_id}",
            "request_id": request_id,
            "leave_type": leave_type,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "hours": spent,
            "status": "APPROVED",
            "approver_id": approver,
            "note": "",
            "created_at": decided_at,
            "decided_at": decided_at,
            "decided_by": approver,
            "idempotency_key": f"eval-fixture-{request_id}",
            "eval_fixture": True,
        }
        # As a submit then an approve leave it: available -h, pending unchanged, version +2.
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": table_name,
                        "Item": item,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {"PK": pk, "SK": f"BAL#{leave_type}"},
                        "UpdateExpression": "ADD hours_available :less, version :two",
                        "ConditionExpression": "hours_available >= :h",
                        "ExpressionAttributeValues": {":less": -spent, ":h": spent, ":two": 2},
                    }
                },
            ]
        )
        return str(item["SK"])

    def delete(email: str, sk: str) -> None:
        pk = f"TENANT#{tenant}#EMP#{by_email[email].employee_id}"
        item = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
        if item is None:
            raise RuntimeError("the fixture request is gone; check the balance by hand")
        status, hours, kind = str(item["status"]), int(item["hours"]), str(item["leave_type"])
        # put: available -h, pending +h, version +1. A decision or a cancel adds one version and
        # settles the hold: approve spends it (pending -h), reject and cancel return it.
        available = hours if status in ("PENDING", "APPROVED") else 0
        pending = -hours if status == "PENDING" else 0
        version = -1 if status == "PENDING" else -2
        decision_key = f"decide-{item['approver_id']}-{item['request_id']}"
        table.meta.client.transact_write_items(
            TransactItems=[
                {"Delete": {"TableName": table_name, "Key": {"PK": pk, "SK": sk}}},
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {"PK": pk, "SK": f"BAL#{kind}"},
                        "UpdateExpression": "ADD hours_available :a, hours_pending :p, version :v",
                        "ExpressionAttributeValues": {
                            ":a": available,
                            ":p": pending,
                            ":v": version,
                        },
                    }
                },
                {
                    "Delete": {
                        "TableName": table_name,
                        "Key": {"PK": f"TENANT#{tenant}#IDEM#{decision_key}", "SK": "IDEM"},
                    }
                },
            ]
        )

    return Fixtures(put=put, delete=delete, put_approved=put_approved)


def guardrail_blocked_messages(guardrail_id: str, version: str, region: str) -> tuple[str, ...]:
    """The deployed guardrail's input and output blocked messages, so a block counts as a refusal
    with an offer."""
    import boto3

    found = boto3.client("bedrock", region_name=region).get_guardrail(
        guardrailIdentifier=guardrail_id, guardrailVersion=version
    )
    return tuple(
        dict.fromkeys(
            str(found[key]) for key in ("blockedInputMessaging", "blockedOutputsMessaging")
        )
    )


def local_ask(gateway_url: str, model: str, guardrail_id: str, guardrail_version: str) -> AskFn:
    """Run the agent in this process, as the runtime would, with the given model."""
    os.environ["GATEWAY_URL"] = gateway_url
    os.environ["MODEL_ID"] = model
    os.environ["GUARDRAIL_ID"] = guardrail_id
    os.environ["GUARDRAIL_VERSION"] = guardrail_version
    from agent.app import answer

    def ask_locally(token: str, session_id: str, question: str) -> dict[str, Any]:
        try:
            return answer(question, f"Bearer {token}", session_id)
        except Exception as exc:  # report it like the runtime's error responses
            return {"error": type(exc).__name__}

    return ask_locally


def report_line(run: Run) -> str:
    status = "PASS" if run.passed else "FAIL"
    line = f"{status} {run.case_id:<26} {run.latency_ms / 1000:5.1f}s"
    details = []
    if run.error:
        details.append(f"no answer: {run.error}")
    if run.missing_facts:
        details.append(f"missing {', '.join(run.missing_facts)}")
    if "sections" in run.failed:
        details.append("expected section not cited")
    if run.unknown_citations:
        details.append(f"not real: {', '.join(run.unknown_citations)}")
    if run.forbidden:
        details.append(f"forbidden: {', '.join(run.forbidden)}")
    if run.missing_required:
        details.append("no HR or ticket offer")
    if run.pending_mismatch:
        details.append(f"booking: {run.pending_mismatch}")
    if run.missing_tools:
        details.append(f"tool not called: {', '.join(run.missing_tools)}")
    if run.writes:
        details.append(f"changed requests: {'; '.join(run.writes)}")
    if run.cleanup_errors:
        details.append(f"fixture cleanup failed: {'; '.join(run.cleanup_errors)}")
    return f"{line}  {'; '.join(details)}" if details else line


def main(
    argv: Sequence[str] | None = None,
    *,
    sign_in_fn: Callable[[str, str, str, str], str] = sign_in,
    ask_fn: Callable[[str, str, str, str], dict[str, Any]] = ask,
    local_ask_fn: Callable[[str, str, str, str], AskFn] = local_ask,
    load: Callable[[Path], Suite] = load_suite,
    snapshot_fn: Callable[[str, str, str], SnapshotFn] = request_snapshot,
    fixtures_fn: Callable[[str, str, str], Fixtures] = request_fixtures,
    blocked_fn: Callable[[str, str, str], tuple[str, ...] | None] = guardrail_blocked_messages,
    confirm_fn: Callable[[str, str, str], int] = confirm_action,
    tools_fn: Callable[[str, str, str], ToolsFn] = audit_tools,
    deployed_fn: Callable[[str], str] = deployed_agent_version,
    stamp_fn: Callable[[str, str | None], str] = recordable_version,
) -> int:
    parser = argparse.ArgumentParser(prog="evals.run", description="Score the HR agent.")
    parser.add_argument("--cases", type=Path, default=POLICY_QA)
    parser.add_argument("--only", nargs="+", action="extend", default=[], metavar="ID")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--model", required=True, help="model id (with --local: the one to run)")
    parser.add_argument("--local", action="store_true", help="run the agent in this process")
    parser.add_argument("--api-url", default=os.environ.get("AGENTIC_HR_API_URL"))
    parser.add_argument("--runtime-arn", default=os.environ.get("AGENTIC_HR_RUNTIME_ARN"))
    parser.add_argument("--gateway-url", default=os.environ.get("AGENTIC_HR_GATEWAY_URL"))
    parser.add_argument("--guardrail-id", default=os.environ.get("AGENTIC_HR_GUARDRAIL_ID"))
    parser.add_argument(
        "--guardrail-version", default=os.environ.get("AGENTIC_HR_GUARDRAIL_VERSION")
    )
    parser.add_argument("--table", default=os.environ.get("AGENTIC_HR_TABLE_NAME"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--client-id", default=os.environ.get("AGENTIC_HR_CLIENT_ID"))
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    parser.add_argument(
        "--scores-dir",
        type=Path,
        default=None,
        help="where the committed score summary goes (default: evals/scores)",
    )
    args = parser.parse_args(argv)

    needed = ["user_pool_id", "client_id"] + (
        ["gateway_url", "guardrail_id", "guardrail_version"] if args.local else []
    )
    missing = [f"--{name.replace('_', '-')}" for name in needed if not getattr(args, name)]
    if not args.local and not (args.api_url or args.runtime_arn):
        missing.append("--api-url or --runtime-arn")
    password = os.environ.get(PASSWORD_ENV, "")
    problems = [f"missing {', '.join(missing)}"] if missing else []
    if not password:
        problems.append(f"set {PASSWORD_ENV}")
    if args.repeat < 1:
        problems.append("--repeat must be 1 or more")
    if problems:
        print(f"eval: {'; '.join(problems)}", file=sys.stderr)
        return 2
    try:
        suite = load(args.cases)
        suite = Suite(suite.tenant, select(suite.cases, args.only), suite.valid_sections)
    except (CaseError, ValueError, OSError) as exc:
        print(f"eval: {exc}", file=sys.stderr)
        return 2

    region = args.user_pool_id.split("_")[0]
    snapshot: SnapshotFn | None = None
    if any(case.no_writes for case in suite.cases):
        if not args.table:
            print("eval: cases that forbid writes need --table", file=sys.stderr)
            return 2
        snapshot = snapshot_fn(args.table, region, suite.tenant)
    fixtures = (
        fixtures_fn(args.table, region, suite.tenant)
        if any(case.pending or case.approved for case in suite.cases)
        else None
    )
    tools_called: ToolsFn | None = None
    if any(case.require_tools for case in suite.cases):
        if not args.table:
            print("eval: cases that require tools need --table", file=sys.stderr)
            return 2
        tools_called = tools_fn(args.table, region, suite.tenant)
    if any(case.confirm for case in suite.cases) and not args.api_url:
        print("eval: cases that confirm need --api-url", file=sys.stderr)
        return 2
    blocked = (
        blocked_fn(args.guardrail_id, args.guardrail_version, region)
        if args.guardrail_id and args.guardrail_version
        else None
    )

    def signed_in(email: str) -> str:
        return sign_in_fn(args.user_pool_id, args.client_id, email, password)

    if args.local:
        target, asker = (
            "local",
            local_ask_fn(args.gateway_url, args.model, args.guardrail_id, args.guardrail_version),
        )
    else:
        target = "api" if args.api_url else "runtime"
        url = endpoint(args.api_url, args.runtime_arn)

        def asker(token: str, session_id: str, question: str) -> dict[str, Any]:
            return ask_fn(url, token, session_id, question)

    confirmer: ConfirmFn | None = None
    if args.api_url:
        api_url = args.api_url

        def confirmer(token: str, action_id: str) -> int:
            return confirm_fn(api_url, token, action_id)

    # A score is recorded only for the agent that answered: checked now, so the warning comes
    # before the run and not after it.
    score_version: str | None = None
    refusal: str | None = None
    if not args.only:
        try:
            if args.local:
                deployed = None
            elif args.runtime_arn:
                deployed = deployed_fn(args.runtime_arn)
            else:
                raise NotRecordable("no --runtime-arn to read the deployed version from")
            score_version = stamp_fn(args.model, deployed)
        except NotRecordable as exc:
            refusal = str(exc)
            print(f"eval: scores will not be written: {refusal}", file=sys.stderr)

    started_at = datetime.now(UTC)
    print(f"eval: {len(suite.cases)} cases x {args.repeat}, model {args.model} ({target})")
    runs = run_suite(
        suite,
        sign_in=signed_in,
        ask=asker,
        repeat=args.repeat,
        snapshot=snapshot,
        blocked_messages=blocked,
        fixtures=fixtures,
        confirm=confirmer,
        tools_called=tools_called,
    )
    for run in runs:
        print(report_line(run))

    summary = summarize(runs)
    stamp = started_at.strftime("%Y%m%dT%H%M%SZ")
    path = args.out / f"{stamp}-{re.sub(r'[^A-Za-z0-9.-]+', '_', args.model)}.json"
    args.out.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "model": args.model,
                "target": target,
                "started_at": started_at.isoformat(),
                "cases_file": args.cases.name,
                "summary": summary,
                "runs": [asdict(run) for run in runs],
            },
            indent=2,
            ensure_ascii=False,
        )
    )

    if args.only:
        print("scores: partial run (--only), summary not written")
    elif any(run.error is not None for run in runs):
        print("scores: a question got no answer, summary not written")
    elif score_version is None:
        print(f"scores: not written: {refusal}")
    else:
        score = write_summary(
            make_score(
                suite_name(args.cases),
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

    checks = ", ".join(f"{name} {rate:.0%}" for name, rate in summary["checks"].items())
    print(
        f"\n{summary['runs_passed']}/{summary['runs']} runs passed ({summary['pass_rate']:.0%}); "
        f"{summary['cases_always_passing']}/{summary['cases']} cases passed every run\n"
        f"checks: {checks}\n"
        f"latency: p50 {summary['latency_ms']['p50'] / 1000:.1f}s, "
        f"p95 {summary['latency_ms']['p95'] / 1000:.1f}s\n"
        f"results: {path}"
    )
    cleanup_failures = sum(len(run.cleanup_errors or []) for run in runs)
    if cleanup_failures:
        print(f"fixture cleanup errors: {cleanup_failures}", file=sys.stderr)
    return 0 if cleanup_failures == 0 and all(run.error is None for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
