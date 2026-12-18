"""Drive the chat API at a fixed arrival rate and report latency and cost.

    python -m loadtest.run --api-url ... --user-pool-id ... --client-id ... --table ...

Signs in the load users (two per load tenant), then sends read-only questions (a policy
question, a balance question, a request list) at a fixed rate with a cap on requests in
flight. A request that cannot start because the cap is reached is counted as skipped, and
the achieved rate is reported as it was. Throttling is a result, not a failure.

Cost per request is the change in the load tenants' Usage items (before vs after the run,
UTC days) divided by the change in their request count, in integer micro-dollars.
Writes a JSON result to loadtest/results/. Never prints the password or a token.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import boto3

from agent.chat import PASSWORD_ENV, ask, new_session_id, sign_in
from agent.usage import BUDGET_MESSAGE, usage_key
from loadtest.tenants import TENANT_COUNT, build_tenants

QUESTIONS: Final[dict[str, str]] = {
    "policy": "How many vacation days can I carry over into next year?",
    "balance": "What is my current vacation and sick leave balance?",
    "requests": "Show me my time off requests.",
}
KINDS: Final = tuple(QUESTIONS)
OUTCOMES: Final = ("ok", "budget", "throttle", "gateway_timeout", "error", "timeout")
RESULTS_DIR: Final = Path(__file__).parent / "results"
SETTLE_INTERVAL: Final = 15.0  # seconds between two reads of the usage totals
SETTLE_MAX: Final = 300.0  # the agent writes usage after it answers, even after a gateway timeout
_STATUS: Final = re.compile(r"\bHTTP (\d{3})\b")


# ---------------------------------------------------------------- statistics


def percentile(sorted_values: Sequence[float], pct: float) -> float | None:
    """Nearest-rank percentile of an ascending list; None when it is empty."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(pct / 100 * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def latency_stats(latencies: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(latencies)
    return {
        "count": len(ordered),
        "p50": percentile(ordered, 50),
        "p95": percentile(ordered, 95),
        "p99": percentile(ordered, 99),
        "max": ordered[-1] if ordered else None,
    }


@dataclass(frozen=True)
class Record:
    tenant: str
    kind: str
    outcome: str
    latency: float
    detail: str = ""


def classify(result: Any, exc: BaseException | None) -> tuple[str, str]:
    """(outcome, detail) of one response or exception."""
    if exc is not None:
        timed_out = isinstance(exc, TimeoutError) or (
            isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
        )
        return ("timeout" if timed_out else "error"), type(exc).__name__
    if not isinstance(result, dict):
        return (
            "error",
            "no result" if result is None else f"unexpected {type(result).__name__} body",
        )
    answer = result.get("answer")
    if isinstance(answer, str) and answer:
        return ("budget" if answer == BUDGET_MESSAGE else "ok"), ""
    error = str(result.get("error", "no answer"))
    match = _STATUS.search(error)
    status = int(match.group(1)) if match else 0
    if status == 429 or "hrottl" in error:
        return "throttle", error
    if status in (503, 504):
        return "gateway_timeout", error
    return "error", error


def summarize(records: Sequence[Record]) -> dict[str, Any]:
    """Latency of answered requests (ok) overall and per kind, plus counts per outcome."""
    ok = [r for r in records if r.outcome == "ok"]
    outcomes = Counter(r.outcome for r in records)
    return {
        "outcomes": {name: outcomes.get(name, 0) for name in OUTCOMES},
        "latency_ok": latency_stats([r.latency for r in ok]),
        "latency_ok_by_kind": {
            kind: latency_stats([r.latency for r in ok if r.kind == kind]) for kind in KINDS
        },
        "latency_all": latency_stats([r.latency for r in records]),
        "gateway_timeout": latency_stats(
            [r.latency for r in records if r.outcome == "gateway_timeout"]
        ),
    }


# ---------------------------------------------------------------- usage and cost


@dataclass(frozen=True)
class Totals:
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0
    cost_micro_usd: int = 0

    def minus(self, other: Totals) -> Totals:
        return Totals(
            self.input_tokens - other.input_tokens,
            self.output_tokens - other.output_tokens,
            self.requests - other.requests,
            self.cost_micro_usd - other.cost_micro_usd,
        )


def per_request(delta: Totals) -> dict[str, int | None]:
    """Integer tokens and micro-dollars per metered request (None when nothing was metered)."""
    if delta.requests <= 0:
        return {"input_tokens": None, "output_tokens": None, "cost_micro_usd": None}
    n = delta.requests
    return {
        "input_tokens": delta.input_tokens // n,
        "output_tokens": delta.output_tokens // n,
        "cost_micro_usd": delta.cost_micro_usd // n,
    }


def usage_days(now: datetime) -> list[datetime]:
    """The UTC days whose Usage items a run starting at `now` can touch (it never lasts a day)."""
    return [now, now + timedelta(days=1)]


def read_totals(table: Any, tenants: Sequence[str], days: Sequence[datetime]) -> Totals:
    total = Totals()
    for tenant in tenants:
        for day in days:
            item = table.get_item(Key=usage_key(tenant, day), ConsistentRead=True).get("Item")
            if item:
                total = Totals(
                    total.input_tokens + int(item.get("input_tokens", 0)),
                    total.output_tokens + int(item.get("output_tokens", 0)),
                    total.requests + int(item.get("requests", 0)),
                    total.cost_micro_usd + int(item.get("est_cost_micro_usd", 0)),
                )
    return total


def settle(
    read: Callable[[], Totals],
    *,
    sleep: Callable[[float], None] = time.sleep,
    interval: float = SETTLE_INTERVAL,
    max_wait: float = SETTLE_MAX,
) -> tuple[Totals, float, bool]:
    """Read the totals until two reads `interval` apart agree. Returns (totals, waited, settled)."""
    last = read()
    waited = 0.0
    while waited < max_wait:
        sleep(interval)
        waited += interval
        current = read()
        if current == last:
            return current, waited, True
        last = current
    return last, waited, False


# ---------------------------------------------------------------- scheduler


def schedule(
    total: int,
    rate: float,
    try_start: Callable[[int], bool],
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, int, float]:
    """Offer `total` arrivals at `rate` per second. Returns (started, skipped, elapsed)."""
    t0 = now()
    started = skipped = 0
    for i in range(total):
        wait = t0 + i / rate - now()
        if wait > 0:
            sleep(wait)
        if try_start(i):
            started += 1
        else:
            skipped += 1
    return started, skipped, now() - t0


class Gate:
    """At most `cap` jobs in flight; a job that cannot start is refused, not queued."""

    def __init__(self, cap: int) -> None:
        self._slots = threading.BoundedSemaphore(cap)

    def try_start(
        self, submit: Callable[[Callable[[], None]], Any], job: Callable[[], None]
    ) -> bool:
        if not self._slots.acquire(blocking=False):
            return False

        def wrapped() -> None:
            try:
                job()
            finally:
                self._slots.release()

        submit(wrapped)
        return True


# ---------------------------------------------------------------- the run


@dataclass(frozen=True)
class Plan:
    tenant: str
    email: str
    kind: str


def build_plan(total: int, seed: int, tenant_count: int = TENANT_COUNT) -> list[Plan]:
    rng = random.Random(seed)
    users = [
        (t.tenant_id, e.email) for t in build_tenants(tenant_count) for e in t.signin_seed.employees
    ]
    return [Plan(*rng.choice(users), rng.choice(KINDS)) for _ in range(total)]


def run_load(
    *,
    plan: Sequence[Plan],
    rate: float,
    cap: int,
    url: str,
    tokens: dict[str, str],
    ask_fn: Callable[[str, str, str, str], dict[str, Any]] = ask,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[Record], int, int, float]:
    records: list[Record] = []
    lock = threading.Lock()
    gate = Gate(cap)

    def make_job(item: Plan) -> Callable[[], None]:
        def job() -> None:
            start = now()
            result: dict[str, Any] | None = None
            error: BaseException | None = None
            try:
                result = ask_fn(url, tokens[item.email], new_session_id(), QUESTIONS[item.kind])
            except Exception as exc:  # noqa: BLE001 - every failure is a result
                error = exc
            try:
                outcome, detail = classify(result, error)
            except Exception as exc:  # noqa: BLE001 - a record is written whatever happens
                outcome, detail = "error", type(exc).__name__
            with lock:
                records.append(Record(item.tenant, item.kind, outcome, now() - start, detail))

        return job

    with ThreadPoolExecutor(max_workers=cap) as pool:
        started, skipped, elapsed = schedule(
            len(plan),
            rate,
            lambda i: gate.try_start(pool.submit, make_job(plan[i])),
            now=now,
            sleep=sleep,
        )
    return records, started, skipped, elapsed


def sign_in_all(
    pool_id: str, client_id: str, password: str, emails: Sequence[str]
) -> dict[str, str]:
    with ThreadPoolExecutor(max_workers=10) as pool:
        tokens = list(pool.map(lambda e: sign_in(pool_id, client_id, e, password), emails))
    return dict(zip(emails, tokens, strict=True))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loadtest.run", description="Load the chat API.")
    parser.add_argument("--api-url", default=os.environ.get("AGENTIC_HR_API_URL"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--client-id", default=os.environ.get("AGENTIC_HR_CLIENT_ID"))
    parser.add_argument("--table", default=os.environ.get("AGENTIC_HR_TABLE_NAME"))
    parser.add_argument("--rate", type=float, default=2.0, help="turns per second")
    parser.add_argument("--duration", type=float, default=300.0, help="seconds")
    parser.add_argument("--max-in-flight", type=int, default=20)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--settle-interval", type=float, default=SETTLE_INTERVAL)
    parser.add_argument("--settle-max", type=float, default=SETTLE_MAX)
    args = parser.parse_args(argv)
    for name in ("api_url", "user_pool_id", "client_id", "table"):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required")
    if args.rate <= 0 or args.duration <= 0 or args.max_in_flight < 1:
        parser.error("rate, duration and max-in-flight must be positive")
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        print(f"load: set {PASSWORD_ENV}", file=sys.stderr)
        return 2

    plan = build_plan(round(args.rate * args.duration), args.seed)
    tenants = sorted({p.tenant for p in plan} | {t.tenant_id for t in build_tenants()})
    table = boto3.resource("dynamodb").Table(args.table)
    emails = sorted({p.email for p in plan})
    print(f"signing in {len(emails)} users")
    tokens = sign_in_all(args.user_pool_id, args.client_id, password, emails)

    first_day = datetime.now(UTC)
    days = usage_days(first_day)
    before = read_totals(table, tenants, days)
    started_at = datetime.now(UTC)
    print(f"sending {len(plan)} turns at {args.rate}/s, max {args.max_in_flight} in flight")
    records, started, skipped, elapsed = run_load(
        plan=plan, rate=args.rate, cap=args.max_in_flight, url=args.api_url, tokens=tokens
    )
    after, settle_waited, usage_settled = settle(
        lambda: read_totals(table, tenants, days),
        interval=args.settle_interval,
        max_wait=args.settle_max,
    )
    delta = after.minus(before)

    summary = summarize(records)
    report: dict[str, Any] = {
        "started_at": started_at.isoformat(),
        "settings": {
            "rate": args.rate,
            "duration": args.duration,
            "max_in_flight": args.max_in_flight,
            "seed": args.seed,
            "tenants": len(tenants),
            "users": len(emails),
        },
        "scheduled": len(plan),
        "started": started,
        "skipped_concurrency_cap": skipped,
        "schedule_seconds": round(elapsed, 3),
        # started turns over the scheduled window (turns / rate), not the last arrival time
        "achieved_rate": round(started / (len(plan) / args.rate), 3),
        **summary,
        "usage_delta": asdict(delta),
        # Per metered turn: a turn the API gave up on (gateway_timeout) still runs and costs money.
        "per_metered_turn": per_request(delta),
        "metered_turns": delta.requests,
        "settle_seconds": settle_waited,
        "usage_settled": usage_settled,
        # Turns still running after the wait would add to these, so they are a lower bound.
        "cost_is_lower_bound": not usage_settled,
        "ok_answers": summary["outcomes"]["ok"],
        "errors": Counter(r.detail for r in records if r.outcome in ("error", "timeout")),
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{started_at:%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(report, indent=2, default=dict) + "\n")
    if not usage_settled:
        print("warning: usage was still changing; cost figures are a lower bound")
    print(json.dumps(report, indent=2, default=dict))
    print(f"results: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
