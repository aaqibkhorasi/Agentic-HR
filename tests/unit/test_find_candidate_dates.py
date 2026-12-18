"""find_candidate_dates: ranked windows for the caller, with only counts of the team."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

from auth.pre_token import Identity
from tests.unit.request_helpers import AVA, LIAM, NOW, audit_items, table
from tests.unit.request_helpers import submit_confirmed as submit
from tests.unit.tool_helpers import tool_context
from tools.find_candidate_dates.handler import find_dates, handler, team_load
from tools.shared.requests import peer_ids

__all__ = ["table"]

SOFIA = Identity("acme", "e004", "manager")  # Liam's and Ava's manager
NOAH = Identity("acme", "e007", "employee")  # peer of Liam and Ava
LUCAS = Identity("acme", "e011", "employee")  # peer, 32 hours of vacation
ZOE = Identity("acme", "e018", "employee")  # Operations; only two peers
SAMUEL = Identity("acme", "e019", "employee")  # Zoe's peer
ELENA = Identity("acme", "e020", "employee")  # Zoe's peer
ISLA = Identity("acme", "e010", "employee")  # peer, 56 hours of vacation
MIA = Identity("acme", "e008", "employee")  # peer, 20 hours of vacation
ETHAN = Identity("acme", "e009", "employee")  # peer, 144 hours of vacation
GRACE = Identity("acme", "e012", "manager")  # Sales manager
OWEN = Identity("acme", "e013", "employee")  # Sales, another team
LIAM_HEADERS = {"x-tenant-id": "acme", "x-employee-id": "e005", "x-role": "employee"}

# Distinctive names, so a leak of any of them into a reply is easy to see.
NAMES = {
    "e004": "Zephyrine Quillfeather",
    "e006": "Bartholomew Snodgrass",
    "e007": "Ottoline Wigglesworth",
    "e009": "Cornelius Featherstonehaugh",
    "e013": "Ignatius Pumpernickel",
}


@pytest.fixture(autouse=True)
def distinctive_names(table: Any) -> None:
    for employee_id, name in NAMES.items():
        table.update_item(
            Key={"PK": "TENANT#acme", "SK": f"EMP#{employee_id}"},
            UpdateExpression="SET #n = :n",
            ExpressionAttributeNames={"#n": "name"},
            ExpressionAttributeValues={":n": name},
        )


def book(
    who: Identity, start: str, end: str, table: Any, status: str = "PENDING"
) -> dict[str, Any]:
    sent = submit(who, {"start": start, "end": end, "leave_type": "VACATION"}, table, NOW)
    assert sent["status"] == "PENDING", sent
    if status != "PENDING":
        table.update_item(
            Key={
                "PK": f"TENANT#{who.tenant_id}#EMP#{who.employee_id}",
                "SK": f"REQ#{start}#{sent['request_id']}",
            },
            UpdateExpression="SET #s = :s REMOVE GSI1PK, GSI1SK",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": status},
        )
    return sent


def find(
    table: Any, who: Identity = LIAM, month: str = "2027-04", days: int = 5, **extra: Any
) -> dict[str, Any]:
    return find_dates(who, {"month": month, "days": days, **extra}, table, NOW)


def top(result: dict[str, Any]) -> dict[str, Any]:
    return result["candidates"][0]


def by_start(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["start"]: c for c in result["candidates"]}


def test_returns_top_two_with_the_documented_fields(table: Any) -> None:
    result = find(table)

    assert result["status"] == "OK"
    assert (result["month"], result["days"], result["leave_type"]) == ("2027-04", 5, "VACATION")
    assert len(result["candidates"]) == 2
    assert result["allowed"] >= 2 and result["considered"] >= result["allowed"]
    assert result["refusals"] == {}
    first = top(result)
    assert set(first) == {
        "start", "end", "business_days", "hours_display", "team_load_total",
        "team_load_max", "events", "holidays", "reason",
    }  # fmt: skip
    assert "too small" not in first["reason"]
    assert first["business_days"] == 5 and "hours" not in first
    assert first["hours_display"] == "40.00"


def test_team_events_penalise_only_the_requesters_department(table: Any) -> None:
    # The seeded Engineering release freeze is Apr 12-16. A search for exactly that week
    # shows the penalty: windows overlapping it never beat a free one.
    engineer = find(table, LIAM, days=5)
    assert all(c["events"] == [] for c in engineer["candidates"])
    # Sales (Owen) has no event in April, so the same dates carry no event for him.
    sales = find_dates(OWEN, {"month": "2027-04", "days": 5}, table, NOW)
    assert all("Platform release freeze" not in c["events"] for c in sales["candidates"])
    # A one-day search in Engineering returns the quietest days, never the frozen week.
    days = find(table, LIAM, days=1)
    assert all(not ("2027-04-12" <= c["start"] <= "2027-04-16") for c in days["candidates"])


def peers_of_liam(table: Any) -> list[str]:
    return peer_ids(table, LIAM, "e004")


def test_peers_are_same_manager_without_the_caller_or_the_manager(table: Any) -> None:
    assert sorted(peers_of_liam(table)) == ["e006", "e007", "e008", "e009", "e010", "e011"]


def test_team_load_counts_approved_peer_leave_only(table: Any) -> None:
    book(AVA, "2027-04-06", "2027-04-07", table, "PENDING")  # pending never counts
    book(ETHAN, "2027-04-07", "2027-04-08", table, "APPROVED")
    book(LUCAS, "2027-04-07", "2027-04-07", table, "APPROVED")
    book(SOFIA, "2027-04-08", "2027-04-08", table, "APPROVED")  # the manager never counts
    book(ISLA, "2027-04-09", "2027-04-09", table, "CANCELLED")
    book(MIA, "2027-04-09", "2027-04-09", table, "REJECTED")
    book(LIAM, "2027-04-05", "2027-04-05", table, "APPROVED")  # the caller is not a peer

    load = team_load(table, LIAM, peers_of_liam(table), date(2027, 4, 1), date(2027, 4, 30))

    assert load == {date(2027, 4, 7): 2, date(2027, 4, 8): 1}


def test_team_load_excludes_other_managers_teams(table: Any) -> None:
    book(OWEN, "2027-04-05", "2027-04-09", table, "APPROVED")  # Sales, reports to Grace
    book(GRACE, "2027-04-05", "2027-04-09", table, "APPROVED")
    book(AVA, "2027-04-12", "2027-04-12", table, "APPROVED")

    load = team_load(table, LIAM, peers_of_liam(table), date(2027, 4, 1), date(2027, 4, 30))

    assert load == {date(2027, 4, 12): 1}


def test_team_load_is_clipped_to_the_range(table: Any) -> None:
    book(AVA, "2027-03-29", "2027-04-02", table, "APPROVED")  # starts before the range
    book(ETHAN, "2027-05-03", "2027-05-04", table, "APPROVED")  # starts after it
    load = team_load(table, LIAM, peers_of_liam(table), date(2027, 4, 1), date(2027, 4, 1))
    assert load == {date(2027, 4, 1): 1}


def test_requests_starting_after_the_range_are_not_read(table: Any) -> None:
    from tools.shared.requests import employee_requests

    book(AVA, "2027-03-29", "2027-04-02", table, "APPROVED")
    book(AVA, "2027-05-03", "2027-05-04", table, "APPROVED")
    starts = [r["start"] for r in employee_requests(table, LIAM, "e006", date(2027, 4, 30))]
    assert starts == ["2027-03-29"]
    assert len(employee_requests(table, LIAM, "e006")) == 2


def test_busy_weeks_are_not_offered_with_enough_peers(table: Any) -> None:
    book(AVA, "2027-04-02", "2027-04-08", table, "APPROVED")
    book(ETHAN, "2027-04-05", "2027-04-09", table, "APPROVED")

    result = find(table, days=5)

    assert top(result)["team_load_total"] == 0
    for c in result["candidates"]:
        assert c["end"] < "2027-04-02" or c["start"] > "2027-04-09"
    assert result["candidates"][0]["reason"].endswith(".")


def test_load_is_used_and_the_body_stays_anonymous_with_enough_peers(table: Any) -> None:
    sent = [
        book(ETHAN, "2027-04-01", "2027-04-23", table, "APPROVED"),
        book(ISLA, "2027-04-26", "2027-04-30", table, "APPROVED"),
    ]
    # Every working day of the month has someone off, so even the best window has load.
    result = find(table, days=5)

    assert top(result)["team_load_total"] > 0
    body = json.dumps(result)
    for part in ("Cornelius", "Zephyrine", "Ottoline", "e009", "e010", "e004"):
        assert part not in body
    for request in sent:
        assert request["request_id"] not in body


def test_pending_peer_leave_never_counts(table: Any) -> None:
    baseline = top(find(table, days=5))
    for who in (AVA, ETHAN, ISLA):
        book(who, baseline["start"], baseline["end"], table, "PENDING")

    result = find(table, days=5)

    assert top(result) == baseline and top(result)["team_load_total"] == 0


def test_manager_leave_never_counts(table: Any) -> None:
    baseline = top(find(table, days=5))
    book(SOFIA, baseline["start"], baseline["end"], table, "APPROVED")

    result = find(table, days=5)

    assert top(result) == baseline and top(result)["team_load_total"] == 0


def test_a_small_team_gets_no_load_numbers_and_load_does_not_rank(table: Any) -> None:
    # Zoe has two peers (Samuel, Elena) under Ravi. With load the first days of June would
    # be skipped; without load they win by date.
    book(SAMUEL, "2027-06-01", "2027-06-02", table, "APPROVED")
    book(ELENA, "2027-06-01", "2027-06-02", table, "APPROVED")

    result = find(table, ZOE, month="2027-06", days=1)

    assert [c["start"] for c in result["candidates"]] == ["2027-06-01", "2027-06-02"]
    for c in result["candidates"]:
        assert "team_load_total" not in c and "team_load_max" not in c
        assert "too small" in c["reason"]
    body = json.dumps(result)
    assert "teammate" not in body and "team_load" not in body
    # The same bookings with enough peers do change the order.
    for who in (AVA, ETHAN, LUCAS):
        book(who, "2027-06-01", "2027-06-02", table, "APPROVED")
    big = find(table, LIAM, month="2027-06", days=1)
    assert big["candidates"][0]["start"] == "2027-06-03"


def test_a_small_team_still_ranks_by_team_events(table: Any) -> None:
    # Quarter-end close (Operations) is Jun 28-30: a three-day window there is the last choice.
    result = find(table, ZOE, month="2027-06", days=3)
    assert all(c["events"] == [] for c in result["candidates"])
    assert result["candidates"][0]["start"] == "2027-06-01"


def test_own_requests_block_overlapping_windows_not_team_load(table: Any) -> None:
    book(LIAM, "2027-04-05", "2027-04-09", table)

    result = find(table, days=5)

    assert top(result)["team_load_total"] == 0
    for c in result["candidates"]:
        assert c["end"] < "2027-04-05" or c["start"] > "2027-04-09"


def test_balance_net_of_pending_limits_the_windows(table: Any) -> None:
    # Noah has 4 hours of vacation: no five-day window fits, so the refusals are explained.
    result = find(table, NOAH, days=5)
    assert result["candidates"] == [] and result["allowed"] == 0
    assert result["refusals"]["INSUFFICIENT_BALANCE"] == result["considered"]
    assert "message" in result
    assert result["balance"] == {
        "available_hours_display": "4.00",
        "needed_hours_display": "40.00",
        "short_by_hours_display": "36.00",
    }
    assert not any(isinstance(v, int) for v in result["balance"].values())


def test_no_balance_field_when_a_window_fits(table: Any) -> None:
    assert "balance" not in find(table, days=2)


def test_leave_type_is_used(table: Any) -> None:
    result = find(table, days=1, leave_type="personal")
    assert result["leave_type"] == "PERSONAL"
    assert top(result)["hours_display"] == "8.00"


def test_never_returns_another_persons_name_id_or_request_id(table: Any) -> None:
    sent = [
        book(AVA, "2027-04-05", "2027-04-09", table, "APPROVED"),
        book(ETHAN, "2027-04-12", "2027-04-14", table, "APPROVED"),
        book(SOFIA, "2027-04-19", "2027-04-20", table, "APPROVED"),
    ]
    body = json.dumps(find(table, days=5)) + json.dumps(find(table, days=2, month="2027-05"))
    body += json.dumps(find(table, NOAH, days=5))

    for name in NAMES.values():
        assert name not in body
    for part in ("Zephyrine", "Bartholomew", "Ottoline", "Ignatius", "Quillfeather", "Cornelius"):
        assert part not in body
    for employee_id in ("e004", "e006", "e007", "e009", "e013"):
        assert employee_id not in body
    for request in sent:
        assert request["request_id"] not in body
    assert "r_" not in body


def test_tenant_isolation_reads_only_the_callers_tenant(table: Any) -> None:
    # Another tenant has the same ids and an approved request over Liam's peer's dates.
    table.put_item(
        Item={
            "PK": "TENANT#globex",
            "SK": "EMP#e006",
            "name": "Globex Person",
            "manager_id": "e004",
        }
    )
    table.put_item(
        Item={
            "PK": "TENANT#globex#EMP#e006",
            "SK": "REQ#2027-04-02#r_000000000001",
            "status": "APPROVED",
            "start": "2027-04-02",
            "end": "2027-04-08",
            "hours": 4000,
        }
    )
    # The same request under the caller's own tenant would count, so the check can fail.
    book(AVA, "2027-04-20", "2027-04-20", table, "APPROVED")
    load = team_load(table, LIAM, peers_of_liam(table), date(2027, 4, 1), date(2027, 4, 30))
    assert load == {date(2027, 4, 20): 1}
    assert date(2027, 4, 2) not in load
    assert "e006" in peers_of_liam(table) and len(peers_of_liam(table)) == 6

    result = find(table, days=5)
    assert top(result)["team_load_total"] == 0
    assert "Globex" not in json.dumps(result)

    other = find_dates(
        Identity("globex", "e006", "employee"), {"month": "2027-04", "days": 5}, table, NOW
    )
    assert other["status"] == "NOT_FOUND"
    assert all(i["PK"].startswith("TENANT#globex") for i in audit_items_of(table, "globex"))


def audit_items_of(table: Any, tenant: str) -> list[dict[str, Any]]:
    return [i for i in table.scan()["Items"] if str(i["PK"]).startswith(f"TENANT#{tenant}#AUDIT#")]


def test_audit_record_holds_summaries_only(table: Any) -> None:
    book(AVA, "2027-04-05", "2027-04-09", table)
    before = len(audit_items(table))

    result = find(table, days=5)

    records = [r for r in audit_items(table) if r["tool"] == "find_candidate_dates"]
    assert len(audit_items(table)) == before + 1 and len(records) == 1
    record = records[0]
    assert record["inputs"] == {"month": "2027-04", "days": 5, "leave_type": "VACATION"}
    assert record["result"] == {
        "status": "OK",
        "count": len(result["candidates"]),
        "considered": result["considered"],
        "allowed": result["allowed"],
    }
    text = json.dumps(record, default=str)
    assert "Bartholomew" not in text and "reason" not in text and "start" not in text


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"month": "2027-4", "days": 5},
        {"month": "2027-13", "days": 5},
        {"month": "2027-00", "days": 5},
        {"month": "April", "days": 5},
        {"month": 202704, "days": 5},
        {"month": "2027-04", "days": 0},
        {"month": "2027-04", "days": 11},
        {"month": "2027-04", "days": -1},
        {"month": "2027-04", "days": "5.0"},
        {"month": "2027-04", "days": "five"},
        {"month": "2027-04", "days": ""},
        {"month": "2027-04", "days": " 5"},
        {"month": "2027-04", "days": "-5"},
        {"month": "2027-04", "days": None},
        {"month": "2027-04", "days": [5]},
        {"month": "2027-04", "days": float("nan")},
        {"month": "2027-04", "days": float("inf")},
        {"month": "2027-04", "days": 1e400},
        {"month": "2027-04", "days": 10**30},
        {"month": "9999-12", "days": 5},
        {"month": "0001-01", "days": 5},
        {"month": "2020-04", "days": 5},
        {"month": "2030-04", "days": 5},
        {"month": "2027-04", "days": 2.5},
        {"month": "2027-04", "days": True},
        {"month": "2027-04", "days": 5, "leave_type": "SABBATICAL"},
        {"month": "2027-04", "days": 5, "leave_type": 3},
    ],
)
def test_bad_input_is_invalid_input_and_audited_without_free_text(
    table: Any, args: dict[str, Any]
) -> None:
    result = find_dates(LIAM, args, table, NOW)

    assert result["status"] == "INVALID_INPUT" and "message" in result
    record = next(r for r in audit_items(table) if r["tool"] == "find_candidate_dates")
    assert record["inputs"] == {} and record["result"] == {"status": "INVALID_INPUT"}


@pytest.mark.parametrize("days", [5, 5.0, "5", "05"])
def test_days_accepts_integral_numbers_and_digit_strings(table: Any, days: Any) -> None:
    result = find_dates(LIAM, {"month": "2027-04", "days": days}, table, NOW)
    assert result["status"] == "OK" and result["days"] == 5
    assert top(result)["business_days"] == 5


def test_year_bounds_follow_the_current_year(table: Any) -> None:
    for month, status in [("2026-12", "OK"), ("2029-12", "OK"), ("2025-12", "INVALID_INPUT"),
                          ("2030-01", "INVALID_INPUT")]:  # fmt: skip
        assert find(table, month=month, days=1)["status"] == status


def test_no_approver_gives_the_same_answer_as_submit(table: Any) -> None:
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": "META"},
        UpdateExpression="SET top_approver_id = :a",
        ExpressionAttributeValues={":a": "e001"},
    )
    morgan = Identity("acme", "e001", "manager")
    args = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}

    booked = submit(morgan, args, table, NOW)
    found = find_dates(morgan, {"month": "2027-04", "days": 5}, table, NOW)

    assert (
        found
        == booked
        == {
            "status": "NOT_FOUND",
            "message": "No approver is set up for you. Contact HR.",
        }
    )
    record = [r for r in audit_items(table) if r["tool"] == "find_candidate_dates"][0]
    assert record["result"] == {"status": "NOT_FOUND"}


def test_ids_in_the_event_are_ignored(table: Any) -> None:
    book(ETHAN, "2027-04-02", "2027-04-08", table)
    result = find_dates(
        LIAM,
        {"month": "2027-04", "days": 5, "employee_id": "e006", "tenant_id": "globex"},
        table,
        NOW,
    )
    assert result["status"] == "OK"


def test_handler_uses_the_context_identity(table: Any) -> None:
    result = handler({"month": "2027-06", "days": 3}, tool_context(LIAM_HEADERS))

    assert result["status"] == "OK"
    record = next(r for r in audit_items(table) if r["tool"] == "find_candidate_dates")
    assert record["actor_id"] == "e005"


def test_a_missing_record_is_not_found(table: Any) -> None:
    result = find_dates(Identity("acme", "e999", "employee"), {"month": "2027-04", "days": 5},
                        table, NOW)  # fmt: skip
    assert result["status"] == "NOT_FOUND"


def test_the_root_of_the_org_has_no_team(table: Any) -> None:
    result = find_dates(
        Identity("acme", "e001", "manager"), {"month": "2027-04", "days": 5}, table, NOW
    )
    assert result["status"] == "OK"
    assert "team_load_total" not in top(result)


def test_dates_are_iso_and_ordered(table: Any) -> None:
    for c in find(table)["candidates"]:
        assert date.fromisoformat(c["start"]) <= date.fromisoformat(c["end"])


def test_bad_team_events_give_a_clean_error_and_an_audit_record(table: Any) -> None:
    secret = "SECRET-EVENT-VALUE"
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": "META"},
        UpdateExpression="SET team_events = :e",
        ExpressionAttributeValues={":e": secret},
    )
    before = len(audit_items(table))

    result = handler({"month": "2027-04", "days": 3}, tool_context(LIAM_HEADERS))

    assert result["status"] == "ERROR"
    assert secret not in json.dumps(result) and "team_events" not in json.dumps(result)
    records = [r for r in audit_items(table) if r["tool"] == "find_candidate_dates"]
    assert len(audit_items(table)) == before + 1
    assert records[-1]["result"]["status"] == "ERROR"
    assert records[-1]["result"]["error_code"] == "EventError"
    assert secret not in json.dumps(records[-1], default=str)
