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
4. for `tools/call`, refuse a tool the caller's role cannot use (or one not in the role
   table), with the same 403; other methods are not filtered,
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
from tools.shared.roles import TOOL_ROLES, base_name

_VERSION: Final = "1.0"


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

    if method == "tools/call":
        params = body.get("params") if isinstance(body, dict) else None
        name = params.get("name") if isinstance(params, dict) else None
        tool = base_name(name) if isinstance(name, str) else None
        allowed = TOOL_ROLES.get(tool) if tool is not None else None
        if allowed is None or identity.role not in allowed:
            log_event(
                "interceptor_denied",
                reason="unknown_tool" if allowed is None else "role",
                tool=tool,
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
