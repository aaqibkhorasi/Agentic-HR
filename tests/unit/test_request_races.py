"""Approve, reject and cancel racing on one request settle on exactly one outcome.

Each case prepares both confirmed actions first. The first action then runs; when it reaches
its transaction, the competing action runs to completion, and only then does the first one's
transaction go out, so it must hit its own condition. No threads: the order is fixed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

import tools.cancel_pto_request.handler as cancel_module
import tools.decide_request.handler as decide_module
from auth.pre_token import Identity
from tests.unit.request_helpers import (
    LIAM,
    NOW,
    audit_items,
    balance,
    confirm_action,
    requests_of,
    submit_confirmed,
    table,
)

__all__ = ["table"]

SOFIA = Identity("acme", "e004", "manager")
WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}
TOKEN = "tok-race-123"
TOTAL = 24000  # available + pending + used never changes while a request moves between states


class FakeSfn:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def send_task_success(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {}


@dataclass
class Action:
    name: str
    run: Callable[[Any, str], dict[str, Any]]
    who: Identity


def approve(session: str) -> Action:
    return _decide("APPROVE", session)


def reject(session: str) -> Action:
    return _decide("REJECT", session)


def _decide(decision: str, session: str) -> Action:
    def call(table: Any, request_id: str) -> dict[str, Any]:
        args = {"request_id": request_id, "decision": decision}
        return decide_module.decide(SOFIA, args, table, NOW, session)

    return Action(f"{decision.lower()}-{session}", call, SOFIA)


def cancel(session: str) -> Action:
    def call(table: Any, request_id: str) -> dict[str, Any]:
        return cancel_module.cancel(LIAM, {"request_id": request_id}, table, NOW, session)

    return Action(f"cancel-{session}", call, LIAM)


def prepare(table: Any, request_id: str, *actions: Action) -> None:
    """Propose and confirm every action, so only the final calls run in the race."""
    done: set[str] = set()
    for act in actions:
        kind = act.name.split("-")[0] + act.who.employee_id
        if kind in done:  # the same action from a second session shares one confirmation
            continue
        done.add(kind)
        proposed = act.run(table, request_id)
        assert proposed["status"] == "NEEDS_CONFIRMATION"
        confirm_action(table, act.who, proposed["action_id"])


def interleave(
    table: Any, monkeypatch: pytest.MonkeyPatch, request_id: str, first: Action, second: Action
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run `first`; at its transaction, `second` runs to completion before it goes out."""
    client = table.meta.client
    real = client.transact_write_items
    seen: dict[str, Any] = {}

    def transact(**kwargs: Any) -> Any:
        client.transact_write_items = real  # the competitor and the retry use the real call
        seen["second"] = second.run(table, request_id)
        return real(**kwargs)

    monkeypatch.setattr(client, "transact_write_items", transact)
    outcome = first.run(table, request_id)
    assert "second" in seen, "the first action never reached its transaction"
    return outcome, seen["second"]


def setup_request(table: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[str, FakeSfn]:
    fake = FakeSfn()
    monkeypatch.setattr(decide_module, "_sfn_client", lambda: fake)
    monkeypatch.setattr(cancel_module, "_sfn_client", lambda: fake)
    booked = submit_confirmed(LIAM, WEEK, table, NOW)
    assert booked["status"] == "PENDING"
    [item] = requests_of(table, LIAM)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET task_token = :t",
        ExpressionAttributeValues={":t": TOKEN},
    )
    return str(booked["request_id"]), fake


def balance_of(table: Any) -> tuple[int, int]:
    return balance(table, LIAM)


def settled(table: Any) -> list[dict[str, Any]]:
    """Audit records from the race itself, without the proposals."""
    return [
        a
        for a in audit_items(table)
        if a["tool"] in ("decide_request", "cancel_pto_request")
        and a["result"]["status"] != "NEEDS_CONFIRMATION"
    ]


def check(
    table: Any,
    fake: FakeSfn,
    request_id: str,
    final_status: str,
    winner_reply: dict[str, Any],
    loser_reply: dict[str, Any],
) -> None:
    [request] = requests_of(table, LIAM)
    assert request["request_id"] == request_id
    assert request["status"] == final_status
    assert "task_token" not in request
    assert "GSI1PK" not in request
    assert winner_reply["status"] == final_status
    assert loser_reply["status"] != "ERROR"
    assert len(fake.calls) == 1
    assert fake.calls[0]["taskToken"] == TOKEN
    available, pending = balance_of(table)
    used = 4000 if final_status == "APPROVED" else 0
    assert (available, pending, used) == ((20000, 0, 4000) if used else (24000, 0, 0))
    assert available + pending + used == TOTAL
    records = settled(table)
    wins = [a for a in records if a["result"]["status"] == final_status]
    refusals = [a for a in records if a not in wins]
    assert len(wins) == 1
    assert len(refusals) == 1
    assert len(records) == 2


# The first action is the loser: the second commits in between its read and its transaction.
NOT_PENDING_PAIRS = [
    pytest.param(approve("s1"), cancel("s1"), "CANCELLED", id="approve-vs-cancel"),
    pytest.param(reject("s1"), cancel("s1"), "CANCELLED", id="reject-vs-cancel"),
    pytest.param(cancel("s1"), approve("s1"), "APPROVED", id="cancel-vs-approve"),
    pytest.param(cancel("s1"), reject("s1"), "REJECTED", id="cancel-vs-reject"),
]


@pytest.mark.parametrize(("loser", "winner", "final"), NOT_PENDING_PAIRS)
def test_the_loser_is_told_the_request_is_no_longer_pending(
    table: Any, monkeypatch: pytest.MonkeyPatch, loser: Action, winner: Action, final: str
) -> None:
    request_id, fake = setup_request(table, monkeypatch)
    prepare(table, request_id, loser, winner)

    loser_reply, winner_reply = interleave(table, monkeypatch, request_id, loser, winner)

    assert loser_reply["status"] == "NOT_PENDING"
    assert loser_reply["request_status"] == final
    assert "replay" not in loser_reply
    check(table, fake, request_id, final, winner_reply, loser_reply)
    assert {a["result"]["status"] for a in settled(table)} == {final, "NOT_PENDING"}


@pytest.mark.parametrize(
    ("first", "second", "final"),
    [
        pytest.param(approve("s1"), reject("s2"), "REJECTED", id="approve-vs-reject"),
        pytest.param(reject("s1"), approve("s2"), "APPROVED", id="reject-vs-approve"),
        pytest.param(approve("s1"), approve("s2"), "APPROVED", id="approve-vs-approve"),
        pytest.param(cancel("s1"), cancel("s2"), "CANCELLED", id="cancel-vs-cancel"),
    ],
)
def test_the_same_actor_twice_gets_the_first_stored_reply(
    table: Any, monkeypatch: pytest.MonkeyPatch, first: Action, second: Action, final: str
) -> None:
    """One actor's two sessions share an idempotency key, so the loser replays the winner."""
    request_id, fake = setup_request(table, monkeypatch)
    prepare(table, request_id, first, second)

    loser_reply, winner_reply = interleave(table, monkeypatch, request_id, first, second)

    assert winner_reply["status"] == final
    assert loser_reply == winner_reply
    assert loser_reply["status"] == final
    [request] = requests_of(table, LIAM)
    assert request["status"] == final
    assert "task_token" not in request
    assert len(fake.calls) == 1
    available, pending = balance_of(table)
    used = 4000 if final == "APPROVED" else 0
    assert available + pending + used == TOTAL
    assert pending == 0
    records = settled(table)
    assert sorted(bool(a["result"].get("replay")) for a in records) == [False, True]
    assert sum(a["result"]["status"] == final for a in records) == 2
