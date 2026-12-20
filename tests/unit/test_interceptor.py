"""Gateway request interceptor: identity headers always come from the token."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.tool_helpers import SOFIA_CLAIMS, SOFIA_HEADERS, bearer
from tools.interceptor.handler import handler
from tools.shared.roles import TOOL_ROLES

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


@pytest.mark.parametrize("name", ["x-session-id", "X-Session-Id"])
def test_keeps_a_valid_session_id(name: str) -> None:
    request = passed(
        handler(event({"Authorization": bearer(SOFIA_CLAIMS), name: "sess-0123456789:a.b_c"}), None)
    )

    assert request["headers"] == {**SOFIA_HEADERS, "x-session-id": "sess-0123456789:a.b_c"}


@pytest.mark.parametrize(
    "value", ["", "has space", "semi;colon", "eé", "x" * 129, "a/b", "line\nbreak", 7, None]
)
def test_drops_an_invalid_session_id(value: Any) -> None:
    request = passed(
        handler(event({"Authorization": bearer(SOFIA_CLAIMS), "x-session-id": value}), None)
    )

    assert request["headers"] == SOFIA_HEADERS


def test_a_session_id_never_changes_identity() -> None:
    request = passed(
        handler(event({"Authorization": bearer(SOFIA_CLAIMS), "x-session-id": "e005"}), None)
    )

    assert request["headers"]["x-employee-id"] == "e004"
    assert request["headers"]["x-role"] == "manager"


def test_a_session_id_does_not_rescue_a_bad_token() -> None:
    denied(handler(event({"Authorization": "Basic abc", "x-session-id": "sess-1"}), None))


def call_of(name: Any, request_id: Any = 9) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name}}


def claims_for(role: str) -> dict[str, Any]:
    return {**SOFIA_CLAIMS, "role": role}


# Written out on purpose: a wrong entry in TOOL_ROLES must fail here.
ALL = ("employee", "manager", "hr")
APPROVERS = ("manager", "hr")
MATRIX = [
    ("policy", "search_policy", ALL),
    ("pto", "get_pto_balance", ALL),
    ("submit", "submit_pto_request", ALL),
    ("cancel", "cancel_pto_request", ALL),
    ("escalate", "escalate_to_hr", ALL),
    ("requests", "get_my_requests", ALL),
    ("dates", "find_candidate_dates", ALL),
    ("approvals", "list_pending_approvals", APPROVERS),
    ("decide", "decide_request", APPROVERS),
    ("calendar", "get_team_calendar", APPROVERS),
]


@pytest.mark.parametrize(("target", "tool", "allowed"), MATRIX)
def test_each_role_against_each_tool(target: str, tool: str, allowed: tuple[str, ...]) -> None:
    name = f"{target}___{tool}"
    for role in ("employee", "manager", "hr"):
        result = handler(
            event({"Authorization": bearer(claims_for(role))}, call_of(name, request_id=11)), None
        )
        if role in allowed:
            request = passed(result)
            assert request["headers"]["x-role"] == role
            assert request["body"]["params"]["name"] == name
        else:
            assert denied(result)["body"] == {
                "jsonrpc": "2.0",
                "id": 11,
                "error": {"code": -32002, "message": "Access denied"},
            }


def test_the_matrix_covers_every_tool_in_the_role_table() -> None:
    assert {tool for _, tool, _ in MATRIX} == set(TOOL_ROLES)


@pytest.mark.parametrize(
    "name",
    [
        "decide___get_pto_balance",  # wrong target for the tool
        "pto___decide_request",
        "nosuch___get_pto_balance",  # unknown target
        "get_pto_balance",  # no prefix: the gateway never lists such a name
        "decide_request",
        "___get_pto_balance",
        "pto___",
        "pto___get_pto_balance___x",
        "PTO___get_pto_balance",
    ],
)
def test_a_name_under_the_wrong_or_missing_target_is_denied(name: str) -> None:
    result = handler(event({"Authorization": bearer(claims_for("manager"))}, call_of(name)), None)

    assert denied(result)["body"]["id"] == 9


@pytest.mark.parametrize(
    "body",
    [
        [call_of("decide___decide_request", request_id=4)],
        [call_of("pto___get_pto_balance", request_id=4)],
        [],
        "tools/call",
        None,
        7,
    ],
)
def test_a_body_that_is_not_one_request_is_denied(body: Any) -> None:
    result = handler(event({"Authorization": bearer(claims_for("manager"))}, body), None)

    assert denied(result)["body"] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32002, "message": "Access denied"},
    }


def test_a_long_unknown_tool_name_is_cut_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        handler(event({"Authorization": bearer(SOFIA_CLAIMS)}, call_of("pto___" + "x" * 500)), None)

    assert "x" * 64 not in caplog.text


def test_unknown_tool_is_denied(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        result = handler(
            event({"Authorization": bearer(SOFIA_CLAIMS)}, call_of("pto___delete_everything")),
            None,
        )

    assert denied(result)["body"]["id"] == 9
    assert "unknown_tool" in caplog.text
    assert "delete_everything" in caplog.text


@pytest.mark.parametrize("params", [None, {}, {"name": None}, {"name": 5}, {"name": ["a"]}, "x"])
def test_missing_or_non_string_tool_name_is_denied(params: Any) -> None:
    body = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params}

    result = handler(event({"Authorization": bearer(SOFIA_CLAIMS)}, body), None)

    assert denied(result)["body"]["id"] == 3


def test_denied_by_role_logs_the_tool_and_role_but_not_arguments(
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = call_of("pto___decide_request")
    body["params"]["arguments"] = {"request_id": "secret-arg"}

    with caplog.at_level("INFO"):
        result = handler(event({"Authorization": bearer(claims_for("employee"))}, body), None)

    denied(result)
    assert "interceptor_denied" in caplog.text
    assert '"role"' in caplog.text and "decide_request" in caplog.text
    assert "secret-arg" not in caplog.text


@pytest.mark.parametrize("method", ["tools/list", "initialize", "ping"])
def test_other_methods_are_not_filtered(method: str) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": method}

    request = passed(handler(event({"Authorization": bearer(claims_for("employee"))}, body), None))

    assert request["body"] == body


def test_the_agent_still_imports_the_shared_role_table() -> None:
    from agent.tools_by_role import TOOL_ROLES as agent_roles
    from agent.tools_by_role import base_name

    assert agent_roles is TOOL_ROLES
    assert base_name("a___b") == "b"
