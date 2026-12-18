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

import boto3

from auth.pre_token import Identity
from tools.shared.audit import put_audit
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import own_requests, request_view

TOOL: Final = "get_my_requests"
MAX_REQUESTS: Final = 50


def my_requests(identity: Identity, table: Any) -> dict[str, Any]:
    items = sorted(own_requests(table, identity), key=lambda i: str(i["SK"]), reverse=True)
    if not items:
        return {"requests": [], "message": "You have no requests."}
    result: dict[str, Any] = {"requests": [request_view(i) for i in items[:MAX_REQUESTS]]}
    if len(items) > MAX_REQUESTS:
        result["message"] = f"You have {len(items)} requests; showing the newest {MAX_REQUESTS}."
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    result = my_requests(identity, table)
    put_audit(
        table,
        identity,
        TOOL,
        {},
        {"status": "OK", "count": len(result["requests"])},
        datetime.now(UTC),
        session_id_from_context(context),
    )
    log_event(
        "tool_call",
        tool=tool_name(context) or TOOL,
        tenant_id=identity.tenant_id,
        found=len(result["requests"]),
        latency_ms=elapsed_ms(started),
    )
    return result
