"""PTO requests in the single table: keys, items, reads and transaction results.

Keys (every one starts with TENANT#<tenant_id>):

- request      TENANT#t#EMP#e / REQ#<start>#<request_id>
- balance      TENANT#t#EMP#e / BAL#<leave_type>
- manager queue (GSI1)  TENANT#t#APPROVER#<manager> / STATUS#PENDING#<created_at>
- idempotency  TENANT#t#IDEM#<key> / IDEM, expires after 7 days (TTL)

Idempotency keys are derived from the request, never invented by the model:
a retry of the same call always maps to the same key.
"""

from __future__ import annotations

import hashlib
import random
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any, Final

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.shared.hours import hours
from tools.shared.logs import log_event

PENDING: Final = "PENDING"
APPROVED: Final = "APPROVED"
CANCELLED: Final = "CANCELLED"
REJECTED: Final = "REJECTED"
ACTIVE_STATUSES: Final = frozenset({PENDING, APPROVED})
IDEMPOTENCY_TTL: Final = timedelta(days=7)
CONFLICT_ATTEMPTS: Final = 3  # tries in total, the first included
CONFLICT_BACKOFF: Final = 0.05  # seconds; the wait is 50-100 ms, then 100-200 ms


def tenant_pk(identity: Identity) -> str:
    return f"TENANT#{identity.tenant_id}"


def employee_pk(identity: Identity) -> str:
    return f"TENANT#{identity.tenant_id}#EMP#{identity.employee_id}"


def approver_pk(identity: Identity, approver_id: str) -> str:
    return f"TENANT#{identity.tenant_id}#APPROVER#{approver_id}"


def idempotency_key_item(identity: Identity, key: str) -> dict[str, str]:
    return {"PK": f"TENANT#{identity.tenant_id}#IDEM#{key}", "SK": "IDEM"}


def submit_key(identity: Identity, leave_type: str, start: date, end: date) -> str:
    raw = "|".join(
        (identity.tenant_id, identity.employee_id, leave_type, start.isoformat(), end.isoformat())
    )
    return "submit-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def cancel_key(identity: Identity, request_id: str) -> str:
    """Per employee, so one person never gets another's stored reply."""
    return f"cancel-{identity.employee_id}-{request_id}"


def new_request_id() -> str:
    return "r_" + secrets.token_hex(6)


def new_event_id() -> str:
    return secrets.token_hex(8)


def idempotency_item(
    identity: Identity, key: str, result: Mapping[str, Any], now: datetime
) -> dict[str, Any]:
    return {
        **idempotency_key_item(identity, key),
        "result": dict(result),
        "created_at": now.isoformat(timespec="milliseconds"),
        "expires_at": int((now + IDEMPOTENCY_TTL).timestamp()),
    }


def stored_result(table: Any, identity: Identity, key: str) -> dict[str, Any] | None:
    item = table.get_item(Key=idempotency_key_item(identity, key), ConsistentRead=True).get("Item")
    return dict(item["result"]) if item else None


def employee_requests(
    table: Any, identity: Identity, employee_id: str, starting_by: date | None = None
) -> list[dict[str, Any]]:
    """The request items of one employee of the caller's tenant, oldest start first.

    With starting_by, only requests whose start is on or before that day (the sort key is
    REQ#<start>#<id>); the caller still filters for overlap.
    """
    sk = Key("SK").begins_with("REQ#")
    if starting_by is not None:
        sk = Key("SK").between("REQ#", f"REQ#{starting_by.isoformat()}#~")
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(f"{tenant_pk(identity)}#EMP#{employee_id}") & sk,
        "ConsistentRead": True,
    }
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def own_requests(table: Any, identity: Identity) -> list[dict[str, Any]]:
    """The caller's request items, oldest start first."""
    return employee_requests(table, identity, identity.employee_id)


def pending_for_approver(table: Any, identity: Identity) -> list[dict[str, Any]]:
    """The caller's approval queue (GSI1), oldest first. Eventually consistent."""
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "IndexName": "GSI1",
        "KeyConditionExpression": Key("GSI1PK").eq(approver_pk(identity, identity.employee_id))
        & Key("GSI1SK").begins_with(f"STATUS#{PENDING}#"),
        "ScanIndexForward": True,
    }
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def request_view(item: Mapping[str, Any]) -> dict[str, Any]:
    """What the model sees of a request: no note, no ids of other people."""
    return {
        "request_id": item["request_id"],
        "leave_type": item["leave_type"],
        "start": item["start"],
        "end": item["end"],
        "hours": hours(int(item["hours"])),
        "status": item["status"],
        "created_at": item["created_at"],
    }


def active_ranges(items: Sequence[Mapping[str, Any]]) -> list[tuple[date, date]]:
    return [
        (date.fromisoformat(i["start"]), date.fromisoformat(i["end"]))
        for i in items
        if i["status"] in ACTIVE_STATUSES
    ]


def failed_conditions(exc: ClientError) -> list[bool]:
    """For a cancelled transaction: which items' conditions failed, in order.

    Re-raises anything that is not a cancelled transaction.
    """
    if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        raise exc
    reasons = exc.response.get("CancellationReasons") or []
    return [r.get("Code") == "ConditionalCheckFailed" for r in reasons]


def is_conflict(exc: ClientError) -> bool:
    """True when DynamoDB cancelled the write because another transaction held the same items.

    Nothing was written and no condition was checked: the write may be retried as it is.
    """
    error = exc.response.get("Error", {})
    if error.get("Code") == "TransactionConflictException":
        return True
    if error.get("Code") != "TransactionCanceledException":
        return False
    codes = {r.get("Code") for r in exc.response.get("CancellationReasons") or []}
    return "TransactionConflict" in codes and "ConditionalCheckFailed" not in codes


def retry_on_conflict[T](tool: str, tenant_id: str, step: Callable[[], T]) -> T:
    """Run a whole read-then-write step again when its transaction loses a conflict.

    The step re-reads the request first, so a request the other side settled gets the usual
    "no longer pending" refusal and a still-pending one tries the transaction again. A cancelled
    transaction wrote nothing, so the retry cannot double-consume a confirmation or audit twice.
    After the last attempt the conflict is raised.
    """
    for attempt in range(1, CONFLICT_ATTEMPTS + 1):
        try:
            return step()
        except ClientError as exc:
            if not is_conflict(exc) or attempt == CONFLICT_ATTEMPTS:
                raise
            log_event("tool_conflict_retry", tool=tool, tenant_id=tenant_id, attempt=attempt)
            wait = random.uniform(CONFLICT_BACKOFF, 2 * CONFLICT_BACKOFF) * 2 ** (attempt - 1)
            sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def sleep(seconds: float) -> None:
    """Patchable in tests."""
    time.sleep(seconds)


def peer_ids(table: Any, identity: Identity, manager_id: str | None) -> list[str]:
    """The caller's peers: same manager, not the caller, not the manager."""
    if manager_id is None:
        return []
    page = {
        "KeyConditionExpression": Key("PK").eq(tenant_pk(identity)) & Key("SK").begins_with("EMP#"),
        "ConsistentRead": True,
    }
    employees: list[dict[str, Any]] = []
    while True:
        result = table.query(**page)
        employees.extend(result["Items"])
        if "LastEvaluatedKey" not in result:
            break
        page["ExclusiveStartKey"] = result["LastEvaluatedKey"]
    return [
        str(e["SK"]).removeprefix("EMP#")
        for e in employees
        if e.get("manager_id") == manager_id and e["SK"] != f"EMP#{identity.employee_id}"
    ]
