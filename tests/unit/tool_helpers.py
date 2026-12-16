"""Helpers for tool and interceptor tests: bearer tokens and Lambda contexts."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any

SOFIA_CLAIMS = {
    "token_use": "access",
    "client_id": "web-client",
    "sub": "sub-sofia",
    "tenant_id": "acme",
    "employee_id": "e004",
    "role": "manager",
}


def b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def bearer(claims: dict[str, Any]) -> str:
    return f"Bearer {b64({'alg': 'RS256', 'kid': 'k'})}.{b64(claims)}.c2lnbmF0dXJl"


@dataclass
class ClientContext:
    custom: dict[str, Any] = field(default_factory=dict)


@dataclass
class LambdaContext:
    client_context: ClientContext | None = None


def tool_context(headers: Any, tool: str = "pto___get_pto_balance") -> LambdaContext:
    custom: dict[str, Any] = {"bedrockAgentCoreToolName": tool}
    if headers is not None:
        custom["bedrockAgentCorePropagatedHeaders"] = headers
    return LambdaContext(ClientContext(custom))


SOFIA_HEADERS = {"x-tenant-id": "acme", "x-employee-id": "e004", "x-role": "manager"}
