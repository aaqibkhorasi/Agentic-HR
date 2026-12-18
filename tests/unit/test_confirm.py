"""tools/shared/confirm.py: the propose transaction keeps the confirmation item first."""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from tests.unit.request_helpers import LIAM, NOW
from tools.shared.confirm import CONFIRMATION_ITEM_INDEX, propose


class _Client:
    def __init__(self, reasons: list[dict[str, str]] | None = None) -> None:
        self.items: list[dict[str, Any]] = []
        self.reasons = reasons

    def transact_write_items(self, **kwargs: Any) -> None:
        self.items = kwargs["TransactItems"]
        if self.reasons is not None:
            raise ClientError(
                {
                    "Error": {"Code": "TransactionCanceledException", "Message": "x"},
                    "CancellationReasons": self.reasons,
                },
                "TransactWriteItems",
            )


class _Table:
    name = "hr-agent"

    def __init__(self, client: _Client) -> None:
        self.meta = type("Meta", (), {"client": client})()
        self.audits: list[dict[str, Any]] = []

    def put_item(self, Item: dict[str, Any]) -> None:  # noqa: N803
        self.audits.append(Item)


def test_the_confirmation_put_is_the_item_at_the_pinned_index() -> None:
    client = _Client()
    propose(_Table(client), LIAM, "cancel_pto_request", {"request_id": "r_x"}, NOW, {"PK": "a"})

    item = client.items[CONFIRMATION_ITEM_INDEX]["Put"]["Item"]
    assert str(item["SK"]).startswith("CONFIRM#e005#")
    assert item["PK"] == "TENANT#acme"
    assert CONFIRMATION_ITEM_INDEX == 0


def test_only_a_condition_failure_at_the_pinned_index_is_read_as_a_spent_confirmation() -> None:
    ours = _Table(_Client([{"Code": "ConditionalCheckFailed"}, {"Code": "None"}]))
    propose(ours, LIAM, "cancel_pto_request", {"request_id": "r_x"}, NOW, {"PK": "a"})
    assert ours.audits == [{"PK": "a"}]  # swallowed: the call is still audited
