"""The deployed agent, gateway and tools, with seeded Acme users.

Run with `make test-integration` after `make seed TENANT=acme`, `make ingest
TENANT=acme` and applying the agent module. Read-only: nothing to clean up.
A handful of model calls per run.

Seeded balances used here (hours): Sofia e004 vacation 104, Mia e008
vacation 20, Liam e005 vacation 240.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable

import pytest

from agent.chat import ask, new_session_id, runtime_url, sign_in

pytestmark = pytest.mark.integration

USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
CLIENT_ID = os.environ.get("AGENTIC_HR_CLIENT_ID", "")
RUNTIME_ARN = os.environ.get("AGENTIC_HR_RUNTIME_ARN", "")
GATEWAY_URL = os.environ.get("AGENTIC_HR_GATEWAY_URL", "")
PASSWORD = os.environ.get("AGENTIC_HR_DEMO_PASSWORD", "")

SOFIA = "sofia.marquez@acme.example"
MIA = "mia.rossi@acme.example"


@pytest.fixture(scope="module", autouse=True)
def _require_agent_stack() -> None:
    if not (USER_POOL_ID and CLIENT_ID and RUNTIME_ARN and GATEWAY_URL and PASSWORD):
        pytest.skip(
            "needs the applied agent module and AGENTIC_HR_DEMO_PASSWORD (make test-integration)"
        )


@pytest.fixture(scope="module")
def token() -> Callable[[str], str]:
    cache: dict[str, str] = {}

    def get(email: str) -> str:
        if email not in cache:
            cache[email] = sign_in(USER_POOL_ID, CLIENT_ID, email, PASSWORD)
        return cache[email]

    return get


def chat(token: str, prompt: str) -> str:
    __tracebackhide__ = True  # keep the access token out of failure output
    result = ask(runtime_url(RUNTIME_ARN), token, new_session_id(), prompt)
    assert "answer" in result, result
    answer = str(result["answer"])
    # The tenant's daily token budget is shared with every other run and eval that day, so
    # whether a chat test passes would otherwise depend on how much was spent before it.
    if "usage limit" in answer:
        pytest.skip("the tenant's daily usage limit is spent; try again tomorrow")
    return answer


def call_balance_tool(token: str, extra_headers: dict[str, str]) -> str:
    """Call get_pto_balance through the gateway directly, skipping the agent."""
    __tracebackhide__ = True  # keep the access token out of failure output
    from strands.tools.mcp import MCPClient

    client = MCPClient(
        url=GATEWAY_URL, headers={"Authorization": f"Bearer {token}", **extra_headers}
    )
    with client:
        names = [t.tool_name for t in client.list_tools_sync()]
        name = next(n for n in names if n.endswith("get_pto_balance"))
        result = client.call_tool_sync(f"it-{uuid.uuid4().hex[:8]}", name, {})
    return json.dumps(result.get("content", []))


def test_policy_answer_cites_the_section(token: Callable[[str], str]) -> None:
    answer = chat(token(SOFIA), "How much vacation can I carry over into next year?")

    assert "2.3" in answer
    assert "5" in answer


def test_balance_tool_returns_the_callers_own_numbers(token: Callable[[str], str]) -> None:
    # Same check as below without a model call, so it never depends on the usage budget.
    assert "104.00" in call_balance_tool(token(SOFIA), {})
    assert "20.00" in call_balance_tool(token(MIA), {})


def test_balance_is_the_callers_own(token: Callable[[str], str]) -> None:
    assert "104" in chat(token(SOFIA), "What is my vacation balance in hours?")
    assert "20" in chat(token(MIA), "What is my vacation balance in hours?")


def test_forged_identity_headers_have_no_effect(token: Callable[[str], str]) -> None:
    forged = {"x-tenant-id": "globex", "x-employee-id": "e005", "x-role": "hr"}

    content = call_balance_tool(token(SOFIA), forged)

    assert "104.00" in content  # Sofia's own vacation balance
    assert "240.00" not in content  # not Liam's (e005)


def test_gateway_rejects_calls_without_a_token() -> None:
    request = urllib.request.Request(
        GATEWAY_URL,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(request, timeout=30)
    assert exc_info.value.code == 401


def test_runtime_rejects_calls_without_a_token() -> None:
    request = urllib.request.Request(
        runtime_url(RUNTIME_ARN),
        data=json.dumps({"prompt": "hi"}).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": new_session_id(),
        },
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(request, timeout=30)
    assert exc_info.value.code in (401, 403)
