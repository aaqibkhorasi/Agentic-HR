"""Helpers for integration tests that write through the tools: propose, confirm, act.

A write tool called through the gateway only proposes the action. The employee's Confirm
click is the HTTP route POST /actions/{action_id}/confirm, called here with the signed-in
user's access token. Needs AGENTIC_HR_API_URL (the api module's base URL or its chat URL).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from tests.integration.test_requests import call

API_URL = os.environ.get("AGENTIC_HR_API_URL", "").rstrip("/").removesuffix("/chat")


def confirm_via_api(token: str, action_id: str, api_url: str | None = None) -> tuple[int, Any]:
    """Press Confirm: POST the action id with the user's access token; return status, body."""
    __tracebackhide__ = True  # keep the access token out of failure output
    base = (api_url if api_url is not None else API_URL).rstrip("/").removesuffix("/chat")
    assert base, "set AGENTIC_HR_API_URL to the api module's URL"
    request = urllib.request.Request(  # noqa: S310
        f"{base}/actions/{action_id}/confirm",
        data=b"{}",
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            status, text = response.status, response.read().decode()
    except urllib.error.HTTPError as err:
        status, text = err.code, err.read().decode()
    return status, json.loads(text) if text else {}


def confirm_and_call(token: str, tool: str, args: dict[str, Any], **headers: str) -> dict[str, Any]:
    """Call a write tool through the gateway, confirm what it proposed, and call it again.

    A reply that is not NEEDS_CONFIRMATION (a refusal, or a replayed result) is returned as is.
    """
    __tracebackhide__ = True
    first = call(token, tool, args, **headers)
    if first.get("status") != "NEEDS_CONFIRMATION":
        return first
    status, body = confirm_via_api(token, first["action_id"])
    assert status == 200 and body["action_id"] == first["action_id"], (status, body)
    return call(token, tool, args, **headers)
