"""Token metering and the daily budget: keys, integer cost, fail-open, no model call over budget."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from moto import mock_aws

from agent import app as module
from agent.app import answer
from agent.usage import BUDGET_MESSAGE, cost_micro_usd, over_budget, record_usage, tokens_from
from auth.pre_token import Identity
from tests.unit.test_agent_app import FakeAgent, Recorder
from tests.unit.tool_helpers import SOFIA_CLAIMS, bearer
from tools.shared import usage

ACME = Identity("acme", "e005", "employee")
NOW = datetime(2027, 3, 9, 23, 59, tzinfo=UTC)
TOKEN = bearer(SOFIA_CLAIMS)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("PRICE_IN_MICRO_USD_PER_1K", "800")
    monkeypatch.setenv("PRICE_OUT_MICRO_USD_PER_1K", "3200")
    with mock_aws():
        created = boto3.resource("dynamodb").create_table(
            TableName="hr-agent",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")],
            BillingMode="PAY_PER_REQUEST",
        )
        yield created


def usage_item(table: Any, tenant: str = "acme") -> dict[str, Any]:
    key = {"PK": f"TENANT#{tenant}#USAGE#2027-03", "SK": "DAY#09"}
    return table.get_item(Key=key, ConsistentRead=True).get("Item", {})


def test_metering_adds_to_the_day_item_with_integer_values(table: Any) -> None:
    record_usage(ACME, 1500, 400, table=table, now=NOW)
    record_usage(ACME, 500, 100, table=table, now=NOW)

    item = usage_item(table)

    assert item["input_tokens"] == 2000 and item["output_tokens"] == 500
    assert item["requests"] == 2
    # ceil(1500*800/1000 + 400*3200/1000) = 2480, then 500 and 100 -> 720
    assert item["est_cost_micro_usd"] == 2480 + 720
    assert all(
        isinstance(item[k], Decimal) and item[k] == int(item[k]) for k in item if k[0] in "ior e"
    )


def test_usage_is_keyed_by_tenant_and_utc_day(table: Any) -> None:
    record_usage(ACME, 10, 10, table=table, now=NOW)
    record_usage(ACME, 10, 10, table=table, now=datetime(2027, 4, 1, 0, 0, tzinfo=UTC))

    keys = sorted((i["PK"], i["SK"]) for i in table.scan()["Items"])

    assert keys == [
        ("TENANT#acme#USAGE#2027-03", "DAY#09"),
        ("TENANT#acme#USAGE#2027-04", "DAY#01"),
    ]


def test_cost_uses_integer_math_rounded_up() -> None:
    assert cost_micro_usd(1000, 1000, 800, 3200) == 4000
    assert cost_micro_usd(1, 0, 800, 3200) == 1  # 0.8 rounds up, never zero
    assert cost_micro_usd(0, 0, 800, 3200) == 0
    assert cost_micro_usd(1500, 400, 800, 3200) == 2480
    assert isinstance(cost_micro_usd(3, 7, 800, 3200), int)


def test_tokens_come_from_the_accumulated_usage() -> None:
    metrics = SimpleNamespace(accumulated_usage={"inputTokens": 12, "outputTokens": 5})
    assert tokens_from(metrics) == (12, 5)
    assert tokens_from(None) == (0, 0)


def test_budget_defaults_to_200000_when_the_item_is_missing(table: Any) -> None:
    record_usage(ACME, 100_000, 99_999, table=table, now=NOW)
    assert over_budget(ACME, table=table, now=NOW) is False

    record_usage(ACME, 1, 0, table=table, now=NOW)
    assert over_budget(ACME, table=table, now=NOW) is True


def test_budget_item_overrides_the_default_and_other_days_do_not_count(table: Any) -> None:
    table.put_item(Item={"PK": "TENANT#acme", "SK": "BUDGET", "daily_tokens": 1000})
    record_usage(ACME, 600, 400, table=table, now=NOW)

    assert over_budget(ACME, table=table, now=NOW) is True
    assert over_budget(ACME, table=table, now=datetime(2027, 3, 10, 0, 1, tzinfo=UTC)) is False


def test_another_tenants_usage_does_not_count(table: Any) -> None:
    record_usage(Identity("globex", "e001", "manager"), 500_000, 0, table=table, now=NOW)

    assert over_budget(ACME, table=table, now=NOW) is False


class BrokenTable:
    def get_item(self, **_: Any) -> Any:
        raise RuntimeError("secret detail")

    def update_item(self, **_: Any) -> Any:
        raise RuntimeError("secret detail")


def test_a_budget_read_failure_fails_open_and_logs_ids_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(usage, "log_event", lambda e, **f: events.append((e, f)))

    assert over_budget(ACME, table=BrokenTable()) is False

    assert events == [("budget_check_failed", {"tenant_id": "acme", "error": "RuntimeError"})]


def test_a_usage_write_failure_is_logged_and_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(usage, "log_event", lambda e, **f: events.append((e, f)))

    record_usage(ACME, 1, 1, table=BrokenTable())

    assert [e for e, _ in events] == ["usage_write_failed"]


@dataclass
class Spy:
    items: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    updates: list[dict[str, Any]] = field(default_factory=list)

    def get_item(self, Key: dict[str, str], **_: Any) -> dict[str, Any]:  # noqa: N803
        item = self.items.get((Key["PK"], Key["SK"]))
        return {"Item": item} if item else {}

    def update_item(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)


class MeteredAgent(FakeAgent):
    event_loop_metrics = SimpleNamespace(accumulated_usage={"inputTokens": 700, "outputTokens": 90})

    def __call__(self, prompt: str) -> Any:
        return super().__call__(prompt)


class RaisingAgent(MeteredAgent):
    def __call__(self, prompt: str) -> Any:
        raise RuntimeError("max tokens reached")


def ask(rec: Recorder, agent_factory: Any = None) -> dict[str, str]:
    return answer(
        "hello", TOKEN, "s" * 40, mcp_factory=rec.mcp, agent_factory=agent_factory or rec.agent
    )


def test_a_turn_meters_tokens_and_logs_them(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = Spy()
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(usage, "usage_table", lambda identity: spy)
    monkeypatch.setattr(usage, "_now", lambda: NOW)
    monkeypatch.setattr(module, "log_event", lambda e, **f: events.append((e, f)))
    monkeypatch.setenv("PRICE_IN_MICRO_USD_PER_1K", "800")
    monkeypatch.setenv("PRICE_OUT_MICRO_USD_PER_1K", "3200")

    ask(Recorder(), lambda tools, messages: MeteredAgent(tools, messages))

    [(_, turn)] = [e for e in events if e[0] == "agent_turn"]
    assert turn["tokens_in"] == 700 and turn["tokens_out"] == 90
    assert turn["session_id"] == "s" * 40
    [update] = spy.updates
    assert update["ExpressionAttributeValues"] == {":i": 700, ":o": 90, ":one": 1, ":c": 848}
    assert update["Key"] == {"PK": "TENANT#acme#USAGE#2027-03", "SK": "DAY#09"}


def test_a_turn_that_raises_is_still_metered_and_the_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = Spy()
    monkeypatch.setattr(usage, "usage_table", lambda identity: spy)

    with pytest.raises(RuntimeError, match="max tokens reached"):
        ask(Recorder(), lambda tools, messages: RaisingAgent(tools, messages))

    [update] = spy.updates
    assert update["ExpressionAttributeValues"][":i"] == 700
    assert update["ExpressionAttributeValues"][":o"] == 90


def test_the_budget_read_asks_for_daily_tokens_only(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[dict[str, Any]] = []

    class Reads(Spy):
        def get_item(self, **kwargs: Any) -> dict[str, Any]:
            reads.append(kwargs)
            return {}

    over_budget(ACME, table=Reads(), now=NOW)

    budget = [r for r in reads if r["Key"]["SK"] == "BUDGET"]
    assert budget[0]["ProjectionExpression"] == "daily_tokens"
    assert budget[0]["ConsistentRead"] is True


def test_over_budget_returns_the_fixed_reply_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = NOW
    monkeypatch.setattr(usage, "_now", lambda: NOW)
    spy = Spy(
        items={
            ("TENANT#acme", "BUDGET"): {"daily_tokens": 100},
            (usage.usage_key("acme", now)["PK"], usage.usage_key("acme", now)["SK"]): {
                "input_tokens": 80,
                "output_tokens": 20,
            },
        }
    )
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(usage, "usage_table", lambda identity: spy)
    monkeypatch.setattr(usage, "log_event", lambda e, **f: events.append((e, f)))
    rec = Recorder()

    reply = ask(rec)

    assert reply == {"answer": BUDGET_MESSAGE}
    assert rec.agents == [] and rec.mcps == []
    assert events == [("budget_exceeded", {"tenant_id": "acme"})]
    assert spy.updates == []


def test_a_broken_usage_table_does_not_fail_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage, "usage_table", lambda identity: BrokenTable())
    monkeypatch.setattr(usage, "log_event", lambda *a, **k: None)

    assert ask(Recorder()) == {"answer": "answer to hello", "sources": []}


class DeniedTable:
    def get_item(self, **_: Any) -> Any:
        from botocore.exceptions import ClientError

        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "secret detail"}}, "GetItem"
        )


def test_a_denied_budget_read_logs_the_aws_error_code_not_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(usage, "log_event", lambda e, **f: events.append((e, f)))

    assert over_budget(ACME, table=DeniedTable()) is False

    assert events == [
        ("budget_check_failed", {"tenant_id": "acme", "error": "AccessDeniedException"})
    ]
