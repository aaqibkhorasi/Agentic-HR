"""One place for what a tool does when its AWS calls fail.

A denied or failed call (for example the tenant session policy refusing a key,
or STS refusing the role) must leave a trace and must not leak details. The
tool logs one structured `tool_error` line with the tenant, the tool and the
AWS error code, writes an audit record with outcome ERROR when the table is
reachable, and returns a generic reply. The error message is never logged or
returned: it can hold account ids, role ARNs and request details.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError

from auth.pre_token import Identity, InvalidIdentityError
from tools.shared.audit import put_audit
from tools.shared.logs import elapsed_ms, log_event

ERROR_REPLY: Final = {
    "status": "ERROR",
    "message": "Something went wrong. Please try again or contact HR.",
}

HANDLED: Final = (ClientError, BotoCoreError, InvalidIdentityError)


def error_code(exc: BaseException) -> str:
    """The AWS error code of a failed call, never its message; else the exception type."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code")
        if isinstance(code, str) and code:
            return code
    return type(exc).__name__


def guarded(
    identity: Identity,
    tool: str,
    session_id: str | None,
    started: float,
    make_table: Callable[[], Any],
    body: Callable[[Any], dict[str, Any]],
) -> dict[str, Any]:
    """Run `body(table)`; on an AWS or tenant-data failure, log, audit and reply generically."""
    table: Any = None
    try:
        table = make_table()
        return body(table)
    except HANDLED as exc:
        code = error_code(exc)
        log_event(
            "tool_error",
            tool=tool,
            tenant_id=identity.tenant_id,
            error_code=code,
            latency_ms=elapsed_ms(started),
        )
        if table is not None:
            _audit_error(table, identity, tool, code, session_id)
        return dict(ERROR_REPLY)


def _audit_error(
    table: Any, identity: Identity, tool: str, code: str, session_id: str | None
) -> None:
    result: Mapping[str, Any] = {"status": "ERROR", "outcome": "ERROR", "error_code": code}
    try:
        put_audit(table, identity, tool, {}, result, datetime.now(UTC), session_id)
    except HANDLED as exc:
        log_event(
            "audit_failed", tool=tool, tenant_id=identity.tenant_id, error_code=error_code(exc)
        )
