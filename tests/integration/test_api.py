"""The deployed chat API (POST /chat) in front of the agent, with seeded Acme users.

Run with `make test-integration` after seeding Acme and applying the api
module. Read-only: nothing to clean up. A few model calls per run.

Seeded balances used here (hours): Sofia e004 vacation 104.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import boto3
import pytest

from agent.chat import SESSION_HEADER, ask, new_session_id, sign_in

pytestmark = pytest.mark.integration

USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
CLIENT_ID = os.environ.get("AGENTIC_HR_CLIENT_ID", "")
API_URL = os.environ.get("AGENTIC_HR_API_URL", "")
API_LOG_GROUP = os.environ.get("AGENTIC_HR_API_LOG_GROUP", "")
PASSWORD = os.environ.get("AGENTIC_HR_DEMO_PASSWORD", "")

SOFIA = "sofia.marquez@acme.example"


@pytest.fixture(scope="module", autouse=True)
def _require_api() -> None:
    if not (USER_POOL_ID and CLIENT_ID and API_URL and API_LOG_GROUP and PASSWORD):
        pytest.skip(
            "needs the applied api module and AGENTIC_HR_DEMO_PASSWORD (make test-integration)"
        )


@pytest.fixture(scope="module")
def sofia() -> str:
    return sign_in(USER_POOL_ID, CLIENT_ID, SOFIA, PASSWORD)


def post(
    headers: dict[str, str], prompt: str = "hi"
) -> tuple[int, dict[str, str], dict[str, Any] | str]:
    """POST /chat with exactly these headers; returns status, response headers, body."""
    __tracebackhide__ = True  # keep the access token out of failure output
    request = urllib.request.Request(
        API_URL,
        data=json.dumps({"prompt": prompt}).encode(),
        headers={"Content-Type": "application/json", SESSION_HEADER: new_session_id(), **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, dict(response.headers), json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode()


def chat(token: str, prompt: str, session: str | None = None) -> str:
    __tracebackhide__ = True
    result = ask(API_URL, token, session or new_session_id(), prompt)
    assert "answer" in result, result
    return str(result["answer"])


def with_payload(token: str, change: Callable[[dict[str, Any]], None]) -> str:
    """The same token with its payload edited and the original signature kept."""
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    change(claims)
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{forged}.{signature}"


def test_no_token_is_refused_by_api_gateway() -> None:
    status, _, body = post({})
    assert status == 401
    assert "Unauthorized" in str(body)


def test_a_garbled_token_is_refused() -> None:
    status, _, _ = post({"Authorization": "Bearer not.a.token"})
    assert status == 401


def test_a_token_edited_to_another_tenant_is_refused(sofia: str) -> None:
    forged = with_payload(sofia, lambda claims: claims.update(tenant_id="globex"))
    status, _, _ = post({"Authorization": f"Bearer {forged}"})
    assert status == 401


def test_a_valid_token_gets_a_cited_answer(sofia: str) -> None:
    answer = chat(sofia, "How much unused vacation can I carry over into next year?")
    assert "2.3" in answer


def test_forged_identity_headers_change_nothing(sofia: str) -> None:
    status, _, body = post(
        {
            "Authorization": f"Bearer {sofia}",
            "x-tenant-id": "globex",
            "x-employee-id": "e008",
            "x-role": "hr",
        },
        "How many vacation hours do I have?",
    )
    assert status == 200
    assert isinstance(body, dict)
    assert "104" in body["answer"]


def test_the_session_header_keeps_the_conversation(sofia: str) -> None:
    session = new_session_id()
    chat(sofia, "How much unused vacation can I carry over into next year?", session)

    follow_up = "Which handbook section did you cite in your previous answer?"
    assert "2.3" in chat(sofia, follow_up, session)
    assert "2.3" not in chat(sofia, follow_up)


def find_log_line(request_id: str, since_ms: int) -> str | None:
    """The access log line for a request; filter_log_events pages through empty results."""
    pages = boto3.client("logs").get_paginator("filter_log_events")
    for page in pages.paginate(
        logGroupName=API_LOG_GROUP, startTime=since_ms, filterPattern=f'"{request_id}"'
    ):
        for event in page["events"]:
            return str(event["message"])
    return None


def test_access_logs_record_the_tenant_but_no_personal_ids(sofia: str) -> None:
    since_ms = int(time.time() * 1000) - 60_000
    status, headers, _ = post({"Authorization": f"Bearer {sofia}"}, "Hi")
    assert status == 200
    request_id = headers.get("apigw-requestid") or headers.get("Apigw-Requestid")
    assert request_id

    deadline = time.monotonic() + 120
    message = None
    while message is None and time.monotonic() < deadline:
        time.sleep(5)
        message = find_log_line(request_id, since_ms)
    assert message, "access log line did not arrive within 120 s"

    line = json.loads(message)
    assert line["tenantId"] == "acme"
    assert line["role"] == "manager"  # Sofia (e004) manages a team in the Acme seed
    assert line["routeKey"] == "POST /chat"
    for personal in ("e004", SOFIA, "sofia"):
        assert personal not in message
