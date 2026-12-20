"""AgentCore Gateway REQUEST interceptor: put the caller's identity on every call.

The gateway has already verified the bearer token (signature, issuer, client
id) before calling this Lambda. Here we:

1. read the token's claims and check them with the sign-in rules,
2. always set x-tenant-id, x-employee-id and x-role from those claims. The
   gateway gives headers from this function precedence over headers the
   caller sent, so forged identity headers never reach a tool,
3. set x-session-id only if the caller's value has the expected shape (a
   correlation id for audit records, never identity). An invalid value is not
   re-set here, and the tools check the format again before using it,
4. refuse a body that is not a single JSON-RPC object (such as a batch) and, for `tools/call`,
   a tool the caller's role cannot use, one not in the role table, or one named under the
   wrong gateway target, with the same 403; other methods are not filtered,
5. pass the MCP body through unchanged.

Anything wrong with the identity is denied with 403 before any tool runs.
The CLIENT_ID setting is required: without it the function raises and the
gateway fails the call.
"""

from __future__ import annotations

import os
import time
from typing import Any, Final

from auth.pre_token import InvalidIdentityError
from tools.shared.identity import (
    SESSION_HEADER,
    bearer_claims,
    header,
    identity_from_claims,
    identity_headers,
    valid_session_id,
)
from tools.shared.logs import elapsed_ms, log_event
from tools.shared.roles import TOOL_ROLES, gateway_tool

_VERSION: Final = "1.0"
_MAX_LOGGED_NAME: Final = 64


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    started = time.monotonic()
    client_id = os.environ["CLIENT_ID"]
    request = (event.get("mcp") or {}).get("gatewayRequest") or {}
    body = request.get("body")
    method = body.get("method") if isinstance(body, dict) else None

    try:
        claims = bearer_claims(header(request.get("headers") or {}, "Authorization"))
        if claims.get("token_use") != "access":
            raise InvalidIdentityError("token is not an access token")
        if claims.get("client_id") != client_id:
            raise InvalidIdentityError("token is for another client")
        identity = identity_from_claims(claims)
    except InvalidIdentityError as exc:
        log_event(
            "interceptor_denied", reason=str(exc), method=method, latency_ms=elapsed_ms(started)
        )
        return _deny(body)

    denial = _role_denial(body, method, identity.role)
    if denial:
        log_event(
            "interceptor_denied",
            reason=denial[0],
            tool=denial[1],
            role=identity.role,
            method=method,
            latency_ms=elapsed_ms(started),
        )
        return _deny(body)

    log_event(
        "interceptor_allowed",
        tenant_id=identity.tenant_id,
        role=identity.role,
        method=method,
        latency_ms=elapsed_ms(started),
    )
    headers = identity_headers(identity)
    session_id = valid_session_id(header(request.get("headers") or {}, SESSION_HEADER))
    if session_id:
        headers[SESSION_HEADER] = session_id
    return {
        "interceptorOutputVersion": _VERSION,
        "mcp": {"transformedGatewayRequest": {"headers": headers, "body": body}},
    }


def _role_denial(body: Any, method: Any, role: str) -> tuple[str, str | None] | None:
    """(reason, tool) when the call must be refused, else None. Fails closed."""
    if not isinstance(body, dict):
        return ("malformed_body", None)  # a batch or junk: no valid single request is not a dict
    if method != "tools/call":
        return None
    params = body.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    if not isinstance(name, str):
        return ("unknown_tool", None)
    tool = gateway_tool(name)
    if tool is None:
        return ("unknown_tool", name[:_MAX_LOGGED_NAME])
    if role not in TOOL_ROLES[tool]:
        return ("role", tool)
    return None


def _deny(body: Any) -> dict[str, Any]:
    request_id = body.get("id") if isinstance(body, dict) else None
    return {
        "interceptorOutputVersion": _VERSION,
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 403,
                "body": {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32002, "message": "Access denied"},
                },
            }
        },
    }
