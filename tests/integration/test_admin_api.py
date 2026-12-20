"""The HR admin console API on the deployed dev stack.

Calls the HTTP API with real access tokens: a seeded acme HR user (Priya) adjusts the balance
of a made-up employee (p5test-emp, an item only, no sign-in) by +1.50 then -1.50 hours, retries
with the same key, and a reused key with another body is refused. A manager and an employee get
403 on every route. A tenant id in the body or query is ignored. Tickets list. Two tool calls
through the gateway (no model) under one made-up session id show up in the trace in order.
Acme's own handbook is uploaded unchanged and the re-index workflow must end SUCCEEDED.
The fixture items, their idempotency records and the audit records the test wrote are removed.
Needs the applied api, workflows and agent modules and `make seed TENANT=acme`.
"""

from __future__ import annotations

import contextlib
import os
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key

from tests.integration.test_inbox_api import api
from tests.integration.test_manager import SOFIA
from tests.integration.test_requests import (
    GATEWAY_URL,
    LIAM,
    PASSWORD,
    USER_POOL_ID,
    call,
    token,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.integration

API_URL = os.environ.get("AGENTIC_HR_API_URL", "")
TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
BUNDLE_BUCKET = os.environ.get("AGENTIC_HR_ONBOARDING_BUCKET", "")

TENANT = "acme"
HR = "priya.raman@acme.example"  # e002, role hr
HR_ID = "e002"
FIXTURE_ID = "p5test-emp"
PK = f"TENANT#{TENANT}"
EMP_PK = f"{PK}#EMP#{FIXTURE_ID}"
START_AVAILABLE = 10000
HANDBOOK_SEED = Path(__file__).resolve().parents[2] / "seed" / "tenants" / TENANT / "handbook.md"
WAIT_SECONDS = 300


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    if not (API_URL and TABLE_NAME and USER_POOL_ID and GATEWAY_URL and PASSWORD):
        pytest.skip("needs the applied api module and AGENTIC_HR_DEMO_PASSWORD")


def _audit_for_today(table: Any) -> list[dict[str, Any]]:
    day = datetime.now(UTC).date().isoformat()
    return list(
        table.query(KeyConditionExpression=Key("PK").eq(f"{PK}#AUDIT#{day}"), ConsistentRead=True)[
            "Items"
        ]
    )


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb").Table(TABLE_NAME)


@pytest.fixture(scope="module")
def run_id() -> str:
    return uuid.uuid4().hex[:12]


@pytest.fixture(scope="module")
def fixture_employee(table: Any, run_id: str) -> Iterator[str]:
    """The made-up employee and a VACATION balance; removed with what the test wrote."""
    started = datetime.now(UTC).isoformat()
    table.put_item(
        Item={
            "PK": PK,
            "SK": f"EMP#{FIXTURE_ID}",
            "name": "Fixture Five",
            "email": f"{FIXTURE_ID}@acme.example",
            "role": "employee",
            "department": "Engineering",
            "title": "Fixture",
            "start_date": datetime.now(UTC).date().isoformat(),
            "manager_id": HR_ID,
        }
    )
    table.put_item(
        Item={
            "PK": EMP_PK,
            "SK": "BAL#VACATION",
            "leave_type": "VACATION",
            "hours_available": START_AVAILABLE,
            "hours_pending": 0,
            "accrual_rate": 0,
            "version": 1,
        }
    )
    try:
        yield FIXTURE_ID
    finally:
        _cleanup(table, run_id, started)


def _cleanup(table: Any, run_id: str, started: str) -> None:
    for item in table.query(KeyConditionExpression=Key("PK").eq(EMP_PK), ConsistentRead=True)[
        "Items"
    ]:
        table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
    table.delete_item(Key={"PK": PK, "SK": f"EMP#{FIXTURE_ID}"})
    for item in _audit_for_today(table):
        mine = (
            item.get("actor_id") == HR_ID
            and item["tool"] in {"adjust_balance", "upload_policy"}
            and str(item["created_at"]) >= started
        ) or str(item.get("session_id", "")).startswith(f"p5-{run_id}")
        if mine:
            table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
    for scan_prefix in (f"adjust-{HR_ID}-p5{run_id}", f"policy-{HR_ID}-p5{run_id}"):
        table.delete_item(Key={"PK": f"{PK}#IDEM#{scan_prefix}", "SK": "IDEM"})
        for suffix in "abcd":
            table.delete_item(Key={"PK": f"{PK}#IDEM#{scan_prefix}{suffix}", "SK": "IDEM"})


def _available(table: Any) -> int:
    item = table.get_item(Key={"PK": EMP_PK, "SK": "BAL#VACATION"}, ConsistentRead=True)["Item"]
    return int(item["hours_available"])


def _adjust(bearer: str, key: str, hours: str, reason: str, **extra: Any) -> tuple[int, Any]:
    __tracebackhide__ = True
    body = {
        "leave_type": "VACATION",
        "hours": hours,
        "reason": reason,
        "idempotency_key": key,
        **extra,
    }
    return api(f"/admin/balances/{FIXTURE_ID}/adjust", bearer=bearer, body=body)


def _adjust_audits(table: Any, reason: str) -> list[dict[str, Any]]:
    return [
        i
        for i in _audit_for_today(table)
        if i["tool"] == "adjust_balance" and i["inputs"].get("reason") == reason
    ]


def test_hr_adjusts_a_balance_up_and_back_with_retry_and_key_reuse(
    table: Any,
    fixture_employee: str,
    run_id: str,
    token: Callable[[str], str],  # noqa: F811
) -> None:
    hr = token(HR)
    up_key, down_key = f"p5{run_id}a", f"p5{run_id}b"
    up_reason = f"Fixture credit {run_id}"
    down_reason = f"Fixture debit {run_id}"

    status, body = _adjust(hr, up_key, "1.50", up_reason)
    assert status == 200, body
    assert body["status"] == "ADJUSTED" and body["available"] == START_AVAILABLE + 150, body
    assert _available(table) == START_AVAILABLE + 150

    status, again = _adjust(hr, up_key, "1.50", up_reason)
    assert status == 200 and again["available"] == body["available"], again
    assert _available(table) == START_AVAILABLE + 150, "the retry must not apply twice"
    assert len(_adjust_audits(table, up_reason)) == 1

    status, clash = _adjust(hr, up_key, "2.00", up_reason)
    assert status == 409, clash
    assert _available(table) == START_AVAILABLE + 150

    status, down = _adjust(hr, down_key, "-1.50", down_reason)
    assert status == 200, down
    assert _available(table) == START_AVAILABLE
    audits = _adjust_audits(table, down_reason)
    assert len(audits) == 1
    assert audits[0]["inputs"]["employee_id"] == FIXTURE_ID
    assert audits[0]["actor_id"] == HR_ID


def test_a_tenant_id_in_the_body_or_query_is_ignored(
    table: Any,
    fixture_employee: str,
    run_id: str,
    token: Callable[[str], str],  # noqa: F811
) -> None:
    hr = token(HR)
    key = f"p5{run_id}c"
    status, body = _adjust(hr, key, "0.50", f"Tenant ignored {run_id}", tenant_id="globex")
    assert status == 200, body
    assert _available(table) == START_AVAILABLE + 50
    status, body = _adjust(
        hr, f"p5{run_id}d", "-0.50", f"Tenant undone {run_id}", tenant_id="globex"
    )
    assert status == 200, body
    assert _available(table) == START_AVAILABLE

    status, listing = api("/admin/employees?tenant_id=globex", bearer=hr)
    assert status == 200, listing
    ids = {e["employee_id"] for e in listing["employees"]}
    assert FIXTURE_ID in ids and "e002" in ids, "the list must be acme's"
    status, tickets = api("/admin/tickets?tenant_id=globex", bearer=hr)
    assert status == 200 and isinstance(tickets["tickets"], list), tickets


def test_a_manager_and_an_employee_are_refused_on_every_route(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    routes: list[tuple[str, str, Any]] = [
        ("GET", "/admin/employees", None),
        (
            "POST",
            f"/admin/balances/{FIXTURE_ID}/adjust",
            {
                "leave_type": "VACATION",
                "hours": "1.00",
                "reason": "Not allowed to do this",
                "idempotency_key": "p5-refused-key",
            },
        ),
        ("GET", "/admin/tickets", None),
        ("GET", "/admin/sessions", None),
        ("GET", "/admin/sessions/some-session", None),
        ("POST", "/admin/policy", {"markdown": "# x", "idempotency_key": "p5-refused-key"}),
        ("GET", "/admin/policy", None),
    ]
    for email in (SOFIA, LIAM):
        bearer = token(email)
        for method, path, body in routes:
            status, reply = api(path, bearer=bearer, body=body)
            assert status == 403, (email, method, path, status, reply)
            assert reply["status"] == "NOT_ALLOWED", reply
    status, _ = api("/admin/employees")
    assert status == 401


def test_tickets_list_returns(token: Callable[[str], str]) -> None:  # noqa: F811
    status, body = api("/admin/tickets", bearer=token(HR))
    assert status == 200, body
    assert isinstance(body["tickets"], list)


def test_a_session_of_two_tool_calls_shows_in_the_trace_in_order(
    table: Any,
    run_id: str,
    token: Callable[[str], str],  # noqa: F811
) -> None:
    session = f"p5-{run_id}"
    liam, hr = token(LIAM), token(HR)
    call(liam, "get_pto_balance", {}, **{"x-session-id": session})
    call(liam, "get_my_requests", {}, **{"x-session-id": session})
    today = datetime.now(UTC).date().isoformat()

    deadline = time.monotonic() + 30
    rows: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        status, listing = api(f"/admin/sessions?date={today}", bearer=hr)
        assert status == 200, listing
        rows = [r for r in listing["sessions"] if r["session_id"] == session]
        if rows:
            break
        time.sleep(1)
    assert rows and rows[0]["tool_count"] == 2, rows
    assert rows[0]["actor_id"] == "e005"

    status, trace = api(f"/admin/sessions/{session}?date={today}", bearer=hr)
    assert status == 200, trace
    assert [c["tool"] for c in trace["calls"]] == ["get_pto_balance", "get_my_requests"], trace
    assert trace["note"]


def test_the_handbook_reindexes_unchanged_and_the_workflow_succeeds(
    table: Any,
    run_id: str,
    token: Callable[[str], str],  # noqa: F811
) -> None:
    s3 = boto3.client("s3")
    try:
        markdown = (
            s3.get_object(Bucket=BUNDLE_BUCKET, Key=f"tenants/{TENANT}/handbook.md")["Body"]
            .read()
            .decode()
        )
    except s3.exceptions.NoSuchKey:
        markdown = HANDBOOK_SEED.read_text()
    hr = token(HR)
    key = f"p5{run_id}e"
    status, started = api(
        "/admin/policy", bearer=hr, body={"markdown": markdown, "idempotency_key": key}
    )
    assert status in {200, 202}, started
    name = started["execution_name"]

    deadline = time.monotonic() + WAIT_SECONDS
    latest: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status, latest = api("/admin/policy", bearer=hr)
        assert status == 200, latest
        execution = latest["execution"]
        if execution and execution["name"] == name and execution["status"] != "RUNNING":
            break
        time.sleep(5)
    assert latest["execution"]["name"] == name, latest
    assert latest["execution"]["status"] == "SUCCEEDED", latest
    docs = latest["documents"]
    assert any("handbook" in d["doc_id"] and d["chunk_count"] > 0 for d in docs), docs
    with contextlib.suppress(Exception):
        api("/admin/policy", bearer=hr)
