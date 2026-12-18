"""HR agent entrypoint on AgentCore Runtime.

The runtime's JWT authorizer verifies the caller's Cognito access token before
this code runs, and passes the Authorization header through (it is on the
runtime's header allowlist). The agent:

1. reads the token's claims for the caller's role,
2. connects to AgentCore Gateway with the same token as a transport header,
   offering the model only the tools that role may use,
3. runs the model with the user's prompt, unchanged.

The model never sees the token or the caller's ids, and tools take no id
arguments: the gateway interceptor and the tools derive identity from the
token. Conversation history is kept in memory for the runtime session, keyed
by tenant, employee and session id.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient
from strands.tools.mcp.mcp_client import ToolFilters
from strands.types.content import Messages

from agent.prompt import system_prompt
from agent.tools_by_role import is_allowed
from auth.pre_token import InvalidIdentityError
from tools.shared.identity import SESSION_HEADER, bearer_claims, header, identity_from_claims
from tools.shared.logs import elapsed_ms, log_event

MAX_PROMPT_CHARS: Final = 4000
MAX_HISTORY_MESSAGES: Final = 40
MAX_TOKENS: Final = 1024
GUARDRAIL_STOP_REASON: Final = "guardrail_intervened"

app = BedrockAgentCoreApp()
history: dict[str, Messages] = {}


def make_mcp(authorization: str, role: str, session_id: str | None = None) -> Any:
    def allow(tool: Any, **_: Any) -> bool:
        return is_allowed(tool.mcp_tool.name, role)

    filters: ToolFilters = {"allowed": [allow]}
    headers = {"Authorization": authorization}
    if session_id:
        headers[SESSION_HEADER] = session_id  # correlation only; the gateway checks its shape
    return MCPClient(
        url=os.environ["GATEWAY_URL"],
        headers=headers,
        tool_filters=filters,
    )


def make_agent(tools: list[Any], messages: Messages) -> Any:
    # Only the newest user message is checked on input; the model's reply is always checked.
    # guardrail_redact_input keeps its default (a blocked prompt is replaced in history by a
    # placeholder, so it is not replayed on later turns); masked replies are never redacted.
    model = BedrockModel(
        model_id=os.environ["MODEL_ID"],
        max_tokens=MAX_TOKENS,
        guardrail_id=os.environ["GUARDRAIL_ID"],
        guardrail_version=os.environ["GUARDRAIL_VERSION"],
        guardrail_trace="enabled",
        guardrail_latest_message=True,
    )
    return Agent(
        model=model,
        tools=tools,
        system_prompt=system_prompt(datetime.now(UTC).date()),
        messages=messages,
        callback_handler=None,
    )


def trim_history(messages: Messages, limit: int = MAX_HISTORY_MESSAGES) -> Messages:
    """Keep the last messages, starting at a user's text so tool pairs stay whole."""
    recent = messages[-limit:]
    for start, message in enumerate(recent):
        content = message.get("content") or []
        if message.get("role") == "user" and any("text" in part for part in content):
            return recent[start:]
    return []


def answer(
    prompt: Any,
    authorization: str | None,
    session_id: str,
    *,
    mcp_factory: Callable[[str, str, str | None], Any] | None = None,
    agent_factory: Callable[[list[Any], Messages], Any] | None = None,
) -> dict[str, str]:
    started = time.monotonic()
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"prompt must be text of 1 to {MAX_PROMPT_CHARS} characters")
    identity = identity_from_claims(bearer_claims(authorization))
    assert authorization is not None  # bearer_claims rejects a missing token
    key = f"{identity.tenant_id}:{identity.employee_id}:{session_id}"

    with (mcp_factory or make_mcp)(authorization, identity.role, session_id or None) as mcp:
        tools = mcp.list_tools_sync()
        agent = (agent_factory or make_agent)(tools, list(history.get(key, [])))
        result = agent(prompt)
        history[key] = trim_history(list(agent.messages))

    if getattr(result, "stop_reason", None) == GUARDRAIL_STOP_REASON:
        # Bedrock puts the guardrail's blocked message (or the masked reply) in the output text,
        # so the answer below is already safe to return. Strands does not expose the trace, so
        # only the stop reason is logged: never the prompt or the reply.
        log_event(
            "guardrail_intervened",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
            stop_reason=GUARDRAIL_STOP_REASON,
        )

    log_event(
        "agent_turn",
        tenant_id=identity.tenant_id,
        role=identity.role,
        tools=len(tools),
        latency_ms=elapsed_ms(started),
    )
    return {"answer": str(result)}


@app.entrypoint
def invoke(payload: dict[str, Any], context: Any) -> dict[str, str]:
    authorization = header(getattr(context, "request_headers", None) or {}, "Authorization")
    try:
        return answer(
            payload.get("prompt"),
            authorization,
            getattr(context, "session_id", None) or "",
            mcp_factory=make_mcp,
            agent_factory=make_agent,
        )
    except InvalidIdentityError as exc:
        log_event("agent_denied", reason=str(exc))
        return {"error": "access denied"}
    except ValueError as exc:
        return {"error": str(exc)}


if __name__ == "__main__":
    app.run()
