"""Confirm route: PROPOSED to CONFIRMED with a condition, 404 for everything else, one audit."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from auth.pre_token import Identity
from tests.unit.request_helpers import LIAM, NOW, audit_items, confirmation_items, table
from tools.confirm_action.handler import handler
from tools.shared.confirm import CONFIRMED, PROPOSED, action_id, confirmation_key, propose

__all__ = ["table"]

ACTION = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}
GLOBEX = Identity("globex", "e005", "employee")


def claims_of(who: Identity, token_use: str = "access") -> dict[str, str]:
    return {
        "tenant_id": who.tenant_id,
        "employee_id": who.employee_id,
        "role": who.role,
        "sub": "x",
        "token_use": token_use,
    }


def event(action: str, claims: dict[str, str] | None, path_id: str | None = None) -> dict[str, Any]:
    return {
        "version": "2.0",
        "rawPath": f"/actions/{action}/confirm",
        "requestContext": {
            "http": {"method": "POST"},
            "authorizer": {"jwt": {"claims": claims or {}, "scopes": []}},
        },
        "pathParameters": {"action_id": path_id or action},
        "body": json.dumps({"employee_id": "e001", "tenant_id": "globex"}),
    }


def call(action: str, who: Identity = LIAM, later: timedelta = timedelta(0)) -> dict[str, Any]:
    return handler(event(action, claims_of(who)), None, lambda: NOW + later)


def propose_for(table: Any, who: Identity = LIAM) -> str:
    audit = {"PK": "TENANT#acme#AUDIT#2027-03-01", "SK": "TS#seed", "tool": "seed"}
    reply = propose(table, who, "submit_pto_request", ACTION, NOW, audit)
    return str(reply["action_id"])


def stored(table: Any, who: Identity, action: str) -> dict[str, Any]:
    item = table.get_item(Key=confirmation_key(who, action), ConsistentRead=True)["Item"]
    return dict(item)


def audits(table: Any) -> list[dict[str, Any]]:
    return [r for r in audit_items(table) if r["tool"] == "confirm_action"]


def test_own_proposed_action_is_confirmed_and_audited_once(table: Any) -> None:
    action = propose_for(table)
    response = call(action)

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {
        "action_id": action,
        "tool": "submit_pto_request",
        "action": ACTION,
    }
    item = stored(table, LIAM, action)
    assert item["status"] == CONFIRMED
    assert item["confirmed_at"] == NOW.isoformat(timespec="milliseconds")
    [record] = audits(table)
    assert record["actor_id"] == "e005"
    assert record["result"]["status"] == "CONFIRMED"
    assert record["inputs"] == {"action_id": action, "tool": "submit_pto_request"}


def test_expired_action_is_404_and_unchanged(table: Any) -> None:
    action = propose_for(table)
    before = stored(table, LIAM, action)

    response = call(action, later=timedelta(minutes=16))

    assert response["statusCode"] == 404
    assert json.loads(response["body"])["status"] == "NOT_FOUND"
    assert stored(table, LIAM, action) == before
    assert before["status"] == PROPOSED
    assert len(audits(table)) == 1


def test_unknown_action_is_404_and_creates_nothing(table: Any) -> None:
    response = call(action_id("submit_pto_request", {"x": "y"}))

    assert response["statusCode"] == 404
    assert confirmation_items(table) == []
    assert len(audits(table)) == 1


def test_already_confirmed_action_is_404_and_keeps_its_first_confirmation(table: Any) -> None:
    action = propose_for(table)
    call(action)
    first = stored(table, LIAM, action)

    response = call(action, later=timedelta(minutes=1))

    assert response["statusCode"] == 404
    assert stored(table, LIAM, action) == first
    assert len(audits(table)) == 2


def test_another_employees_action_is_404_and_unchanged(table: Any) -> None:
    action = propose_for(table)
    before = stored(table, LIAM, action)
    ava = Identity("acme", "e006", "employee")

    response = call(action, ava)

    assert response["statusCode"] == 404
    assert stored(table, LIAM, action) == before
    assert len(confirmation_items(table)) == 1


def test_another_tenants_action_is_404_and_unchanged(table: Any) -> None:
    action = propose_for(table)
    before = stored(table, LIAM, action)

    response = call(action, GLOBEX)

    assert response["statusCode"] == 404
    assert stored(table, LIAM, action) == before
    assert len(confirmation_items(table)) == 1


@pytest.mark.parametrize("bad", ["abc", "X" * 32, "g" * 32, "a" * 31, "a" * 33, "A" * 32])
def test_malformed_action_id_is_400_and_audited_once(table: Any, bad: str) -> None:
    response = handler(event("x", claims_of(LIAM), path_id=bad), None, lambda: NOW)

    assert response["statusCode"] == 400
    assert confirmation_items(table) == []
    assert len(audits(table)) == 1


def test_body_cannot_change_identity(table: Any) -> None:
    action = propose_for(table)

    response = call(action, Identity("acme", "e006", "employee"))

    assert response["statusCode"] == 404  # the body named e001 and globex; claims decide
    assert stored(table, LIAM, action)["status"] == PROPOSED


@pytest.mark.parametrize("token_use", ["id", ""])
def test_not_an_access_token_is_403_and_not_audited(table: Any, token_use: str) -> None:
    action = propose_for(table)

    response = handler(event(action, claims_of(LIAM, token_use)), None, lambda: NOW)

    assert response["statusCode"] == 403
    assert stored(table, LIAM, action)["status"] == PROPOSED
    assert audits(table) == []


def test_missing_claims_are_403_and_not_audited(table: Any) -> None:
    response = handler(event(propose_for(table), None), None, lambda: NOW)

    assert response["statusCode"] == 403
    assert audits(table) == []


def test_unknown_route_is_404(table: Any) -> None:
    ev = event(propose_for(table), claims_of(LIAM))
    ev["rawPath"] = "/actions"

    assert handler(ev, None, lambda: NOW)["statusCode"] == 404
