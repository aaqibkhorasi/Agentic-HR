"""Gateway request interceptor: identity headers always come from the token."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.tool_helpers import SOFIA_CLAIMS, SOFIA_HEADERS, bearer
from tools.interceptor.handler import handler

CALL = {
    "jsonrpc": "2.0",
    "id": 7,
    "method": "tools/call",
    "params": {"name": "pto___get_pto_balance", "arguments": {}},
}


@pytest.fixture(autouse=True)
def _client_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIENT_ID", "web-client")


def event(headers: dict[str, str] | None, body: Any = CALL) -> dict[str, Any]:
    request: dict[str, Any] = {"path": "/mcp", "httpMethod": "POST", "body": body}
    if headers is not None:
        request["headers"] = headers
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {"rawGatewayRequest": {"body": "<raw>"}, "gatewayRequest": request},
    }


def passed(result: dict[str, Any]) -> dict[str, Any]:
    assert result["interceptorOutputVersion"] == "1.0"
    assert "transformedGatewayResponse" not in result["mcp"]
    request: dict[str, Any] = result["mcp"]["transformedGatewayRequest"]
    return request


def denied(result: dict[str, Any]) -> dict[str, Any]:
    assert result["interceptorOutputVersion"] == "1.0"
    response: dict[str, Any] = result["mcp"]["transformedGatewayResponse"]
    assert response["statusCode"] == 403
    return response


def test_sets_identity_headers_from_the_token() -> None:
    result = handler(event({"Authorization": bearer(SOFIA_CLAIMS)}), None)

    request = passed(result)
    assert request["headers"] == SOFIA_HEADERS
    assert request["body"] == CALL


def test_overwrites_forged_identity_headers() -> None:
    forged = {
        "Authorization": bearer(SOFIA_CLAIMS),
        "x-tenant-id": "globex",
        "X-Employee-Id": "e005",
        "x-role": "hr",
    }

    request = passed(handler(event(forged), None))

    assert request["headers"] == SOFIA_HEADERS


@pytest.mark.parametrize("method", ["initialize", "tools/list", "notifications/initialized"])
def test_other_mcp_methods_also_get_identity(method: str) -> None:
    body = {"jsonrpc": "2.0", "method": method}

    request = passed(handler(event({"authorization": bearer(SOFIA_CLAIMS)}, body), None))

    assert request["headers"] == SOFIA_HEADERS
    assert request["body"] == body


@pytest.mark.parametrize(
    "headers",
    [
        None,
        {},
        {"Authorization": "Basic abc"},
        {"Authorization": bearer({**SOFIA_CLAIMS, "token_use": "id"})},
        {"Authorization": bearer({**SOFIA_CLAIMS, "client_id": "other-client"})},
        {"Authorization": bearer({**SOFIA_CLAIMS, "tenant_id": "acme#EMP#e005"})},
        {"Authorization": bearer({**SOFIA_CLAIMS, "role": "admin"})},
        {"Authorization": bearer({k: v for k, v in SOFIA_CLAIMS.items() if k != "employee_id"})},
    ],
)
def test_denies_without_a_valid_identity(headers: dict[str, str] | None) -> None:
    response = denied(handler(event(headers), None))

    assert response["body"] == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": -32002, "message": "Access denied"},
    }


def test_denial_never_echoes_the_token(caplog: pytest.LogCaptureFixture) -> None:
    token = bearer({**SOFIA_CLAIMS, "token_use": "id"})

    with caplog.at_level("INFO"):
        handler(event({"Authorization": token}), None)

    assert token.split(".")[1] not in caplog.text
    assert "interceptor_denied" in caplog.text


def test_missing_client_id_setting_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIENT_ID")

    with pytest.raises(KeyError):
        handler(event({"Authorization": bearer(SOFIA_CLAIMS)}), None)
