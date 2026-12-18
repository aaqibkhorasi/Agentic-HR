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

__all__ = ["table"]

SOFIA = Identity("acme", "e004", "manager")  # Liam's and Ava's manager
NOAH = Identity("acme", "e007", "employee")  # peer of Liam and Ava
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
        "start", "end", "business_days", "hours", "hours_display", "team_load_total",
        "team_load_max", "events", "holidays", "reason",
    }  # fmt: skip
    assert first["business_days"] == 5 and first["hours"] == 4000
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


def test_team_load_counts_peers_and_the_manager_by_status(table: Any) -> None:
    book(AVA, "2027-04-06", "2027-04-07", table, "PENDING")
    book(ETHAN, "2027-04-07", "2027-04-08", table, "APPROVED")
    book(SOFIA, "2027-04-08", "2027-04-08", table, "PENDING")
    book(ISLA, "2027-04-09", "2027-04-09", table, "CANCELLED")
    book(MIA, "2027-04-09", "2027-04-09", table, "REJECTED")
    book(LIAM, "2027-04-05", "2027-04-05", table)  # the caller is never part of the load

    load = team_load(table, LIAM, "e004", date(2027, 4, 1), date(2027, 4, 30))

    assert load == {
        date(2027, 4, 6): 1,
        date(2027, 4, 7): 2,
        date(2027, 4, 8): 2,
    }


def test_team_load_excludes_other_managers_teams(table: Any) -> None:
    book(OWEN, "2027-04-05", "2027-04-09", table)  # Sales, reports to Grace
    book(GRACE, "2027-04-05", "2027-04-09", table)
    book(AVA, "2027-04-12", "2027-04-12", table)

    load = team_load(table, LIAM, "e004", date(2027, 4, 1), date(2027, 4, 30))

    assert load == {date(2027, 4, 12): 1}


def test_team_load_is_clipped_to_the_range(table: Any) -> None:
    book(AVA, "2027-03-29", "2027-04-02", table)  # starts before the range
    load = team_load(table, LIAM, "e004", date(2027, 4, 1), date(2027, 4, 1))
    assert load == {date(2027, 4, 1): 1}


def test_the_busiest_weeks_are_not_offered_first(table: Any) -> None:
    book(AVA, "2027-04-02", "2027-04-08", table)
    book(ETHAN, "2027-04-05", "2027-04-09", table)

    result = find(table, days=5)

    assert top(result)["team_load_total"] == 0
    for c in result["candidates"]:
        assert c["end"] < "2027-04-02" or c["start"] > "2027-04-09"
    assert result["candidates"][0]["reason"].endswith(".")


def test_manager_time_off_makes_a_window_costlier(table: Any) -> None:
    # Manager off Apr 5-9 and Apr 19-23 (the event week is Apr 12-16): the free week is chosen.
    book(SOFIA, "2027-04-05", "2027-04-09", table)
    book(SOFIA, "2027-04-19", "2027-04-23", table)

    result = find(table, days=5)

    assert top(result)["team_load_total"] == 0
    assert all(c["end"] < "2027-04-05" or c["start"] > "2027-04-09" for c in result["candidates"])
    assert all(c["end"] < "2027-04-19" or c["start"] > "2027-04-23" for c in result["candidates"])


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


def test_leave_type_is_used(table: Any) -> None:
    result = find(table, days=1, leave_type="personal")
    assert result["leave_type"] == "PERSONAL"
    assert top(result)["hours"] == 800


def test_never_returns_another_persons_name_id_or_request_id(table: Any) -> None:
    sent = [
        book(AVA, "2027-04-05", "2027-04-09", table),
        book(ETHAN, "2027-04-12", "2027-04-14", table, "APPROVED"),
        book(SOFIA, "2027-04-19", "2027-04-20", table),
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
    # Another tenant's record with the same ids must not influence, or be read by, this call.
    table.put_item(Item={"PK": "TENANT#globex", "SK": "EMP#e006", "name": "Globex Person"})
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
    before = find(table, days=5)
    assert top(before)["team_load_total"] == 0
    assert "Globex" not in json.dumps(before)

    other = find_dates(Identity("globex", "e006", "employee"), {"month": "2027-04", "days": 5},
                       table, NOW)  # fmt: skip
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
        {"month": "2027-04", "days": "5"},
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
    assert result["status"] == "OK" and top(result)["team_load_total"] == 0


def test_dates_are_iso_and_ordered(table: Any) -> None:
    for c in find(table)["candidates"]:
        assert date.fromisoformat(c["start"]) <= date.fromisoformat(c["end"])
