"""list_pending_approvals tool: requests waiting for the caller's decision.

Takes no arguments. Only managers and HR may call it. The queue is the caller's own
(GSI1 partition of their employee id, taken from the identity headers only), oldest
first. The note is included because the employee wrote it for the approver.
The stored manager briefing is returned as display lines only. The task token and
execution id of the approval workflow are never returned.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import Any, Final

from auth.pre_token import Identity
from rules.briefing import stored_lines
from tools.shared.audit import put_audit
from tools.shared.errors import guarded
from tools.shared.hours import hours
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import PENDING, own_requests, pending_for_approver, tenant_pk
from tools.shared.roles import APPROVER_ROLES, not_allowed
from tools.shared.tenant_data import tenant_table

TOOL: Final = "list_pending_approvals"
MAX_PENDING: Final = 50
MAX_LINES: Final = 12
MAX_LINE_CHARS: Final = 300
OWN_PENDING_NOTE: Final = (
    "Your own pending requests are not in this list: no one can approve or reject their own "
    "request. Each one waits for your approver."
)


def _employee_name(table: Any, identity: Identity, employee_id: str, cache: dict[str, str]) -> str:
    if employee_id not in cache:
        item = table.get_item(
            Key={"PK": tenant_pk(identity), "SK": f"EMP#{employee_id}"}, ConsistentRead=True
        ).get("Item")
        cache[employee_id] = str(item["name"]) if item else employee_id
    return cache[employee_id]


def _employee_id(item: dict[str, Any]) -> str:
    """The employee of a request item, from its partition key (TENANT#t#EMP#e)."""
    return str(item["PK"]).rsplit("#EMP#", 1)[1]


def _briefing_view(item: dict[str, Any]) -> dict[str, Any]:
    """Display lines of the stored briefing; never raises, never returns the raw map."""
    stored = item.get("briefing")
    protected = isinstance(stored, dict) and stored.get("summary_status") == "protected"
    try:
        lines = stored_lines(stored) if stored is not None else []
    except Exception:
        lines = []
    lines = [line[:MAX_LINE_CHARS] for line in lines if isinstance(line, str)][:MAX_LINES]
    return {"briefing_lines": lines, "briefing_protected": protected}


def list_pending(identity: Identity, table: Any) -> dict[str, Any]:
    if identity.role not in APPROVER_ROLES:
        return not_allowed()
    items = pending_for_approver(table, identity)
    # Said in the result so a request to approve one's own request gets the reason, not just
    # an empty queue. Count only: the caller's own requests are listed by get_my_requests.
    own = sum(1 for i in own_requests(table, identity) if i.get("status") == PENDING)
    note = {"own_pending": own, "own_pending_note": OWN_PENDING_NOTE} if own else {}
    if not items:
        return {"requests": [], "message": "Nothing is waiting for your approval.", **note}
    names: dict[str, str] = {}
    requests = [
        {
            "request_id": i["request_id"],
            "employee": _employee_name(table, identity, _employee_id(i), names),
            "leave_type": i["leave_type"],
            "start": i["start"],
            "end": i["end"],
            "hours": hours(int(i["hours"])),
            "note": i.get("note", ""),
            "created_at": i["created_at"],
            "escalated": "escalated_at" in i,
            **_briefing_view(i),
        }
        for i in items[:MAX_PENDING]
    ]
    result: dict[str, Any] = {"requests": requests, **note}
    if len(items) > MAX_PENDING:
        result["message"] = f"{len(items)} requests are waiting; showing the oldest {MAX_PENDING}."
    return result


def list_and_audit(
    identity: Identity, table: Any, now: datetime, session_id: str | None
) -> dict[str, Any]:
    """The queue plus the one audit record of this call (shared by the tool and the inbox API)."""
    result = list_pending(identity, table)
    queued = result.get("requests", [])
    put_audit(
        table,
        identity,
        TOOL,
        {},
        {
            "status": result.get("status", "OK"),
            "count": len(queued),
            "request_ids": [r["request_id"] for r in queued],
        },
        now,
        session_id,
    )
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = list_and_audit(identity, table, datetime.now(UTC), session_id)
        log_event(
            "tool_call",
            tool=tool_name(context) or TOOL,
            tenant_id=identity.tenant_id,
            found=len(result.get("requests", [])),
            latency_ms=elapsed_ms(started),
        )
        return result

    return guarded(
        identity,
        TOOL,
        session_id,
        started,
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="list_pending_approvals"),
        run,
    )
