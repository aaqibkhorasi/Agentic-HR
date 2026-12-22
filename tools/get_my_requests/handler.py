"""get_my_requests tool: the caller's own time off requests and their status.

Takes no arguments. Whose requests it returns comes only from the identity
headers the gateway interceptor set. Notes are left out: the answer does not
need them, and the model sees as little personal data as possible.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import Any, Final

from auth.pre_token import Identity
from tools.shared.audit import put_audit
from tools.shared.errors import guarded
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import ACTIVE_STATUSES, own_requests, request_view
from tools.shared.roles import APPROVER_ROLES
from tools.shared.tenant_data import tenant_table

TOOL: Final = "get_my_requests"
MAX_REQUESTS: Final = 50
# Said in the result so an employee who asks for their team's pending approvals gets the
# reason, not "nothing is pending on your team" from their own list.
OWN_ONLY_NOTE: Final = (
    "These are only your own requests. Requests waiting for approval on a team are shown "
    "only to managers and HR."
)


def _by_start(item: dict[str, Any]) -> tuple[str, str]:
    return str(item["start"]), str(item["SK"])


def my_requests(identity: Identity, table: Any) -> dict[str, Any]:
    """The caller's requests; for a role that cannot approve, with OWN_ONLY_NOTE."""
    result = _listed(identity, table)
    if identity.role not in APPROVER_ROLES:
        result["scope_note"] = OWN_ONLY_NOTE
    return result


def _listed(identity: Identity, table: Any) -> dict[str, Any]:
    """Active requests (pending, approved) always come first, soonest start first.

    The rest of the MAX_REQUESTS slots go to the other requests with the latest start
    dates. The message says what was left out.
    """
    items = own_requests(table, identity)
    if not items:
        return {"requests": [], "message": "You have no requests."}
    active = sorted((i for i in items if i["status"] in ACTIVE_STATUSES), key=_by_start)
    closed = sorted((i for i in items if i["status"] not in ACTIVE_STATUSES), key=_by_start)
    closed.reverse()
    if len(active) > MAX_REQUESTS:
        shown = active[:MAX_REQUESTS]
        message = (
            f"You have {len(active)} active requests; showing the {MAX_REQUESTS} that start "
            "soonest."
        )
        if closed:
            message += f" None of your {len(closed)} past or closed requests are shown."
        return {"requests": [request_view(i) for i in shown], "message": message}
    room = MAX_REQUESTS - len(active)
    shown = active + closed[:room]
    result: dict[str, Any] = {"requests": [request_view(i) for i in shown]}
    if len(closed) > room:
        result["message"] = (
            f"Showing all {len(active)} active requests and the {room} with the latest start "
            f"dates of {len(closed)} past or closed requests."
        )
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = my_requests(identity, table)
        put_audit(
            table,
            identity,
            TOOL,
            {},
            {"status": "OK", "count": len(result["requests"])},
            datetime.now(UTC),
            session_id,
        )
        log_event(
            "tool_call",
            tool=tool_name(context) or TOOL,
            tenant_id=identity.tenant_id,
            found=len(result["requests"]),
            latency_ms=elapsed_ms(started),
        )
        return result

    return guarded(
        identity,
        TOOL,
        session_id,
        started,
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="get_my_requests"),
        run,
    )
