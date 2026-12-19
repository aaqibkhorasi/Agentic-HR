"""The manager briefing on the deployed dev stack, end to end.

Liam (e005, Engineering, manager Sofia e004) books vacation and sick leave. The approval
workflow's briefing step writes `briefing` on the request item. The tests check its facts
against the table (computed here from the items, not with rules/briefing.py), that no peer
name is in it, that a model summary is kept only when it passes validate_summary, that the
manager's GET /inbox shows the same lines, that a sick request gets only the label, and that
each briefing has one audit record. Everything booked is cancelled and deleted afterwards.
Needs the applied workflows, api and web modules and `make seed TENANT=acme`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key

from rules.briefing import PROTECTED_LABEL, BriefingFacts, stored_lines, validate_summary
from tests.integration.confirm import confirm_and_call
from tests.integration.test_approval import (
    LIAM_ID,
    TENANT,
    _require_workflow_stack,  # noqa: F401  (autouse fixture)
    wait_for,
)
from tests.integration.test_inbox_api import (
    _require_web_stack,  # noqa: F401  (autouse fixture)
    api,
)
from tests.integration.test_manager import (
    SOFIA,
    _balance_key,
    _execution_succeeds,
    _request_key,
    _table,
    _wait_for_token,
)
from tests.integration.test_requests import (
    LIAM,
    delete_request,
    three_days_ahead,
    token,  # noqa: F401  (fixture)
)
from tools.shared.hours import hours as hours_text

pytestmark = pytest.mark.integration

SUMMARY_STATUSES = {"ok", "rejected", "error", "skipped"}


@contextmanager
def booked_as_liam(liam: str, leave_type: str, start: str, end: str) -> Iterator[dict[str, Any]]:
    """Submit and confirm a request; cancel and delete it afterwards."""
    result = confirm_and_call(
        liam,
        "submit_pto_request",
        {"start": start, "end": end, "leave_type": leave_type},
    )
    try:
        yield result
    finally:
        if result.get("status") == "PENDING":
            confirm_and_call(liam, "cancel_pto_request", {"request_id": result["request_id"]})
            _execution_succeeds(result["request_id"])
            delete_request(result["request_id"], result["start"])


def _briefing_of(start: str, request_id: str) -> dict[str, Any]:
    def stored() -> dict[str, Any] | None:
        item = _table().get_item(Key=_request_key(start, request_id), ConsistentRead=True)
        found = item.get("Item", {}).get("briefing")
        return dict(found) if found else None

    return dict(wait_for(stored, "the briefing on the request", seconds=90))


def _query_all(**kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        page = _table().query(ConsistentRead=True, **kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _employees() -> list[dict[str, Any]]:
    return _query_all(
        KeyConditionExpression=Key("PK").eq(f"TENANT#{TENANT}") & Key("SK").begins_with("EMP#")
    )


def _meta() -> dict[str, Any]:
    return dict(_table().get_item(Key={"PK": f"TENANT#{TENANT}", "SK": "META"})["Item"])


def _audit_records(request_id: str) -> list[dict[str, Any]]:
    today = datetime.now(UTC).date()
    found: list[dict[str, Any]] = []
    for day in (today - timedelta(days=1), today, today + timedelta(days=1)):
        found += _query_all(
            KeyConditionExpression=Key("PK").eq(f"TENANT#{TENANT}#AUDIT#{day.isoformat()}")
        )
    return [
        r
        for r in found
        if r.get("tool") == "brief" and r.get("inputs", {}).get("request_id") == request_id
    ]


def _business_days(start: date, end: date, holidays: set[str]) -> list[date]:
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    return [d for d in days if d.weekday() < 5 and d.isoformat() not in holidays]


def test_vacation_briefing_facts_match_the_table_and_the_inbox_shows_them(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam, sofia = token(LIAM), token(SOFIA)
    start, end = three_days_ahead(26)
    other_start, other_end = three_days_ahead(30)

    # A second PENDING request on the same balance, so counting it twice (or not at all)
    # would give a different exact number than the right one.
    with booked_as_liam(liam, "VACATION", other_start, other_end) as other:
        assert other["status"] == "PENDING", other
        balance = _table().get_item(Key=_balance_key(), ConsistentRead=True)["Item"]
        # Submit moves hours from available to pending, so stored available is already net
        # of every pending request.
        available, pending_before = int(balance["hours_available"]), int(balance["hours_pending"])
        assert pending_before > 0
        _check_vacation(liam, sofia, start, end, available)


def _check_vacation(
    liam: str,
    sofia: str,
    start: str,
    end: str,
    available: int,
) -> None:
    with booked_as_liam(liam, "VACATION", start, end) as result:
        assert result["status"] == "PENDING", result
        request_id = result["request_id"]
        submitted = datetime.now(UTC).date()
        briefing = _briefing_of(start, request_id)
        item = _table().get_item(Key=_request_key(start, request_id), ConsistentRead=True)["Item"]
        facts = briefing["facts"]
        meta = _meta()

        # The request and the balance after it.
        holidays = set(meta["policy"]["holidays"])
        days = _business_days(date.fromisoformat(start), date.fromisoformat(end), holidays)
        assert facts["request"]["leave_type"] == "VACATION"
        assert facts["request"]["business_days"] == len(days)
        assert facts["request"]["hours"] == hours_text(int(item["hours"]))
        assert facts["balance_after"] == hours_text(available - int(item["hours"]))

        # Notice given versus the policy minimum (3 or more days of vacation: calendar days).
        notice = meta["policy"]["notice"]
        assert len(days) >= int(notice["long_leave_min_days"])
        assert facts["notice"]["unit"] == "days"
        assert facts["notice"]["minimum"] == int(notice["long_leave_days"])
        assert abs(facts["notice"]["given"] - (date.fromisoformat(start) - submitted).days) <= 1

        # Team overlap, counted from the peers' own request items.
        peers = [
            e for e in _employees() if e.get("manager_id") == "e004" and e["SK"] != f"EMP#{LIAM_ID}"
        ]
        off: dict[date, set[str]] = {}
        for peer in peers:
            reqs = _query_all(
                KeyConditionExpression=Key("PK").eq(f"TENANT#{TENANT}#{peer['SK']}")
                & Key("SK").begins_with("REQ#")
            )
            for req in reqs:
                if req["status"] not in ("APPROVED", "PENDING"):
                    continue
                for day in days:
                    if req["start"] <= day.isoformat() <= req["end"]:
                        off.setdefault(day, set()).add(str(peer["SK"]))
        overlap = facts["team_overlap"]
        assert overlap["team_size"] == len(peers)
        assert overlap["peers_off_max"] == max((len(v) for v in off.values()), default=0)
        assert overlap["days_with_peers_off"] == len(off)

        # No peer names or ids anywhere in the stored briefing.
        text = json.dumps(briefing, default=str)
        for employee in _employees():
            ident = str(employee["SK"]).removeprefix("EMP#")
            for word in [*str(employee["name"]).split(), ident]:
                assert not re.search(rf"\b{re.escape(word)}\b", text, re.I), (ident, word)

        # The summary is optional; when kept it passed validation.
        assert briefing["summary_status"] in SUMMARY_STATUSES, briefing
        if briefing["summary_status"] == "ok":
            assert (
                validate_summary(
                    briefing["summary"],
                    _facts_of(facts, item),
                )
                is None
            )
        else:
            assert "summary" not in briefing

        # The manager's inbox shows the stored lines.
        _wait_for_token(start, request_id)
        status, inbox = api("/inbox", bearer=sofia)
        assert status == 200, inbox
        queued = next(r for r in inbox["requests"] if r["request_id"] == request_id)
        assert queued["briefing_lines"] == stored_lines(briefing)

        # One audit record for the briefing.
        records = _audit_records(request_id)
        assert len(records) == 1, records
        assert records[0]["result"]["summary_status"] == briefing["summary_status"]


def test_sick_leave_briefing_is_only_the_protected_label(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam, sofia = token(LIAM), token(SOFIA)
    start, end = three_days_ahead(27)

    with booked_as_liam(liam, "SICK", start, end) as result:
        assert result["status"] == "PENDING", result
        request_id = result["request_id"]
        briefing = _briefing_of(start, request_id)
        assert briefing["label"] == PROTECTED_LABEL
        assert "facts" not in briefing and "flags" not in briefing and "summary" not in briefing
        assert briefing["summary_status"] == "protected"

        _wait_for_token(start, request_id)
        status, inbox = api("/inbox", bearer=sofia)
        assert status == 200, inbox
        queued = next(r for r in inbox["requests"] if r["request_id"] == request_id)
        assert queued["briefing_lines"] == [PROTECTED_LABEL]

        records = _audit_records(request_id)
        assert len(records) == 1, records
        assert records[0]["result"]["protected"] is True


def _facts_of(facts: dict[str, Any], item: dict[str, Any]) -> BriefingFacts:
    """Rebuild the facts object from the stored dict so validate_summary can check a summary."""
    from rules.briefing import Notice

    request, overlap, notice = facts["request"], facts["team_overlap"], facts["notice"]
    balance_after = _to_hundredths(facts["balance_after"])
    return BriefingFacts(
        leave_type=request["leave_type"],
        start=date.fromisoformat(request["start"]),
        end=date.fromisoformat(request["end"]),
        business_days=int(request["business_days"]),
        hours=int(item["hours"]),
        peers_off_max=int(overlap["peers_off_max"]),
        days_with_peers_off=int(overlap["days_with_peers_off"]),
        team_size=int(overlap["team_size"]),
        balance_after=balance_after,
        notice=None
        if notice is None
        else Notice(int(notice["given"]), int(notice["minimum"]), notice["unit"]),
        events=tuple(facts["team_events"]),
    )


def _to_hundredths(text: str) -> int:
    from decimal import Decimal

    return int(Decimal(text) * 100)
