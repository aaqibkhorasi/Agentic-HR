"""Inbox API: the web inbox's two routes, behind the HTTP API's JWT authorizer.

GET /inbox lists the caller's pending approvals and POST /inbox/{request_id}/decision
approves or rejects one. Both call the same functions as the agent tools, so role
checks, idempotency, the workflow resume and the one audit record per call are
unchanged. A decision here is a direct human click, so it does not need the
confirmation token the agent's decide tool asks for. Identity comes only from the claims
the authorizer verified, never from the body, the query or the path (the path only names
the request). Web calls have no agent session id.

Status codes: 200 with the tool's JSON (its own status is in the body), 403 for
NOT_ALLOWED, 400 for a malformed body, 404 for an unknown route.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from auth.pre_token import Identity, InvalidIdentityError
from tools.decide_request.handler import decide
from tools.list_pending_approvals.handler import list_and_audit
from tools.shared.errors import ERROR_REPLY, guarded
from tools.shared.identity import identity_from_claims
from tools.shared.logs import elapsed_ms, log_event
from tools.shared.tenant_data import tenant_table

_DECISION_PATH: Final = re.compile(r"/inbox/([^/]+)/decision")


def _response(status: int, body: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def _claims(event: Mapping[str, Any]) -> Mapping[str, Any]:
    authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
    claims = (authorizer.get("jwt") or {}).get("claims")
    return claims if isinstance(claims, Mapping) else {}


def _tool_response(result: dict[str, Any]) -> dict[str, Any]:
    return _response(403 if result.get("status") == "NOT_ALLOWED" else 200, result)


def _body(event: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = event.get("body")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _route(identity: Identity, event: Mapping[str, Any], table: Any) -> dict[str, Any]:
    http = (event.get("requestContext") or {}).get("http") or {}
    method = str(http.get("method", "")).upper()
    path = str(event.get("rawPath", "")).rstrip("/") or "/"
    now = datetime.now(UTC)
    if method == "GET" and path == "/inbox":
        return _tool_response(list_and_audit(identity, table, now, None))
    match = _DECISION_PATH.fullmatch(path)
    if method == "POST" and match:
        body = _body(event)
        if body is None:
            return _response(400, {"status": "BAD_REQUEST", "message": "Send a JSON object."})
        args = {
            "request_id": (event.get("pathParameters") or {}).get("request_id", match.group(1)),
            "decision": body.get("decision"),
            "reason": body.get("reason"),
        }
        return _tool_response(decide(identity, args, table, now, None, require_confirmation=False))
    return _response(404, {"status": "NOT_FOUND", "message": "Unknown route."})


def _error_code(exc: Exception) -> str:
    """The AWS error code of a failed call (never its message), else the exception type."""
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        code = (response.get("Error") or {}).get("Code")
        if isinstance(code, str):
            return code
    return type(exc).__name__


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    try:
        claims = _claims(event)
        # The authorizer also accepts ID tokens; only access tokens are API credentials.
        if claims.get("token_use") != "access":
            raise InvalidIdentityError("token is not an access token")
        identity = identity_from_claims(claims)
    except InvalidIdentityError:
        log_event("inbox_call", status=403, reason="identity")
        return _response(403, {"status": "NOT_ALLOWED", "message": "Your sign-in is not valid."})
    try:
        response = guarded(
            identity,
            "inbox_api",
            None,
            started,
            lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="inbox_api"),
            lambda table: _route(identity, event, table),
        )
        if "statusCode" not in response:
            # An AWS failure already logged and audited by guarded.
            return _response(500, ERROR_REPLY)
    except Exception as exc:
        log_event(
            "inbox_error",
            tenant_id=identity.tenant_id,
            error=_error_code(exc),
            latency_ms=elapsed_ms(started),
        )
        return _response(500, {"status": "ERROR", "message": "Something went wrong."})
    log_event(
        "inbox_call",
        tenant_id=identity.tenant_id,
        status=response["statusCode"],
        latency_ms=elapsed_ms(started),
    )
    return response
