"""Admin API: HR only, identity from claims only, employees, adjustments and tickets."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import tools.admin_api.handler as admin_module
from auth.pre_token import Identity
from seed.load import seed_table
from seed.model import load_seed
from tests.unit.request_helpers import AVA, LIAM, NOW, audit_items, balance, table
from tools.admin_api.handler import handler
from tools.escalate_to_hr.handler import escalate

__all__ = ["table"]


def claims_of(tenant: str, employee: str, role: str) -> dict[str, str]:
    return {
        "tenant_id": tenant,
        "employee_id": employee,
        "role": role,
        "sub": "x",
        "token_use": "access",
    }


PRIYA = claims_of("acme", "e002", "hr")  # HR Lead
LIAM_CLAIMS = claims_of("acme", "e005", "employee")
SOFIA = claims_of("acme", "e004", "manager")
GLOBEX_HR = claims_of("globex", "e003", "hr")
FIXED_403 = {"status": "NOT_ALLOWED", "message": "This is for HR only."}


def event(
    route: str,
    claims: dict[str, str] | None,
    body: Any = None,
    employee_id: str | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    method, path = route.split(" ", 1)
    ev: dict[str, Any] = {
        "version": "2.0",
        "routeKey": route,
        "rawPath": path,
        "queryStringParameters": query,
        "requestContext": {
            "http": {"method": method, "path": path},
            "authorizer": {"jwt": {"claims": claims or {}, "scopes": []}},
        },
        "body": body if isinstance(body, str) or body is None else json.dumps(body),
    }
    if employee_id:
        ev["pathParameters"] = {"employee_id": employee_id}
    if "{session_id}" in route:
        ev["pathParameters"] = {"session_id": employee_id or "s-1"}
    return ev


ADJUST = "POST /admin/balances/{employee_id}/adjust"


def adjust(
    employee_id: str = "e005",
    claims: dict[str, str] = PRIYA,
    **fields: Any,
) -> dict[str, Any]:
    body = {
        "leave_type": "VACATION",
        "hours": "8",
        "reason": "carry-over correction",
        "idempotency_key": "adj-0001-abcd",
        **fields,
    }
    return handler(event(ADJUST, claims, body, employee_id), None)


def payload(response: dict[str, Any]) -> dict[str, Any]:
    return json.loads(response["body"])  # type: ignore[no-any-return]


def adjustments(table: Any) -> list[dict[str, Any]]:
    return [r for r in audit_items(table) if r["tool"] == "adjust_balance"]


ROUTES = [
    ("GET /admin/employees", None),
    (
        ADJUST,
        {"leave_type": "VACATION", "hours": "1", "reason": "x" * 12, "idempotency_key": "k" * 8},
    ),  # noqa: E501
    ("GET /admin/tickets", None),
    ("GET /admin/sessions", None),
    ("GET /admin/sessions/{session_id}", None),
]


@pytest.mark.parametrize("claims", [LIAM_CLAIMS, SOFIA])
@pytest.mark.parametrize(("route", "body"), ROUTES)
def test_only_hr_may_call_any_route(
    table: Any, route: str, body: Any, claims: dict[str, str]
) -> None:
    before = balance(table, LIAM)
    response = handler(event(route, claims, body, "e005"), None)

    assert response["statusCode"] == 403
    assert payload(response) == FIXED_403
    assert balance(table, LIAM) == before
    assert adjustments(table) == []


def test_unknown_route_is_404_for_hr_and_bad_sign_in_is_403(table: Any) -> None:
    assert handler(event("GET /admin/nothing", PRIYA), None)["statusCode"] == 404
    id_token = {**PRIYA, "token_use": "id"}
    assert handler(event("GET /admin/employees", id_token), None)["statusCode"] == 403
    assert handler(event("GET /admin/employees", None), None)["statusCode"] == 403


def test_employees_lists_the_tenant_with_balances(table: Any) -> None:
    response = handler(event("GET /admin/employees", PRIYA), None)

    assert response["statusCode"] == 200
    employees = payload(response)["employees"]
    assert len(employees) == 20
    liam = next(e for e in employees if e["employee_id"] == "e005")
    assert liam["name"] and liam["department"] == "Engineering" and liam["manager_id"] == "e004"
    assert liam["role"] == "employee"
    vacation = next(b for b in liam["balances"] if b["leave_type"] == "VACATION")
    assert vacation["available"] == 24000 and vacation["available_hours"] == "240.00"
    assert vacation["pending"] == 0 and vacation["used"] == 0
    assert [b["leave_type"] for b in liam["balances"]] == ["PERSONAL", "SICK", "VACATION"]


def test_employees_ignores_a_tenant_in_the_query_and_never_shows_another(table: Any) -> None:
    seed_table(table, load_seed("globex"))
    ev = event("GET /admin/employees", PRIYA, query={"tenant_id": "globex"})
    ev["body"] = json.dumps({"tenant_id": "globex"})
    employees = payload(handler(ev, None))["employees"]
    assert len(employees) == 20
    mine = payload(handler(event("GET /admin/employees", GLOBEX_HR), None))["employees"]
    assert len(mine) == 12


def test_adjust_adds_hours_and_audits_once(table: Any) -> None:
    response = adjust(hours="8.5")

    assert response["statusCode"] == 200
    result = payload(response)
    assert result["status"] == "ADJUSTED"
    assert result["delta"] == 850 and result["delta_hours"] == "8.50"
    assert result["available"] == 24850 and result["available_hours"] == "248.50"
    assert balance(table, LIAM) == (24850, 0)
    item = table.get_item(Key={"PK": "TENANT#acme#EMP#e005", "SK": "BAL#VACATION"})["Item"]
    assert item["version"] == 2
    [record] = adjustments(table)
    assert record["actor_id"] == "e002" and record["role"] == "hr"
    assert record["inputs"] == {
        "employee_id": "e005",
        "leave_type": "VACATION",
        "delta": 850,
        "reason": "carry-over correction",
    }
    assert record["result"] == {"status": "ADJUSTED", "available": 24850}


def test_adjust_subtracts_hours(table: Any) -> None:
    response = adjust(hours="-40", leave_type="SICK")

    assert payload(response)["delta_hours"] == "-40.00"
    assert balance(table, LIAM, "SICK")[0] == payload(response)["available"]
    [record] = adjustments(table)
    assert record["inputs"]["delta"] == -4000


def test_below_zero_is_refused_with_no_write(table: Any) -> None:
    start = balance(table, LIAM, "PERSONAL")[0]
    over = f"-{start / 100 + 1:.2f}"
    response = adjust(leave_type="PERSONAL", hours=over)

    assert response["statusCode"] == 409
    assert payload(response)["status"] == "BELOW_ZERO"
    assert balance(table, LIAM, "PERSONAL")[0] == start
    assert adjustments(table) == []
    assert (
        table.query(KeyConditionExpression=Key("PK").eq("TENANT#acme#IDEM#adjust-adj-0001-abcd"))[
            "Items"
        ]
        == []
    )


def test_hr_cannot_adjust_their_own_balance(table: Any) -> None:
    response = adjust(employee_id="e002")

    assert response["statusCode"] == 403
    assert payload(response)["status"] == "SELF_ADJUST"
    assert adjustments(table) == []
    items = table.scan()["Items"]
    assert not [i for i in items if "IDEM" in i["PK"]]
    assert adjust(employee_id="e005")["statusCode"] == 200  # someone else's is still fine


def test_exactly_to_zero_is_allowed(table: Any) -> None:
    start = balance(table, LIAM, "PERSONAL")[0]
    response = adjust(leave_type="PERSONAL", hours=f"-{start // 100}.{start % 100:02d}")

    assert response["statusCode"] == 200
    assert balance(table, LIAM, "PERSONAL")[0] == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"leave_type": "UNPAID"},
        {"leave_type": None},
        {"reason": None},
        {"reason": "   "},
        {"reason": "too short"},
        {"reason": "x" * 301},
        {"hours": "1.234"},
        {"hours": "0"},
        {"hours": "0.00"},
        {"hours": "400.01"},
        {"hours": "-401"},
        {"hours": 8},
        {"hours": "abc"},
        {"idempotency_key": "short"},
        {"idempotency_key": None},
    ],
)
def test_invalid_input_is_400_with_no_write(table: Any, fields: dict[str, Any]) -> None:
    response = adjust(**fields)

    assert response["statusCode"] == 400
    assert payload(response)["status"] == "INVALID_INPUT"
    assert balance(table, LIAM) == (24000, 0)
    assert adjustments(table) == []


def test_limits_are_inclusive(table: Any) -> None:
    assert adjust(hours="400")["statusCode"] == 200
    assert adjust(hours="-400", idempotency_key="adj-0002-abcd")["statusCode"] == 200
    assert balance(table, LIAM) == (24000, 0)
    assert adjust(reason="x" * 10, idempotency_key="adj-0003-abcd")["statusCode"] == 200
    assert adjust(reason="x" * 300, idempotency_key="adj-0004-abcd")["statusCode"] == 200


def test_bad_body_is_400(table: Any) -> None:
    for body in (None, "not json", "[1]"):
        response = handler(event(ADJUST, PRIYA, body, "e005"), None)
        assert response["statusCode"] == 400


def test_unknown_employee_is_404_with_no_write(table: Any) -> None:
    response = adjust("e999")

    assert response["statusCode"] == 404
    assert payload(response)["status"] == "NOT_FOUND"
    assert adjustments(table) == []
    assert adjust("e00#5")["statusCode"] == 400


def test_employee_of_another_tenant_is_refused(table: Any) -> None:
    seed_table(table, load_seed("globex"))
    before = balance(table, Identity("acme", "e015", "employee"))
    response = adjust("e015", claims=GLOBEX_HR)  # e015 exists only in Acme

    assert response["statusCode"] == 404
    assert balance(table, Identity("acme", "e015", "employee")) == before
    assert adjustments(table) == []


def test_a_tenant_in_the_body_or_query_is_ignored(table: Any) -> None:
    seed_table(table, load_seed("globex"))
    ev = event(
        ADJUST,
        GLOBEX_HR,
        {
            "leave_type": "VACATION",
            "hours": "5",
            "reason": "cross tenant attempt",
            "idempotency_key": "adj-9999-abcd",
            "tenant_id": "acme",
            "employee_id": "e005",
        },
        "e005",
        query={"tenant_id": "acme"},
    )
    response = handler(ev, None)

    assert response["statusCode"] == 200  # Globex's own e005, not Acme's
    assert balance(table, LIAM) == (24000, 0)
    assert balance(table, Identity("globex", "e005", "employee"))[0] >= 500
    [record] = [r for r in table.scan()["Items"] if r.get("tool") == "adjust_balance"]
    assert record["PK"].startswith("TENANT#globex#AUDIT#")


def test_retry_with_the_same_request_returns_the_stored_result(table: Any) -> None:
    first = adjust(hours="8")
    again = adjust(hours="8")

    assert first["statusCode"] == again["statusCode"] == 200
    assert payload(again) == payload(first)
    assert balance(table, LIAM) == (24800, 0)
    assert len(adjustments(table)) == 1


@pytest.mark.parametrize(
    "changed",
    [{"hours": "3"}, {"reason": "a different reason"}, {"leave_type": "SICK"}],
)
def test_same_key_with_a_different_request_is_409_and_writes_nothing(
    table: Any, changed: dict[str, Any]
) -> None:
    adjust(hours="8")
    response = adjust(**changed)

    assert response["statusCode"] == 409
    assert payload(response)["status"] == "IDEMPOTENCY_KEY_REUSED"
    assert balance(table, LIAM) == (24800, 0)
    assert len(adjustments(table)) == 1
    assert adjust("e006")["statusCode"] == 409  # another employee, same key


def test_two_hr_users_with_the_same_key_are_independent(table: Any) -> None:
    daniel = claims_of("acme", "e003", "hr")
    first = adjust(hours="8")
    second = adjust(hours="-2", claims=daniel)

    assert first["statusCode"] == second["statusCode"] == 200
    assert balance(table, LIAM) == (24600, 0)
    assert {r["actor_id"] for r in adjustments(table)} == {"e002", "e003"}


def test_a_new_key_applies_again(table: Any) -> None:
    adjust(hours="8")
    adjust(hours="8", idempotency_key="adj-0002-abcd")

    assert balance(table, LIAM) == (25600, 0)
    assert len(adjustments(table)) == 2


def test_adjusting_does_not_touch_other_balances(table: Any) -> None:
    others = (balance(table, LIAM, "SICK"), balance(table, AVA))
    adjust(hours="1")

    assert (balance(table, LIAM, "SICK"), balance(table, AVA)) == others


def test_tickets_lists_open_ones_newest_first_without_details(table: Any) -> None:
    for minute, topic in ((1, "Parental leave"), (2, "Payroll question")):
        when = NOW.replace(minute=minute)
        item_key = {"topic": topic, "details": "private details"}
        _open_ticket(table, item_key, when)
    response = handler(event("GET /admin/tickets", PRIYA, query={"tenant_id": "globex"}), None)

    assert response["statusCode"] == 200
    tickets = payload(response)["tickets"]
    assert [t["topic"] for t in tickets] == ["Payroll question", "Parental leave"]
    assert set(tickets[0]) == {"ticket_id", "employee_id", "topic", "created_at", "status"}
    assert tickets[0]["employee_id"] == "e005" and tickets[0]["status"] == "OPEN"
    assert "private details" not in json.dumps(tickets)


def test_tickets_skip_closed_and_other_tenants_and_cap_at_fifty(table: Any) -> None:
    seed_table(table, load_seed("globex"))
    _open_ticket(table, {"topic": "Globex only"}, NOW, Identity("globex", "e005", "employee"))
    for i in range(55):
        _open_ticket(table, {"topic": f"Topic {i}"}, NOW.replace(minute=i % 50 + 1, second=i // 50))
    closed = table.query(
        IndexName="GSI1",
        KeyConditionExpression=Key("GSI1PK").eq("TENANT#acme#HRQUEUE"),
    )["Items"][0]
    table.update_item(
        Key={"PK": closed["PK"], "SK": closed["SK"]},
        UpdateExpression="SET #s = :c",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":c": "CLOSED"},
    )
    tickets = payload(handler(event("GET /admin/tickets", PRIYA), None))["tickets"]

    assert len(tickets) == 50
    assert all(t["topic"].startswith("Topic") for t in tickets)
    assert [t["created_at"] for t in tickets] == sorted(
        (t["created_at"] for t in tickets), reverse=True
    )
    assert closed["ticket_id"] not in {t["ticket_id"] for t in tickets}


def _open_ticket(table: Any, args: dict[str, Any], when: Any, who: Identity = LIAM) -> None:
    from tests.unit.request_helpers import act_confirmed

    result = act_confirmed(escalate, who, args, table, when)
    assert result["status"] == "OPENED"


def _conflict(index: int, count: int = 3) -> ClientError:
    reasons = [{"Code": "None"} for _ in range(count)]
    reasons[index] = {"Code": "ConditionalCheckFailed"}
    return ClientError(
        {"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": reasons},
        "TransactWriteItems",
    )


def test_a_balance_changed_between_read_and_write_is_read_again(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = admin_module._write
    calls: list[int] = []

    def racing(*args: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            table.update_item(  # another writer moves the balance first
                Key={"PK": "TENANT#acme#EMP#e005", "SK": "BAL#VACATION"},
                UpdateExpression="SET hours_available = hours_available - :d, version = version + :o",  # noqa: E501
                ExpressionAttributeValues={":d": 100, ":o": 1},
            )
        real(*args)

    monkeypatch.setattr(admin_module, "_write", racing)
    response = adjust(hours="8")

    assert response["statusCode"] == 200 and len(calls) == 2
    assert balance(table, LIAM) == (24000 - 100 + 800, 0)
    assert len(adjustments(table)) == 1


def test_a_same_key_race_returns_the_winner_and_a_different_request_gets_409(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = admin_module._write

    def lost(*args: Any) -> None:
        real(*args)  # the other request commits first ...
        raise _conflict(1)  # ... and this one finds the key taken

    monkeypatch.setattr(admin_module, "_write", lost)
    response = adjust(hours="8")
    assert response["statusCode"] == 200
    assert balance(table, LIAM) == (24800, 0)
    assert len(adjustments(table)) == 1

    other = adjust(hours="9", idempotency_key="adj-0002-abcd")  # real write, then "lost"
    monkeypatch.setattr(admin_module, "_write", lambda *a: (_ for _ in ()).throw(_conflict(1)))
    clash = adjust(hours="1", idempotency_key="adj-0002-abcd")
    assert other["statusCode"] == 200
    assert clash["statusCode"] == 409  # stored by the first request, different fingerprint


def test_an_always_changing_balance_gives_up_with_409(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def always(*args: Any) -> None:
        calls.append(1)
        raise _conflict(0)

    monkeypatch.setattr(admin_module, "_write", always)
    response = adjust(hours="8")

    assert response["statusCode"] == 409 and payload(response)["status"] == "CONFLICT"
    assert len(calls) == 3
    assert balance(table, LIAM) == (24000, 0)


SESSIONS = "GET /admin/sessions"
TRACE = "GET /admin/sessions/{session_id}"
DAY = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()  # yesterday, always valid


def _audit(
    table: Any,
    tenant: str,
    day: str,
    time: str,
    tool: str,
    session: str | None,
    result: dict[str, Any] | None = None,
    actor: str = "e005",
) -> None:
    stamp = f"{day}T{time}.000+00:00"
    item: dict[str, Any] = {
        "PK": f"TENANT#{tenant}#AUDIT#{day}",
        "SK": f"TS#{stamp}#{tool}{time}",
        "actor_id": actor,
        "role": "employee",
        "tool": tool,
        "inputs": {"query": "carry over"},
        "result": result or {"status": "OK"},
        "created_at": stamp,
    }
    if session:
        item["session_id"] = session
    table.put_item(Item=item)


def _seed_day(table: Any) -> None:
    _audit(table, "acme", DAY, "09:00:00", "get_balance", "sess-a")
    _audit(
        table,
        "acme",
        DAY,
        "09:05:00",
        "search_policy",
        "sess-a",
        {"status": "OK", "sections": ["Vacation > Carry-over"]},
    )
    _audit(table, "acme", DAY, "10:00:00", "get_balance", "sess-b", actor="e006")
    _audit(table, "acme", DAY, "08:00:00", "get_balance", None)
    _audit(table, "globex", DAY, "09:01:00", "get_balance", "sess-a")
    _audit(table, "globex", DAY, "11:00:00", "get_balance", "sess-g")


def test_sessions_group_by_session_newest_first_and_skip_unsessioned(table: Any) -> None:
    _seed_day(table)
    response = handler(event(SESSIONS, PRIYA, query={"date": DAY}), None)

    body = payload(response)
    assert response["statusCode"] == 200
    assert body["date"] == DAY
    assert [s["session_id"] for s in body["sessions"]] == ["sess-b", "sess-a"]
    a = body["sessions"][1]
    assert a["actor_id"] == "e005"
    assert a["role"] == "employee"
    assert a["tool_count"] == 2
    assert a["first_at"] < a["last_at"]
    assert body["sessions"][0]["actor_id"] == "e006"


def test_sessions_default_to_today_utc(table: Any) -> None:
    today = datetime.now(UTC).date().isoformat()
    _audit(table, "acme", today, "00:00:01", "get_balance", "sess-t")
    body = payload(handler(event(SESSIONS, PRIYA), None))
    assert body["date"] == today
    assert [s["session_id"] for s in body["sessions"]] == ["sess-t"]


def test_sessions_never_show_another_tenant(table: Any) -> None:
    _seed_day(table)
    body = payload(handler(event(SESSIONS, GLOBEX_HR, query={"date": DAY}), None))
    assert [s["session_id"] for s in body["sessions"]] == ["sess-g", "sess-a"]
    assert all(s["actor_id"] == "e005" for s in body["sessions"] if s["session_id"] == "sess-a")
    assert next(s for s in body["sessions"] if s["session_id"] == "sess-a")["tool_count"] == 1


@pytest.mark.parametrize("route", [SESSIONS, TRACE])
@pytest.mark.parametrize(
    "day",
    ["2027-3-1", "20270301", "2027-02-30", "tomorrow", "", "2999-01-01", "2000-01-01"],
)
def test_bad_future_or_too_old_date_is_400(table: Any, route: str, day: str) -> None:
    response = handler(event(route, PRIYA, query={"date": day}), None)
    assert response["statusCode"] == 400
    assert payload(response)["status"] == "INVALID_INPUT"


def test_trace_lists_calls_in_order_with_sections_and_note(table: Any) -> None:
    _seed_day(table)
    # written out of order on purpose
    _audit(table, "acme", DAY, "09:02:00", "request_time_off", "sess-a", {"status": "PENDING"})
    response = handler(event(TRACE, PRIYA, employee_id="sess-a", query={"date": DAY}), None)

    body = payload(response)
    assert response["statusCode"] == 200
    assert body["note"] == "A trace lists tool calls; the conversation text is not stored."
    assert body["session_id"] == "sess-a"
    assert body["actor_id"] == "e005"
    calls = body["calls"]
    assert [c["tool"] for c in calls] == ["get_balance", "request_time_off", "search_policy"]
    assert calls[1]["status"] == "PENDING"
    assert calls[0]["inputs"] == {"query": "carry over"}
    assert calls[0]["result"] == {"status": "OK"}
    assert calls[2]["sections"] == ["Vacation > Carry-over"]
    assert "sections" not in calls[0]
    assert [c["created_at"] for c in calls] == sorted(c["created_at"] for c in calls)


def test_trace_never_returns_another_tenants_records(table: Any) -> None:
    _seed_day(table)
    response = handler(event(TRACE, GLOBEX_HR, employee_id="sess-a", query={"date": DAY}), None)
    body = payload(response)
    assert len(body["calls"]) == 1
    assert body["calls"][0]["created_at"].startswith(f"{DAY}T09:01")
    missing = handler(event(TRACE, GLOBEX_HR, employee_id="sess-b", query={"date": DAY}), None)
    assert missing["statusCode"] == 404


@pytest.mark.parametrize("session", ["a b", "x/y", "a" * 129, "s;drop", "s*"])
def test_bad_session_id_is_400(table: Any, session: str) -> None:
    response = handler(event(TRACE, PRIYA, employee_id=session, query={"date": DAY}), None)
    assert response["statusCode"] == 400


def test_unknown_session_is_404(table: Any) -> None:
    _seed_day(table)
    response = handler(event(TRACE, PRIYA, employee_id="nope", query={"date": DAY}), None)
    assert response["statusCode"] == 404
    assert payload(response)["status"] == "NOT_FOUND"
