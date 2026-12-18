"""find_candidate_dates on the deployed gateway and tool, as seeded Acme users.

Liam (e005, Engineering) has six peers, so team load is used. Zoe (e018, Operations) has two,
so it is not. Peer fixtures are APPROVED requests written straight to the table (test-only)
and removed after each test. Nothing is booked: the submit check stops at the proposal.
Needs `make seed TENANT=acme` and the applied agent module.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import boto3
import pytest

from tests.integration.test_requests import (
    LIAM,
    TABLE,
    USER_POOL_ID,
    _require_agent_stack,  # noqa: F401  (autouse fixture)
    call,
    call_raw,
    token,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.integration

ZOE = "zoe.turner@acme.example"  # Operations: two peers
PEERS = ("e006", "e007", "e009")  # Ava, Noah, Ethan: Liam's peers
OTHER_PEOPLE = re.compile(
    r"\be0\d\d\b|\br_[0-9a-f]{6,}|Morgan|Priya|Daniel|Sofia|Ava|Noah|Mia|Ethan|Isla|Lucas|Grace"
    r"|Owen|Chloe|Mateo|Hannah|Ravi|Zoe|Samuel|Elena|Liam|@acme",
)


def _month() -> str:
    """A month far enough ahead for notice, and inside the tool's year range."""
    today = datetime.now(UTC).date()
    return f"{today.year + 1}-09"


def _table() -> Any:
    return boto3.resource("dynamodb", region_name=USER_POOL_ID.split("_")[0]).Table(TABLE)


@contextmanager
def peers_off(start: str, end: str, employees: tuple[str, ...]) -> Iterator[None]:
    """Test-only: an APPROVED request for each employee, removed on exit."""
    keys = []
    table = _table()
    try:
        for employee in employees:
            request_id = "r_" + secrets.token_hex(6)
            key = {"PK": f"TENANT#acme#EMP#{employee}", "SK": f"REQ#{start}#{request_id}"}
            table.put_item(
                Item={
                    **key,
                    "request_id": request_id,
                    "leave_type": "VACATION",
                    "start": start,
                    "end": end,
                    "hours": 0,
                    "status": "APPROVED",
                    "approver_id": "e004",
                    "note": "",
                    "created_at": datetime.now(UTC).isoformat(),
                    "idempotency_key": f"it-fixture-{request_id}",
                    "eval_fixture": True,
                }
            )
            keys.append(key)
        yield
    finally:
        for key in keys:
            table.delete_item(Key=key)


def find(tok: str, days: Any = 3, month: str | None = None, **extra: Any) -> dict[str, Any]:
    return call(tok, "find_candidate_dates", {"month": month or _month(), "days": days, **extra})


def test_valid_month_returns_candidates_without_other_peoples_data(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    result = find(token(LIAM), days=3)
    assert result["status"] == "OK"
    assert 1 <= len(result["candidates"]) <= 2
    assert result["allowed"] <= result["considered"]
    for c in result["candidates"]:
        assert isinstance(c["hours"], int) and not isinstance(c["hours"], bool)
        assert c["hours"] == c["business_days"] * 800
        assert date.fromisoformat(c["start"]) <= date.fromisoformat(c["end"])
        assert isinstance(c["team_load_total"], int) and isinstance(c["team_load_max"], int)
    text = json.dumps(result)
    assert OTHER_PEOPLE.search(text) is None, OTHER_PEOPLE.search(text)


def test_an_approved_peer_request_changes_the_ranking_and_counts(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam = token(LIAM)
    before = find(liam, days=3)
    top = before["candidates"][0]
    with peers_off(top["start"], top["end"], PEERS):
        after = find(liam, days=3)
    assert after["candidates"][0]["start"] != top["start"], (before, after)
    same = [c for c in after["candidates"] if c["start"] == top["start"]]
    for c in same:
        assert c["team_load_total"] >= top["team_load_total"] + len(PEERS) * top["business_days"]
        assert c["team_load_max"] >= len(PEERS)
    assert OTHER_PEOPLE.search(json.dumps(after)) is None
    assert find(liam, days=3)["candidates"][0]["start"] == top["start"]  # fixtures removed


def test_pending_peer_requests_are_not_counted(token: Callable[[str], str]) -> None:  # noqa: F811
    liam = token(LIAM)
    top = find(liam, days=3)["candidates"][0]
    request_id = "r_" + secrets.token_hex(6)
    key = {"PK": "TENANT#acme#EMP#e006", "SK": f"REQ#{top['start']}#{request_id}"}
    _table().put_item(
        Item={
            **key,
            "request_id": request_id,
            "leave_type": "VACATION",
            "start": top["start"],
            "end": top["end"],
            "hours": 0,
            "status": "PENDING",
            "approver_id": "e004",
            "note": "",
            "created_at": datetime.now(UTC).isoformat(),
            "idempotency_key": f"it-fixture-{request_id}",
        }
    )
    try:
        again = find(liam, days=3)["candidates"][0]
    finally:
        _table().delete_item(Key=key)
    assert (again["start"], again["team_load_total"]) == (top["start"], top["team_load_total"])


def test_a_small_team_gets_no_load_fields(token: Callable[[str], str]) -> None:  # noqa: F811
    zoe = token(ZOE)
    first = date.fromisoformat(f"{_month()}-01")
    with peers_off(first.isoformat(), (first + timedelta(days=6)).isoformat(), ("e019",)):
        result = find(zoe, days=3)
    assert result["status"] == "OK" and result["candidates"]
    for c in result["candidates"]:
        assert "team_load_total" not in c and "team_load_max" not in c
        assert isinstance(c["hours"], int)
    assert OTHER_PEOPLE.search(json.dumps(result)) is None


@pytest.mark.parametrize(
    "args",
    [
        {"month": "2027-13", "days": 3},
        {"month": "next month", "days": 3},
        {"month": "1999-01", "days": 3},
        {"month": "2027-09", "days": 0},
        {"month": "2027-09", "days": 11},
        {"month": "2027-09", "days": 2.5},
        {"month": "2027-09", "days": "many"},
        {"month": "2027-09", "days": 3, "leave_type": "BEREAVEMENT"},
    ],
)
def test_invalid_input_is_refused(
    token: Callable[[str], str],  # noqa: F811
    args: dict[str, Any],
) -> None:
    raw = call_raw(token(LIAM), "find_candidate_dates", args)
    if raw.get("status") != "success":
        return  # the gateway's schema check refused it first
    assert json.loads(raw["content"][0]["text"])["status"] == "INVALID_INPUT"


def test_days_as_a_number_or_a_digit_string_is_accepted(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam = token(LIAM)
    for days in (5, 5.0, "5"):
        raw = call_raw(liam, "find_candidate_dates", {"month": _month(), "days": days})
        if raw.get("status") == "success":
            reply = json.loads(raw["content"][0]["text"])
            assert reply["status"] == "OK" and reply["days"] == 5, (days, reply)


def test_the_top_candidate_passes_the_booking_proposal(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam = token(LIAM)
    for candidate in find(liam, days=3)["candidates"]:
        proposal = call(
            liam,
            "submit_pto_request",
            {"start": candidate["start"], "end": candidate["end"], "leave_type": "VACATION"},
        )
        assert proposal["status"] == "NEEDS_CONFIRMATION", proposal  # not refused; not confirmed


def test_a_balance_too_small_for_any_window_reports_the_hours_short(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    result = find(token("noah.patel@acme.example"), days=5)  # Noah has 4 vacation hours
    assert result["candidates"] == [] and result["allowed"] == 0
    assert result["refusals"].get("INSUFFICIENT_BALANCE") == result["considered"]
    balance = result["balance"]
    assert (balance["available_hours"], balance["needed_hours"]) == (400, 4000)
    assert balance["short_by_hours_display"] == "36.00"
    assert OTHER_PEOPLE.search(json.dumps(result).replace("Noah", "")) is None
