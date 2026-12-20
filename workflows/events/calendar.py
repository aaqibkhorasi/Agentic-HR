"""keep_calendar_entries: an out-of-office entry per approved PTO request.

Triggered by the bus rule for PTOApproved and PTOCancelled. The entry lives in the employee's
partition (PK TENANT#<t>#EMP#<e>, SK CAL#<request_id>), so employee deletion and tenant
offboarding remove it with the rest of the partition.

PTOApproved first checks that the employee item (PK TENANT#<t>, SK EMP#<e>) exists; if not
(for example the employee was deleted while the event was retrying) it logs
calendar_employee_missing and drops the event. It then puts the entry with
attribute_not_exists(PK) and expires_at (end date + 400 days); a repeated event is a no-op.
PTOCancelled deletes it; deleting an absent entry is a no-op. Data access uses the per-tenant
data role for the tenant in the event. An event that fails validation is logged and dropped
(the Lambda returns normally, so it is not retried). AWS errors propagate, so the bus retries
and finally sends the event to the dead-letter queue.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.shared.logs import log_event
from tools.shared.tenant_data import tenant_table, valid_tenant_id

TOOL: Final = "calendar-events"
_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_APPROVED: Final = "PTOApproved"
_CANCELLED: Final = "PTOCancelled"
EXPIRY_DAYS_AFTER_END: Final = 400


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _drop(reason: str) -> dict[str, Any]:
    log_event("calendar_event_dropped", reason=reason)
    return {"status": "dropped", "reason": reason}


def apply(table: Any, event: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Apply one validated event to the table. Tenant validation happens before this."""
    detail = event["detail"]
    tenant_id, employee_id = detail["tenant_id"], detail["employee_id"]
    key = {
        "PK": f"TENANT#{tenant_id}#EMP#{employee_id}",
        "SK": f"CAL#{detail['request_id']}",
    }
    if event["detail-type"] == _CANCELLED:
        table.delete_item(Key=key)
        log_event("calendar_entry_removed", tenant_id=tenant_id)
        return {"status": "removed"}
    employee = table.get_item(Key={"PK": f"TENANT#{tenant_id}", "SK": f"EMP#{employee_id}"})
    if not employee.get("Item"):
        log_event("calendar_employee_missing", tenant_id=tenant_id)
        return {"status": "dropped", "reason": "employee_missing"}
    end = date.fromisoformat(detail["end_date"])
    expires = datetime(end.year, end.month, end.day, tzinfo=UTC) + timedelta(
        days=EXPIRY_DAYS_AFTER_END
    )
    item = {
        **key,
        "request_id": detail["request_id"],
        "leave_type": detail["leave_type"],
        "start_date": detail["start_date"],
        "end_date": detail["end_date"],
        "hours": detail["hours"],
        "out_of_office": True,
        "source_event_id": detail["event_id"],
        "created_at": now.isoformat(),
        "expires_at": int(expires.timestamp()),
    }
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        log_event("calendar_entry_duplicate", tenant_id=tenant_id)
        return {"status": "duplicate"}
    log_event("calendar_entry_created", tenant_id=tenant_id)
    return {"status": "created"}


def _invalid_reason(event: dict[str, Any]) -> str | None:
    if event.get("detail-type") not in (_APPROVED, _CANCELLED):
        return "unknown_detail_type"
    detail = event.get("detail")
    if not isinstance(detail, dict):
        return "missing_detail"
    if not valid_tenant_id(detail.get("tenant_id")):
        return "invalid_tenant_id"
    if not _valid_id(detail.get("employee_id")):
        return "invalid_employee_id"
    if not _valid_id(detail.get("request_id")):
        return "invalid_request_id"
    if event["detail-type"] == _APPROVED:
        hours = detail.get("hours")
        if not isinstance(hours, int) or isinstance(hours, bool):
            return "invalid_hours"
        for name in ("start_date", "end_date"):
            value = detail.get(name)
            if not isinstance(value, str) or not _DATE.fullmatch(value):
                return "invalid_dates"
            try:
                date.fromisoformat(value)
            except ValueError:
                return "invalid_dates"
        if not isinstance(detail.get("leave_type"), str) or not isinstance(
            detail.get("event_id"), str
        ):
            return "invalid_fields"
    return None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    reason = _invalid_reason(event)
    if reason is not None:
        return _drop(reason)
    identity = Identity(event["detail"]["tenant_id"], "workflow", "system")
    table = tenant_table(identity, os.environ["TABLE_NAME"], tool=TOOL)
    return apply(table, event, datetime.now(UTC))
