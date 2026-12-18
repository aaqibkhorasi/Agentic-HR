"""find_candidate_dates on the deployed gateway and tool, as seeded Acme users.

Liam (e005, Engineering) has six peers and the manager Sofia (e004), so team load is used. Zoe
(e018, Operations) has two peers, so it is not. Leave fixtures are requests written straight to
the table (test-only, marked eval_fixture) and removed after each test. Nothing is booked: the
submit check stops at the proposal.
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
NAMES = (
    "Morgan|Priya|Daniel|Sofia|Ava|Noah|Mia|Ethan|Isla|Lucas|Grace|Owen|Chloe|Mateo|Hannah"
    "|Ravi|Zoe|Samuel|Elena|Liam"
)
OTHER_PEOPLE = re.compile(rf"\be0\d\d\b|\br_[0-9a-f]{{6,}}|\b(?:{NAMES})\b|@acme")
MANAGER = "e004"  # Sofia, Liam's manager


def _year() -> int:
    return datetime.now(UTC).date().year


def _month() -> str:
    """A month far enough ahead for notice, and inside the tool's year range."""
    return f"{_year() + 1}-09"


def _month_span() -> tuple[str, str]:
    first = date.fromisoformat(f"{_month()}-01")
    return first.isoformat(), (first.replace(day=28) + timedelta(days=4, weeks=1)).isoformat()


def _table() -> Any:
    return boto3.resource("dynamodb", region_name=USER_POOL_ID.split("_")[0]).Table(TABLE)


@contextmanager
def leave(
    start: str, end: str, employees: tuple[str, ...], status: str = "APPROVED"
) -> Iterator[None]:
    """Test-only: a request with this status for each employee, removed on exit."""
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
                    "status": status,
                    "approver_id": MANAGER,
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


def test_approved_peer_leave_is_counted_exactly(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    # Peers are off all month, so every window carries the same load and the earliest two
    # stay on top: their counts are exact.
    liam = token(LIAM)
    baseline = find(liam, days=3)
    assert [c["team_load_total"] for c in baseline["candidates"]] == [0, 0], baseline
    first, last = _month_span()
    with leave(first, last, PEERS):
        after = find(liam, days=3)
    assert [c["start"] for c in after["candidates"]] == [c["start"] for c in baseline["candidates"]]
    for c in after["candidates"]:
        assert c["team_load_total"] == len(PEERS) * c["business_days"], c
        assert c["team_load_max"] == len(PEERS), c
    assert OTHER_PEOPLE.search(json.dumps(after)) is None
    assert find(liam, days=3)["candidates"][0]["team_load_total"] == 0  # fixtures removed


def test_an_approved_peer_request_moves_the_best_window_away(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam = token(LIAM)
    top = find(liam, days=3)["candidates"][0]
    with leave(top["start"], top["end"], PEERS):
        after = find(liam, days=3)
    assert after["candidates"][0]["start"] != top["start"]
    assert all(c["start"] != top["start"] or c["team_load_total"] > 0 for c in after["candidates"])


def test_pending_peer_leave_is_not_counted(token: Callable[[str], str]) -> None:  # noqa: F811
    liam = token(LIAM)
    baseline = find(liam, days=3)["candidates"]
    first, last = _month_span()
    with leave(first, last, PEERS, status="PENDING"):
        again = find(liam, days=3)["candidates"]
    assert [(c["start"], c["team_load_total"], c["team_load_max"]) for c in again] == [
        (c["start"], c["team_load_total"], c["team_load_max"]) for c in baseline
    ]
    assert all(c["team_load_total"] == 0 and c["team_load_max"] == 0 for c in again)


def test_own_and_manager_leave_do_not_count_as_team_load(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam = token(LIAM)
    first, last = _month_span()
    month_end = date.fromisoformat(f"{_month()}-20").isoformat()
    # The manager is off all month; Liam himself is off from the 20th. Neither is a peer.
    with leave(first, last, (MANAGER,)), leave(month_end, last, ("e005",)):
        result = find(liam, days=3)
    assert result["candidates"], result
    for c in result["candidates"]:
        assert c["team_load_total"] == 0 and c["team_load_max"] == 0, c
        assert c["end"] < month_end  # his own approved leave blocks overlapping windows


def test_a_small_team_gets_no_load_fields(token: Callable[[str], str]) -> None:  # noqa: F811
    zoe = token(ZOE)
    first, last = _month_span()
    with leave(first, last, ("e019",)):
        result = find(zoe, days=3)
    assert result["status"] == "OK" and result["candidates"]
    for c in result["candidates"]:
        assert "team_load_total" not in c and "team_load_max" not in c
        assert isinstance(c["hours"], int)
    assert OTHER_PEOPLE.search(json.dumps(result)) is None


# Expected outcome for each input: the tool's own INVALID_INPUT message, or the gateway's
# schema check (days is an integer) for values that are not whole numbers.
TOOL_REFUSALS = [
    ({"month": "2027-13", "days": 3}, "month must be in YYYY-MM form"),
    ({"month": "next month", "days": 3}, "month must be in YYYY-MM form"),
    ({"month": "1999-01", "days": 3}, f"month must be from {_year() - 1} to {_year() + 2}"),
    ({"month": "2027-09", "days": 0}, "days must be a whole number from 1 to 10"),
    ({"month": "2027-09", "days": 11}, "days must be a whole number from 1 to 10"),
    (
        {"month": "2027-09", "days": 3, "leave_type": "BEREAVEMENT"},
        "leave_type must be one of VACATION, SICK, PERSONAL",
    ),
]
GATEWAY_REFUSALS = [
    ({"month": "2027-09", "days": 2.5}, "number found, integer expected"),
    ({"month": "2027-09", "days": "many"}, "string found, integer expected"),
    ({"month": "2027-09", "days": "5"}, "string found, integer expected"),
    ({"month": "2027-09"}, "Missing required field(s): 'days'"),
]


@pytest.mark.parametrize(("args", "message"), TOOL_REFUSALS)
def test_the_tool_refuses_invalid_input_with_its_own_message(
    token: Callable[[str], str],  # noqa: F811
    args: dict[str, Any],
    message: str,
) -> None:
    raw = call_raw(token(LIAM), "find_candidate_dates", args)
    assert raw["status"] == "success", raw
    assert json.loads(raw["content"][0]["text"]) == {"status": "INVALID_INPUT", "message": message}


@pytest.mark.parametrize(("args", "message"), GATEWAY_REFUSALS)
def test_the_gateway_schema_refuses_non_integer_days(
    token: Callable[[str], str],  # noqa: F811
    args: dict[str, Any],
    message: str,
) -> None:
    raw = call_raw(token(LIAM), "find_candidate_dates", args)
    assert raw["status"] == "error", raw
    assert "ValidationException" in raw["content"][0]["text"]
    assert message in raw["content"][0]["text"]


@pytest.mark.parametrize("days", [5, 5.0])
def test_a_whole_number_of_days_is_accepted(
    token: Callable[[str], str],  # noqa: F811
    days: Any,
) -> None:
    raw = call_raw(token(LIAM), "find_candidate_dates", {"month": _month(), "days": days})
    assert raw["status"] == "success", raw
    reply = json.loads(raw["content"][0]["text"])
    assert reply["status"] == "OK" and reply["days"] == 5, reply


def test_the_top_candidate_passes_the_booking_proposal(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam = token(LIAM)
    for candidate in find(liam, days=3)["candidates"]:
        # The proposal writes a pending-action row that the table's TTL removes after 15
        # minutes (expires_at) and one audit row; audit rows are append-only by design and
        # every integration test that calls a tool leaves them. Nothing is booked.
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
    assert result["balance"] == {
        "available_hours_display": "4.00",
        "needed_hours_display": "40.00",
        "short_by_hours_display": "36.00",
    }
    assert OTHER_PEOPLE.search(json.dumps(result)) is None
