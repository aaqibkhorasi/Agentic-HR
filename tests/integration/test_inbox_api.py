"""The web inbox API and the hosted site on the deployed dev stack.

Liam (e005) books time off, his manager Sofia (e004) lists it and rejects it through
GET /inbox and POST /inbox/{id}/decision with her access token, as the web page does.
Liam is refused on the inbox (403) and a call without a token gets 401. The site is
checked over HTTPS for its page, its security headers and its config.json.
Rejecting returns the hours; the teardown restores Liam's balance anyway.
Needs the applied api, web and workflows modules and `make seed TENANT=acme`.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

from tests.integration.test_approval import _require_workflow_stack  # noqa: F401
from tests.integration.test_manager import (
    SOFIA,
    _balance,
    _execution_succeeds,
    _wait_for_token,
    restored_after,
)
from tests.integration.test_requests import (
    LIAM,
    booked,
    three_days_ahead,
    token,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.integration

# The api_url output is the chat route; the inbox routes hang off the same base.
API_URL = os.environ.get("AGENTIC_HR_API_URL", "").rstrip("/").removesuffix("/chat")
SITE_URL = os.environ.get("AGENTIC_HR_SITE_URL", "").rstrip("/")


@pytest.fixture(autouse=True)
def _require_web_stack() -> None:
    if not (API_URL and SITE_URL):
        pytest.skip("needs the applied api and web modules")


def fetch(url: str, *, bearer: str | None = None, body: Any = None) -> tuple[int, Any, Any]:
    """GET (or POST with a JSON body); returns status, headers and the raw text."""
    __tracebackhide__ = True  # keep the access token out of failure output
    headers = {"Accept": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, response.headers, response.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.headers, err.read().decode()


def api(path: str, **kwargs: Any) -> tuple[int, Any]:
    __tracebackhide__ = True
    status, _, text = fetch(f"{API_URL}{path}", **kwargs)
    return status, json.loads(text) if text else {}


def test_sofia_sees_and_rejects_liams_request_through_the_inbox_api(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    liam, sofia = token(LIAM), token(SOFIA)
    start, end = three_days_ahead(18)

    with restored_after(start) as created:
        before = _balance()
        with booked(liam, start, end) as result:
            assert result["status"] == "PENDING", result
            request_id = result["request_id"]
            created.append(request_id)
            _wait_for_token(start, request_id)

            status, inbox = api("/inbox", bearer=sofia)
            assert status == 200, inbox
            assert request_id in [r["request_id"] for r in inbox["requests"]]

            status, decided = api(
                f"/inbox/{request_id}/decision",
                bearer=sofia,
                body={"decision": "REJECT", "reason": "Release week"},
            )
            assert status == 200, decided
            assert decided["status"] == "REJECTED", decided
            assert _balance() == before

            status, inbox = api("/inbox", bearer=sofia)
            assert request_id not in [r["request_id"] for r in inbox["requests"]]

        _execution_succeeds(request_id)


def test_an_employee_without_reports_is_refused_and_no_token_is_unauthorized(
    token: Callable[[str], str],  # noqa: F811
) -> None:
    status, body = api("/inbox", bearer=token(LIAM))
    assert status == 403, body
    assert body["status"] == "NOT_ALLOWED", body

    status, _ = api("/inbox")
    assert status == 401


def test_a_malformed_decision_body_is_a_400(token: Callable[[str], str]) -> None:  # noqa: F811
    status, body = api("/inbox/does-not-matter/decision", bearer=token(SOFIA), body=[])
    assert status == 400, body
    assert body["status"] == "BAD_REQUEST", body


def test_the_site_serves_the_page_with_a_strict_csp() -> None:
    status, headers, text = fetch(f"{SITE_URL}/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    assert "<html" in text.lower()
    csp = headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "script-src 'self';" in csp
    assert "frame-ancestors 'none'" in csp
    assert "max-age=" in headers["Strict-Transport-Security"]


def test_the_site_config_has_the_keys_the_page_needs() -> None:
    status, headers, text = fetch(f"{SITE_URL}/config.json")
    assert status == 200
    config = json.loads(text)
    expected = {"api_url", "cognito_domain", "client_id", "redirect_uri", "logout_uri"}
    assert expected <= set(config), sorted(config)
    assert config["api_url"].rstrip("/") == API_URL
    assert config["redirect_uri"].startswith(SITE_URL)
    assert "client_secret" not in config
