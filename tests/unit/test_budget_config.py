"""The daily token budget comes from DAILY_TOKEN_BUDGETS and DAILY_TOKEN_BUDGET_DEFAULT."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from agent.usage import over_budget, record_usage
from auth.pre_token import Identity
from tests.unit import test_agent_usage
from tools.shared import usage

ACME = Identity("acme", "e005", "employee")
GLOBEX = Identity("globex", "e001", "manager")
NOW = datetime(2027, 3, 9, 23, 59, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DAILY_TOKEN_BUDGETS", raising=False)
    monkeypatch.delenv("DAILY_TOKEN_BUDGET_DEFAULT", raising=False)


table = test_agent_usage.table  # reuse the moto table fixture


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(usage, "log_event", lambda e, **f: seen.append((e, f)))
    return seen


def test_a_tenant_in_the_map_gets_its_own_budget(
    table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DAILY_TOKEN_BUDGETS", '{"acme": 1000000}')
    record_usage(ACME, 500_000, 0, table=table, now=NOW)
    record_usage(GLOBEX, 500_000, 0, table=table, now=NOW)

    assert over_budget(ACME, table=table, now=NOW) is False  # 1,000,000 a day
    assert over_budget(GLOBEX, table=table, now=NOW) is True  # default 200,000


def test_the_map_wins_over_the_budget_item(
    table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table.put_item(Item={"PK": "TENANT#acme", "SK": "BUDGET", "daily_tokens": 1000})
    monkeypatch.setenv("DAILY_TOKEN_BUDGETS", '{"acme": 5000}')
    record_usage(ACME, 2000, 0, table=table, now=NOW)

    assert over_budget(ACME, table=table, now=NOW) is False


def test_the_default_applies_when_there_is_no_map_entry_or_item(
    table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DAILY_TOKEN_BUDGET_DEFAULT", "1000")
    record_usage(GLOBEX, 1000, 0, table=table, now=NOW)

    assert over_budget(GLOBEX, table=table, now=NOW) is True
    assert over_budget(ACME, table=table, now=NOW) is False


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", '"acme"'])
def test_a_bad_map_is_ignored_with_a_warning(
    raw: str, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAILY_TOKEN_BUDGETS", raw)
    assert usage.configured_budget("acme") is None
    assert events == [("budget_config_invalid", {"setting": "DAILY_TOKEN_BUDGETS"})]


@pytest.mark.parametrize("value", ["0", "-5", "1.5", '"7"', "true", "null"])
def test_a_bad_entry_is_ignored_and_names_the_tenant_only(
    value: str, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAILY_TOKEN_BUDGETS", f'{{"acme": {value}, "globex": 300}}')
    assert usage.configured_budget("acme") is None
    assert usage.configured_budget("globex") == 300
    assert events == [
        ("budget_config_invalid", {"setting": "DAILY_TOKEN_BUDGETS", "tenant_id": "acme"})
    ]


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "2.5"])
def test_a_bad_default_falls_back_to_200000_with_a_warning(
    raw: str, events: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAILY_TOKEN_BUDGET_DEFAULT", raw)
    assert usage.configured_default() == 200_000
    assert events == [("budget_config_invalid", {"setting": "DAILY_TOKEN_BUDGET_DEFAULT"})]


def test_nothing_set_means_200000_and_no_warning(
    events: list[tuple[str, dict[str, Any]]],
) -> None:
    assert usage.configured_default() == 200_000
    assert usage.configured_budget("acme") is None
    assert events == []
