"""Per-tenant token metering and the daily token budget.

The table is reached through the agent's own data role with a tenant-scoped session
(tools.shared.tenant_data), so a bug here cannot touch another tenant's items.

Keys: the budget is ``TENANT#<t>`` / ``BUDGET`` (``daily_tokens``); usage is one item per UTC day,
``TENANT#<t>#USAGE#<yyyy-mm>`` / ``DAY#<dd>``, with ``input_tokens``, ``output_tokens``,
``requests`` and ``est_cost_micro_usd``. Everything is an integer; cost is in micro-dollars
(1 USD = 1,000,000), so no float is ever stored.

The daily budget comes from, in order: ``DAILY_TOKEN_BUDGETS`` (a JSON map of tenant id to tokens,
set from the ``daily_token_budgets`` Terraform variable), the tenant's BUDGET item, then
``DAILY_TOKEN_BUDGET_DEFAULT`` (200,000 if unset). Values must be positive integers; a bad one is
logged as ``budget_config_invalid`` (no values) and the next source is used.

The budget is a soft quota: it is read once per turn before the first model call, so a turn that
starts under the budget may finish over it. A failed read lets the turn run (fail open).
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Final

from auth.pre_token import Identity
from tools.shared.logs import log_event
from tools.shared.tenant_data import tenant_table

DEFAULT_DAILY_TOKENS: Final = 200_000
BUDGETS_ENV: Final = "DAILY_TOKEN_BUDGETS"
DEFAULT_ENV: Final = "DAILY_TOKEN_BUDGET_DEFAULT"
BUDGET_MESSAGE: Final = (
    "Your company has reached today's HR agent usage limit. "
    "Please try again tomorrow or contact HR."
)


def _positive_int(value: Any) -> int | None:
    """The value when it is a positive integer (not a bool, float or string), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def configured_default() -> int:
    """The default daily budget: DAILY_TOKEN_BUDGET_DEFAULT, or 200,000 when unset or invalid."""
    raw = os.environ.get(DEFAULT_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_DAILY_TOKENS
    try:
        value = _positive_int(int(raw))
    except ValueError:
        value = None
    if value is None:
        log_event("budget_config_invalid", setting=DEFAULT_ENV)
        return DEFAULT_DAILY_TOKENS
    return value


def configured_budget(tenant_id: str) -> int | None:
    """The tenant's budget from DAILY_TOKEN_BUDGETS, or None when it has no valid entry."""
    raw = os.environ.get(BUDGETS_ENV)
    if raw is None or not raw.strip():
        return None
    try:
        budgets = json.loads(raw)
    except ValueError:
        budgets = None
    if not isinstance(budgets, dict):
        log_event("budget_config_invalid", setting=BUDGETS_ENV)
        return None
    if tenant_id not in budgets:
        return None
    value = _positive_int(budgets[tenant_id])
    if value is None:
        log_event("budget_config_invalid", setting=BUDGETS_ENV, tenant_id=tenant_id)
    return value


def _now() -> datetime:
    """The clock for both the budget read and the metering write (tests replace it)."""
    return datetime.now(UTC)


def usage_table(identity: Identity) -> Any:
    return tenant_table(identity, os.environ["TABLE_NAME"], tool="agent")


def usage_key(tenant_id: str, day: datetime) -> dict[str, str]:
    return {"PK": f"TENANT#{tenant_id}#USAGE#{day:%Y-%m}", "SK": f"DAY#{day:%d}"}


def cost_micro_usd(tokens_in: int, tokens_out: int, price_in: int, price_out: int) -> int:
    """Estimated cost in micro-dollars; prices are micro-dollars per 1,000 tokens.

    Integer math, rounded up, so a turn that used any tokens never costs zero.
    """
    return -(-(tokens_in * price_in + tokens_out * price_out) // 1000)


def _error_code(exc: BaseException) -> str:
    """The AWS error code of a failed call (never its message), else the exception type."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if isinstance(code, str) and code:
            return code
    return type(exc).__name__


def _price(name: str) -> int:
    return int(os.environ.get(name, "0"))


def over_budget(identity: Identity, *, table: Any = None, now: datetime | None = None) -> bool:
    """True when today's tokens have reached the tenant's daily budget.

    Fails open: a read failure is logged (no message, ids only) and the turn proceeds.
    """
    try:
        tenant = identity.tenant_id
        tbl = table if table is not None else usage_table(identity)
        budget = configured_budget(tenant)
        if budget is None:
            item = tbl.get_item(
                Key={"PK": f"TENANT#{tenant}", "SK": "BUDGET"},
                ProjectionExpression="daily_tokens",
                ConsistentRead=True,
            )
            budget = (item.get("Item") or {}).get("daily_tokens", configured_default())
        used = (
            tbl.get_item(Key=usage_key(tenant, now or _now()), ConsistentRead=True).get("Item")
            or {}
        )
        total = int(used.get("input_tokens", 0)) + int(used.get("output_tokens", 0))
        exceeded = total >= int(budget)
    except Exception as exc:  # noqa: BLE001 - a soft quota must never break the turn
        log_event("budget_check_failed", tenant_id=identity.tenant_id, error=_error_code(exc))
        return False
    if exceeded:
        log_event("budget_exceeded", tenant_id=identity.tenant_id)
    return exceeded


def record_usage(
    identity: Identity,
    tokens_in: int,
    tokens_out: int,
    *,
    table: Any = None,
    now: datetime | None = None,
) -> None:
    """Adds one turn to today's Usage item. A failure is logged and never raised."""
    try:
        cost = cost_micro_usd(
            tokens_in,
            tokens_out,
            _price("PRICE_IN_MICRO_USD_PER_1K"),
            _price("PRICE_OUT_MICRO_USD_PER_1K"),
        )
        tbl = table if table is not None else usage_table(identity)
        tbl.update_item(
            Key=usage_key(identity.tenant_id, now or _now()),
            UpdateExpression=(
                "ADD input_tokens :i, output_tokens :o, requests :one, est_cost_micro_usd :c"
            ),
            ExpressionAttributeValues={":i": tokens_in, ":o": tokens_out, ":one": 1, ":c": cost},
        )
    except Exception as exc:  # noqa: BLE001
        log_event("usage_write_failed", tenant_id=identity.tenant_id, error=_error_code(exc))


def tokens_from(metrics: Any) -> tuple[int, int]:
    """(input, output) tokens of the turn, from the agent's ``event_loop_metrics``."""
    usage = getattr(metrics, "accumulated_usage", None)
    if not isinstance(usage, dict):
        return 0, 0
    return int(usage.get("inputTokens", 0) or 0), int(usage.get("outputTokens", 0) or 0)
