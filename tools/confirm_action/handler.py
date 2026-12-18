"""Confirm route: POST /actions/{action_id}/confirm, behind the HTTP API's JWT authorizer.

The client calls this after the employee clicks Confirm on an action a write tool proposed.
It flips the caller's PROPOSED confirmation item to CONFIRMED; the tool's next call with the
same values then consumes it. The model has no tool that reaches this route.

Identity comes only from the claims the authorizer verified (the path only names the action
id), and the item key holds the caller's tenant and employee, so another employee's or
tenant's action cannot even be addressed. One conditional update decides everything: the
item must exist, be PROPOSED and not be expired.

Status codes: 200 with {action_id, tool, action}, 400 for a malformed action id, 403 for
an invalid sign-in, 404 with a generic body for anything that cannot be confirmed (unknown,
expired, already confirmed, someone else's), 500 for an AWS failure.
One audit record per call, with summaries only. The confirmation and its audit record are
written in one transaction, so a confirmation is never left without its audit. An unknown
route (the API only forwards the confirm route) is not audited, like the inbox.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from botocore.exceptions import ClientError

from auth.pre_token import Identity, InvalidIdentityError
from tools.shared.audit import audit_item, put_audit
from tools.shared.confirm import CONFIRMED, PROPOSED, confirmation_key
from tools.shared.errors import ERROR_REPLY, guarded
from tools.shared.identity import identity_from_claims
from tools.shared.logs import elapsed_ms, log_event
from tools.shared.requests import new_event_id
from tools.shared.tenant_data import tenant_table

TOOL: Final = "confirm_action"
# The conditional update is the first transaction item; keep it first if items are reordered.
_UPDATE_INDEX: Final = 0
_ACTION_PATH: Final = re.compile(r"/actions/([^/]+)/confirm")
_ACTION_ID: Final = re.compile(r"[0-9a-f]{32}")

_NOT_FOUND: Final = {"status": "NOT_FOUND", "message": "There is nothing to confirm."}
_BAD_REQUEST: Final = {"status": "BAD_REQUEST", "message": "The action id is not valid."}


def _response(status: int, body: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, default=int),
    }


def _claims(event: Mapping[str, Any]) -> Mapping[str, Any]:
    authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
    claims = (authorizer.get("jwt") or {}).get("claims")
    return claims if isinstance(claims, Mapping) else {}


def _audit(
    table: Any, identity: Identity, inputs: Mapping[str, Any], status: str, now: datetime
) -> None:
    put_audit(table, identity, TOOL, inputs, {"status": status, "outcome": status}, now)


def _cancelled_by_condition(exc: ClientError) -> bool:
    """True if the transaction was cancelled because the confirmation condition failed."""
    if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return False
    reasons = exc.response.get("CancellationReasons") or []
    return len(reasons) > _UPDATE_INDEX and reasons[_UPDATE_INDEX].get("Code") == (
        "ConditionalCheckFailed"
    )


def confirm(identity: Identity, action: str, table: Any, now: datetime) -> dict[str, Any]:
    """Flip the caller's own live PROPOSED item to CONFIRMED and audit it, in one transaction."""
    key = confirmation_key(identity, action)
    record = audit_item(
        identity,
        TOOL,
        {"action_id": action},
        {"status": "CONFIRMED", "outcome": "CONFIRMED"},
        now,
        new_event_id(),
    )
    name = table.name
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": name,
                        "Key": key,
                        "UpdateExpression": "SET #status = :confirmed, confirmed_at = :at",
                        "ConditionExpression": (
                            "attribute_exists(PK) AND #status = :proposed AND expires_at > :now"
                        ),
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":confirmed": CONFIRMED,
                            ":proposed": PROPOSED,
                            ":at": now.isoformat(timespec="milliseconds"),
                            ":now": int(now.timestamp()),
                        },
                    }
                },
                {"Put": {"TableName": name, "Item": record}},
            ]
        )
    except ClientError as exc:
        if not _cancelled_by_condition(exc):
            raise
        _audit(table, identity, {"action_id": action}, "NOT_FOUND", now)
        return _response(404, _NOT_FOUND)
    # A transaction cannot return the item. The read only fills the reply; the confirmation
    # is already committed, so if the tool consumed it meanwhile the reply is just the id.
    item = table.get_item(Key=key, ConsistentRead=True).get("Item") or {}
    return _response(
        200, {"action_id": action, "tool": item.get("tool"), "action": item.get("action")}
    )


def _route(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> dict[str, Any]:
    http = (event.get("requestContext") or {}).get("http") or {}
    method = str(http.get("method", "")).upper()
    path = str(event.get("rawPath", "")).rstrip("/") or "/"
    match = _ACTION_PATH.fullmatch(path)
    if method != "POST" or not match:
        return _response(404, {"status": "NOT_FOUND", "message": "Unknown route."})
    action = (event.get("pathParameters") or {}).get("action_id", match.group(1))
    if not isinstance(action, str) or not _ACTION_ID.fullmatch(action):
        _audit(table, identity, {}, "BAD_REQUEST", now)
        return _response(400, _BAD_REQUEST)
    return confirm(identity, action, table, now)


def _now() -> datetime:
    return datetime.now(UTC)


def handler(
    event: dict[str, Any], context: Any, clock: Callable[[], datetime] = _now
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        claims = _claims(event)
        # The authorizer also accepts ID tokens; only access tokens are API credentials.
        if claims.get("token_use") != "access":
            raise InvalidIdentityError("token is not an access token")
        identity = identity_from_claims(claims)
    except InvalidIdentityError:
        log_event("confirm_call", status=403, reason="identity")
        return _response(403, {"status": "NOT_ALLOWED", "message": "Your sign-in is not valid."})
    try:
        response = guarded(
            identity,
            TOOL,
            None,
            started,
            lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool=TOOL),
            lambda table: _route(identity, event, table, clock()),
        )
        if "statusCode" not in response:
            return _response(500, ERROR_REPLY)
    except Exception as exc:
        code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
        log_event(
            "confirm_error",
            tenant_id=identity.tenant_id,
            error=code or type(exc).__name__,
            latency_ms=elapsed_ms(started),
        )
        return _response(500, {"status": "ERROR", "message": "Something went wrong."})
    log_event(
        "confirm_call",
        tenant_id=identity.tenant_id,
        status=response["statusCode"],
        latency_ms=elapsed_ms(started),
    )
    return response
