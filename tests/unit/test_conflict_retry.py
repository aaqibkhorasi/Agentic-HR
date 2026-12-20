"""A write that loses a DynamoDB transaction conflict is retried from the re-read.

TransactionConflict is not a failed condition: nothing was checked or written. The loser reads
the request again, so it gets the "no longer pending" refusal or tries the transaction again.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from botocore.exceptions import ClientError

import tools.cancel_pto_request.handler as cancel_module
import tools.shared.requests as requests_module
from tests.unit.request_helpers import LIAM, NOW, requests_of, table
from tests.unit.test_request_races import (
    Action,
    approve,
    balance_of,
    cancel,
    prepare,
    settled,
    setup_request,
)
from tools.shared.errors import guarded
from tools.shared.requests import CONFLICT_ATTEMPTS, is_conflict

__all__ = ["table"]


def cancelled(reasons: list[dict[str, str]], code: str = "TransactionCanceledException") -> Any:
    return ClientError(
        {"Error": {"Code": code, "Message": "x"}, "CancellationReasons": reasons},
        "TransactWriteItems",
    )


CONFLICT = [{"Code": "None"}, {"Code": "TransactionConflict"}, {"Code": "None"}]


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (cancelled(CONFLICT), True),
        (cancelled([{"Code": "TransactionConflict"}]), True),
        (cancelled([{"Code": "None"}, {"Code": "ConditionalCheckFailed"}]), False),
        (cancelled([{"Code": "TransactionConflict"}, {"Code": "ConditionalCheckFailed"}]), False),
        (cancelled([{"Code": "None"}]), False),
        (cancelled([]), False),
        (cancelled([], code="TransactionConflictException"), True),
        (cancelled(CONFLICT, code="ThrottlingException"), False),
    ],
)
def test_is_conflict(exc: ClientError, expected: bool) -> None:
    assert is_conflict(exc) is expected


class Conflicts:
    """Make the first `count` transactions fail with a conflict; run `before` once, first."""

    def __init__(
        self,
        table: Any,
        monkeypatch: pytest.MonkeyPatch,
        count: int,
        before: Callable[[], Any] | None = None,
    ) -> None:
        self.calls = 0
        self.sleeps: list[float] = []
        client = table.meta.client
        real = client.transact_write_items

        def transact(**kwargs: Any) -> Any:
            self.calls += 1
            if self.calls <= count:
                if self.calls == 1 and before is not None:
                    client.transact_write_items = real
                    before()
                    client.transact_write_items = transact
                raise cancelled(CONFLICT)
            return real(**kwargs)

        monkeypatch.setattr(client, "transact_write_items", transact)
        monkeypatch.setattr(requests_module, "sleep", self.sleeps.append)


def run_ready(
    table: Any, monkeypatch: pytest.MonkeyPatch, loser: Action, winner: Action
) -> tuple[str, Any]:
    request_id, fake = setup_request(table, monkeypatch)
    prepare(table, request_id, loser, winner)
    return request_id, fake


def test_conflict_with_a_settled_request_gets_the_not_pending_refusal(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    loser, winner = approve("s1"), cancel("s1")
    request_id, fake = run_ready(table, monkeypatch, loser, winner)
    conflicts = Conflicts(table, monkeypatch, 1, lambda: winner.run(table, request_id))

    reply = loser.run(table, request_id)

    # The retry reads the manager queue, which the cancel already emptied: the existing refusal.
    assert reply["status"] == "NOT_FOUND"
    assert len(conflicts.sleeps) == 1
    assert 0.05 <= conflicts.sleeps[0] <= 0.1
    assert {a["result"]["status"] for a in settled(table)} == {"CANCELLED", "NOT_FOUND"}
    assert balance_of(table) == (24000, 0)
    assert len(fake.calls) == 1


def test_cancel_loses_a_conflict_to_an_approval(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    loser, winner = cancel("s1"), approve("s1")
    request_id, _ = run_ready(table, monkeypatch, loser, winner)
    Conflicts(table, monkeypatch, 1, lambda: winner.run(table, request_id))

    reply = loser.run(table, request_id)

    assert reply["status"] == "NOT_PENDING"
    assert reply["request_status"] == "APPROVED"
    assert balance_of(table) == (20000, 0)


@pytest.mark.parametrize("who", [approve("s1"), cancel("s1")], ids=["approve", "cancel"])
def test_conflict_on_a_pending_request_retries_and_succeeds_once(
    table: Any, monkeypatch: pytest.MonkeyPatch, who: Action
) -> None:
    request_id, fake = run_ready(table, monkeypatch, who, who)
    conflicts = Conflicts(table, monkeypatch, 2)

    reply = who.run(table, request_id)

    final = "APPROVED" if who.name.startswith("approve") else "CANCELLED"
    assert reply["status"] == final
    assert conflicts.calls == 3
    assert len(conflicts.sleeps) == 2
    assert conflicts.sleeps[1] >= 0.1  # the wait doubles
    [request] = requests_of(table, LIAM)
    assert request["status"] == final
    assert balance_of(table) == ((20000, 0) if final == "APPROVED" else (24000, 0))
    [record] = settled(table)  # one success audit, no refusal
    assert record["result"]["status"] == final
    assert len(fake.calls) == 1


def test_three_conflicts_in_a_row_end_as_an_error(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = approve("s1")
    request_id, _ = run_ready(table, monkeypatch, who, who)
    conflicts = Conflicts(table, monkeypatch, 99)
    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(
        requests_module, "log_event", lambda event, **fields: logged.append({"e": event, **fields})
    )

    reply = guarded(
        LIAM,
        "decide_request",
        None,
        0.0,
        lambda: table,
        lambda t: who.run(t, request_id),
    )

    assert reply["status"] == "ERROR"
    assert conflicts.calls == CONFLICT_ATTEMPTS
    assert len(conflicts.sleeps) == CONFLICT_ATTEMPTS - 1
    assert logged == [
        {"e": "tool_conflict_retry", "tool": "decide_request", "tenant_id": "acme", "attempt": n}
        for n in (1, 2)
    ]
    assert [r["status"] for r in requests_of(table, LIAM)] == ["PENDING"]
    assert balance_of(table) == (20000, 4000)


def test_other_client_errors_are_not_retried(table: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    who = cancel("s1")
    request_id, _ = run_ready(table, monkeypatch, who, who)
    calls: list[int] = []

    def boom(**kwargs: Any) -> Any:
        calls.append(1)
        raise cancelled([{"Code": "ValidationError"}])

    monkeypatch.setattr(table.meta.client, "transact_write_items", boom)
    monkeypatch.setattr(requests_module, "sleep", lambda s: pytest.fail("slept"))
    with pytest.raises(ClientError):
        cancel_module.cancel(LIAM, {"request_id": request_id}, table, NOW, "s1")
    assert calls == [1]


def test_submit_retries_a_conflict_and_books_once(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.request_helpers import submit_confirmed
    from tests.unit.test_submit_pto_request import WEEK

    client = table.meta.client
    real = client.transact_write_items
    conflicts: list[int] = []
    sleeps: list[float] = []

    def transact(**kwargs: Any) -> Any:
        # Only the booking transaction (it puts the request item) loses, once.
        books = any(
            str(t.get("Put", {}).get("Item", {}).get("SK", "")).startswith("REQ#")
            for t in kwargs["TransactItems"]
        )
        if books and not conflicts:
            conflicts.append(1)
            raise cancelled(CONFLICT)
        return real(**kwargs)

    monkeypatch.setattr(client, "transact_write_items", transact)
    monkeypatch.setattr(requests_module, "sleep", sleeps.append)

    result = submit_confirmed(LIAM, WEEK, table, NOW)

    assert result["status"] == "PENDING"
    assert conflicts == [1] and len(sleeps) == 1
    assert len(requests_of(table, LIAM)) == 1
    assert balance_of(table) == (20000, 4000)
