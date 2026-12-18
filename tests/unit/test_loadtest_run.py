"""Statistics, classification and scheduling of the load runner (no network)."""

from __future__ import annotations

import threading
import urllib.error
from typing import Any

import pytest

from agent.usage import BUDGET_MESSAGE
from loadtest.run import (
    Gate,
    Plan,
    Record,
    Totals,
    build_plan,
    classify,
    latency_stats,
    per_request,
    percentile,
    run_load,
    schedule,
    summarize,
)


def test_percentile_nearest_rank() -> None:
    values = [float(n) for n in range(1, 101)]
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile(values, 99) == 99
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 75) == 3.0


def test_percentile_edges() -> None:
    assert percentile([], 95) is None
    assert percentile([7.0], 50) == 7.0
    assert percentile([7.0], 99) == 7.0
    assert percentile([1.0, 2.0], 100) == 2.0
    assert percentile([1.0, 2.0], 0) == 1.0


def test_latency_stats_sorts_its_input() -> None:
    stats = latency_stats([3.0, 1.0, 2.0])
    assert stats == {"count": 3, "p50": 2.0, "p95": 3.0, "p99": 3.0, "max": 3.0}
    assert latency_stats([])["p95"] is None


def test_summary_groups_by_kind_and_outcome() -> None:
    records = [
        Record("load01", "policy", "ok", 1.0),
        Record("load01", "policy", "ok", 3.0),
        Record("load02", "balance", "ok", 2.0),
        Record("load02", "balance", "throttle", 0.1),
        Record("load03", "requests", "budget", 0.2),
        Record("load03", "requests", "timeout", 9.0),
        Record("load03", "requests", "error", 0.3),
    ]
    summary = summarize(records)
    records.append(Record("load03", "policy", "gateway_timeout", 30.0))
    records.append(Record("load03", "policy", "gateway_timeout", 31.0))
    summary = summarize(records)
    assert summary["outcomes"] == {
        "ok": 3,
        "budget": 1,
        "throttle": 1,
        "gateway_timeout": 2,
        "error": 1,
        "timeout": 1,
    }
    assert summary["gateway_timeout"]["count"] == 2
    assert summary["gateway_timeout"]["p50"] == 30.0
    assert summary["latency_ok"]["count"] == 3
    assert summary["latency_ok"]["p50"] == 2.0
    by_kind = summary["latency_ok_by_kind"]
    assert by_kind["policy"]["count"] == 2 and by_kind["policy"]["max"] == 3.0
    assert by_kind["balance"]["count"] == 1
    assert by_kind["requests"]["count"] == 0 and by_kind["requests"]["p50"] is None
    assert summary["latency_all"]["count"] == 9


def test_cost_per_request_uses_integer_deltas() -> None:
    before = Totals(1_000, 200, 4, 5_000)
    after = Totals(31_000, 5_200, 14, 65_001)
    delta = after.minus(before)
    assert delta == Totals(30_000, 5_000, 10, 60_001)
    assert per_request(delta) == {
        "input_tokens": 3_000,
        "output_tokens": 500,
        "cost_micro_usd": 6_000,
    }
    for value in per_request(delta).values():
        assert isinstance(value, int)


def test_per_request_with_nothing_metered() -> None:
    assert per_request(Totals())["cost_micro_usd"] is None


def test_classify_answers_and_errors() -> None:
    assert classify({"answer": "You have 8 days."}, None) == ("ok", "")
    assert classify({"answer": BUDGET_MESSAGE}, None) == ("budget", "")
    assert classify({"error": "HTTP 429"}, None) == ("throttle", "HTTP 429")
    assert classify({"error": "ThrottlingException"}, None)[0] == "throttle"
    assert classify({"error": "HTTP 504"}, None) == ("gateway_timeout", "HTTP 504")
    assert classify({"error": "HTTP 503"}, None) == ("gateway_timeout", "HTTP 503")
    assert classify({"error": "HTTP 500"}, None) == ("error", "HTTP 500")
    assert classify({}, None)[0] == "error"
    assert classify({"answer": ""}, None)[0] == "error"


def test_classify_exceptions() -> None:
    assert classify(None, TimeoutError())[0] == "timeout"
    assert classify(None, TimeoutError())[0] == "timeout"
    assert classify(None, urllib.error.URLError(TimeoutError()))[0] == "timeout"
    assert classify(None, urllib.error.URLError("refused")) == ("error", "URLError")
    assert classify(None, ValueError("x")) == ("error", "ValueError")


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def test_schedule_keeps_the_rate() -> None:
    clock = FakeClock()
    times: list[float] = []

    def start(i: int) -> bool:
        times.append(clock.now())
        return True

    started, skipped, elapsed = schedule(20, 2.0, start, now=clock.now, sleep=clock.sleep)
    assert (started, skipped) == (20, 0)
    assert times == pytest.approx([100.0 + i * 0.5 for i in range(20)])
    assert elapsed == pytest.approx(9.5)


def test_schedule_does_not_sleep_when_behind() -> None:
    clock = FakeClock()

    def slow(i: int) -> bool:
        clock.t += 2.0  # each start takes longer than the interval
        return True

    started, _, elapsed = schedule(5, 2.0, slow, now=clock.now, sleep=clock.sleep)
    assert started == 5
    assert elapsed == pytest.approx(10.0)  # 5 starts of 2 s, no extra sleeping


def test_gate_refuses_past_the_cap_and_frees_slots() -> None:
    gate = Gate(2)
    pending: list[Any] = []
    assert gate.try_start(pending.append, lambda: None)
    assert gate.try_start(pending.append, lambda: None)
    assert not gate.try_start(pending.append, lambda: None)
    pending.pop(0)()  # one job finishes
    assert gate.try_start(pending.append, lambda: None)
    assert not gate.try_start(pending.append, lambda: None)


def test_schedule_counts_skipped_when_the_cap_is_full() -> None:
    clock = FakeClock()
    gate = Gate(3)
    pending: list[Any] = []
    started, skipped, _ = schedule(
        10,
        2.0,
        lambda i: gate.try_start(pending.append, lambda: None),
        now=clock.now,
        sleep=clock.sleep,
    )
    assert (started, skipped) == (3, 7)  # nothing ever finishes


def test_run_load_with_a_fake_ask() -> None:
    clock = FakeClock()
    lock = threading.Lock()
    sessions: list[str] = []
    plan = [
        Plan("load01", "a@load01.example", "policy"),
        Plan("load02", "b@load02.example", "balance"),
    ] * 3

    def fake_ask(url: str, token: str, session_id: str, prompt: str) -> dict[str, Any]:
        with lock:
            sessions.append(session_id)
        assert url == "https://api.example/chat"
        assert token.startswith("tok-")
        n = len(sessions)
        if n == 1:
            raise TimeoutError
        return {"error": "HTTP 429"} if n == 2 else {"answer": "fine"}

    records, started, skipped, _ = run_load(
        plan=plan,
        rate=2.0,
        cap=6,
        url="https://api.example/chat",
        tokens={"a@load01.example": "tok-a", "b@load02.example": "tok-b"},
        ask_fn=fake_ask,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert (started, skipped) == (6, 0)
    assert len(set(sessions)) == 6  # a fresh session per request
    outcomes = sorted(r.outcome for r in records)
    assert outcomes == ["error"] * 0 + ["ok"] * 4 + ["throttle", "timeout"]


def test_build_plan_is_seeded_and_uses_load_users() -> None:
    first = build_plan(40, seed=3, tenant_count=5)
    assert first == build_plan(40, seed=3, tenant_count=5)
    assert first != build_plan(40, seed=4, tenant_count=5)
    assert all(p.email.endswith(f"@{p.tenant}.example") for p in first)
    assert {p.kind for p in first} <= {"policy", "balance", "requests"}
