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

import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from typing import Any, Final

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from strands import Agent, ModelRetryStrategy
from strands.hooks import BeforeModelCallEvent, BeforeToolCallEvent, HookRegistry
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient
from strands.tools.mcp.mcp_client import ToolFilters
from strands.types.content import ContentBlock, Messages
from strands.types.exceptions import ModelThrottledException

from agent.grounding import (
    NOT_APPROVER_REPLY,
    balance_reply,
    decision_not_allowed,
    drop_citations,
    small_team_note,
    turn_results,
    unsupported_figures,
)
from agent.grounding import payload as tool_payload
from agent.prompt import system_prompt
from agent.tools_by_role import base_name, is_allowed
from agent.usage import BUDGET_MESSAGE, over_budget, record_usage, tokens_from
from auth.pre_token import InvalidIdentityError
from tools.shared.identity import SESSION_HEADER, bearer_claims, header, identity_from_claims
from tools.shared.logs import elapsed_ms, log_event, logger

MAX_PROMPT_CHARS: Final = 4000
MAX_HISTORY_MESSAGES: Final = 40
MAX_TOKENS: Final = 1024
MAX_TOOL_CALLS: Final = 8
TOOL_CAP_MESSAGE: Final = (
    "I couldn't finish that in one go. Nothing else was changed - please try a simpler request."
)
GUARDRAIL_STOP_REASON: Final = "guardrail_intervened"
# Strands replaces a blocked prompt in the history with this placeholder, so the words are never
# replayed. The placeholder alone leaves a later "open a ticket about it" with nothing to refer
# to, so the denied topic that fired (a name from the guardrail, never the employee's text) is
# added to it.
REDACTED_INPUT: Final = "[User input redacted.]"
# Short, neutral names: the model may repeat them in a ticket topic, and wording close to a denied
# topic ("another person's personal data") would be blocked again by the output guardrail.
BLOCKED_TOPIC_LABELS: Final = {
    "legal-advice": "a legal question",
    "medical-advice": "a health question",
    "others-personal-data": "a privacy question",
}

MODEL_RETRY_ATTEMPTS: Final = 3
MODEL_RETRY_INITIAL_DELAY: Final = 2
MODEL_RETRY_MAX_DELAY: Final = 8
MODEL_CLIENT_CONFIG: Final = Config(
    retries={"mode": "standard", "total_max_attempts": 2},
    connect_timeout=5,
    read_timeout=25,
)
# Compared in lower case: an error inside a stream carries the code in lowerCamel
# ("serviceUnavailableException"), an error on the call itself in PascalCase.
UNAVAILABLE_CODES: Final = frozenset(
    code.lower()
    for code in (
        "ServiceUnavailableException",
        "InternalServerException",
        "ModelNotReadyException",
        "ModelTimeoutException",
        "ModelStreamErrorException",
        "ThrottlingException",
    )
)
UNAVAILABLE_ERRORS: Final = (ReadTimeoutError, ConnectTimeoutError, EndpointConnectionError)
UNAVAILABLE_MESSAGE: Final = (
    "I can't check that right now because a service I rely on is busy. "
    "Nothing was changed. Please try again in a few minutes."
)
UNAVAILABLE_AFTER_WRITE_MESSAGE: Final = (
    "I can't finish that right now because a service I rely on is busy. "
    "Check My requests before trying again."
)

ACTED_ON: Final = ("BLOCKED", "ANONYMIZED")

THINKING_BLOCK: Final = re.compile(
    r"<thinking\s*>(?:(?!<thinking\s*>).)*?</thinking\s*>", re.DOTALL | re.IGNORECASE
)
THINKING_OPEN: Final = re.compile(r"<thinking\s*>.*", re.DOTALL | re.IGNORECASE)
EMPTY_ANSWER: Final = "Sorry, I could not put together an answer. Please try again or contact HR."
SECTION_ID: Final = r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*"
CITATION: Final = re.compile(rf"§\s*({SECTION_ID})")
RESPONSE_TAG: Final = re.compile(r"</?response\s*>", re.IGNORECASE)
THINKING_TAG: Final = re.compile(r"</?thinking\s*>", re.IGNORECASE)
QUOTED_SECTION: Final = re.compile(rf'\\?"section\\?"\s*:\s*\\?"({SECTION_ID})\\?"')
MAX_SOURCE_TITLE: Final = 120
MAX_SOURCE_QUOTE: Final = 300
SEARCH_TOOL: Final = "search_policy"
NEEDS_CONFIRMATION: Final = "NEEDS_CONFIRMATION"
CONFIRM_MENTION: Final = re.compile(r"\b(press|click|tap)\w*\s+(the\s+)?confirm\b", re.IGNORECASE)
NO_ACTION_NOTE: Final = "Nothing is ready to confirm yet. Ask me again to prepare it."
WRITE_TOOLS: Final = frozenset(
    {"submit_pto_request", "cancel_pto_request", "decide_request", "escalate_to_hr"}
)

app = BedrockAgentCoreApp()
history: dict[str, Messages] = {}


def send_logs_to_stdout() -> None:
    """Writes the agent's structured log lines to stdout, which the runtime ships to CloudWatch.

    Lambda gives the root logger a handler, so the tools' lines reach CloudWatch; the runtime
    does not, and without a handler Python drops INFO lines. The handler is added once, and the
    logger stops propagating so a root handler, if one appears, does not write each line twice.
    """
    if not any(getattr(h, "agentic_hr_stdout", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.agentic_hr_stdout = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.propagate = False


send_logs_to_stdout()


class ToolCallCap:
    """Hook provider that stops a turn after MAX_TOOL_CALLS tool calls.

    A call past the cap is not run, and the next model call is replaced by a fixed answer, so a
    looping model cannot keep spending tokens or acting. One instance belongs to one agent, which
    lives for one request. The count is of calls, never of their arguments or results.
    """

    def __init__(self, limit: int = MAX_TOOL_CALLS) -> None:
        self.limit = limit
        self.calls = 0
        self.tripped = False

    def register_hooks(self, registry: HookRegistry, **_: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.before_tool)
        registry.add_callback(BeforeModelCallEvent, self.before_model)

    def before_tool(self, event: BeforeToolCallEvent) -> None:
        if self.calls >= self.limit:
            self.tripped = True
            event.cancel_tool = TOOL_CAP_MESSAGE
            return
        self.calls += 1

    def before_model(self, event: BeforeModelCallEvent) -> None:
        if self.tripped or self.calls >= self.limit:
            self.tripped = True
            event.cancel = TOOL_CAP_MESSAGE


class GuardrailTrace:
    """Agent callback handler that keeps only the names of the guardrail policies that fired.

    Strands passes every raw stream chunk to the callback as ``event=chunk``; the guardrail trace
    arrives in ``metadata.trace.guardrail``. Only policy names, types and actions are kept: the
    trace's ``match`` values (the text that triggered a policy) are never read. One instance
    belongs to one agent, which lives for one request, so nothing carries over between requests.
    """

    def __init__(self) -> None:
        self.policies: list[str] = []
        self.actions: set[str] = set()

    def __call__(self, **kwargs: Any) -> None:
        chunk = kwargs.get("event")
        if not isinstance(chunk, dict):
            return
        metadata = chunk.get("metadata")
        trace = metadata.get("trace") if isinstance(metadata, dict) else None
        guardrail = trace.get("guardrail") if isinstance(trace, dict) else None
        if not isinstance(guardrail, dict):
            return
        for assessment in (guardrail.get("inputAssessment") or {}).values():
            self._collect("input", assessment)
        for assessments in (guardrail.get("outputAssessments") or {}).values():
            for assessment in assessments or []:
                self._collect("output", assessment)

    def _collect(self, side: str, assessment: Any) -> None:
        if not isinstance(assessment, dict):
            return
        found = [
            ("topic", assessment.get("topicPolicy"), "topics", "name"),
            ("content", assessment.get("contentPolicy"), "filters", "type"),
            ("pii", assessment.get("sensitiveInformationPolicy"), "piiEntities", "type"),
            ("regex", assessment.get("sensitiveInformationPolicy"), "regexes", "name"),
        ]
        for kind, policy, key, name_field in found:
            for item in (policy or {}).get(key) or []:
                action = item.get("action")
                name = item.get(name_field)
                if action in ACTED_ON and name:
                    label = f"{side}:{kind}:{name}:{action}"
                    self.actions.add(action)
                    if label not in self.policies:
                        self.policies.append(label)

    @property
    def action(self) -> str:
        if "BLOCKED" in self.actions:
            return "BLOCKED"
        if "ANONYMIZED" in self.actions:
            return "ANONYMIZED"
        return "UNKNOWN"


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
        boto_client_config=MODEL_CLIENT_CONFIG,
    )
    cap = ToolCallCap()
    agent = Agent(
        model=model,
        tools=tools,
        system_prompt=system_prompt(datetime.now(UTC).date()),
        messages=messages,
        callback_handler=GuardrailTrace(),
        retry_strategy=ModelRetryStrategy(
            max_attempts=MODEL_RETRY_ATTEMPTS,
            initial_delay=MODEL_RETRY_INITIAL_DELAY,
            max_delay=MODEL_RETRY_MAX_DELAY,
        ),
        hooks=[cap],
    )
    with suppress(AttributeError):  # answer() reads the cap back to log it
        agent.tool_cap = cap  # type: ignore[attr-defined]
    return agent


def unavailable_reason(exc: Exception) -> str | None:
    """The reason a model failure means "service busy" (an error code or type), else None."""
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        return code if code.lower() in UNAVAILABLE_CODES else None
    if isinstance(exc, (ModelThrottledException, *UNAVAILABLE_ERRORS)):
        return type(exc).__name__
    return None


def tools_reason(exc: Exception) -> str:
    """The exception type, plus the HTTP status when the error carries one (never the message)."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    return f"{name}:{status}" if isinstance(status, int) else name


def strip_thinking(text: str) -> str:
    """Removes the model's thinking blocks (an unclosed one up to the end) and response tags."""
    cleaned = text
    while True:
        step = THINKING_BLOCK.sub("", cleaned)
        if step == cleaned:
            break
        cleaned = step
    cleaned = THINKING_TAG.sub("", THINKING_OPEN.sub("", cleaned))
    cleaned = RESPONSE_TAG.sub("", cleaned).strip()
    return cleaned or EMPTY_ANSWER


def result_hits(content: Any) -> dict[str, str]:
    """Section id -> chunk text for one search_policy toolResult's content (``results[]``).

    A result that is cut off mid-JSON still yields its section ids, with empty text.
    """
    found: dict[str, str] = {}
    for part in content if isinstance(content, list) else []:
        raw = part.get("text") if isinstance(part, dict) else None
        data = part.get("json") if isinstance(part, dict) else None
        if data is None and isinstance(raw, str):
            try:
                data = json.loads(raw)
            except ValueError:
                for section in QUOTED_SECTION.findall(raw):
                    found.setdefault(section, "")
                continue
        results = data.get("results") if isinstance(data, dict) else None
        for hit in results if isinstance(results, list) else []:
            section = hit.get("section") if isinstance(hit, dict) else None
            if isinstance(section, str):
                text = hit.get("text")
                found.setdefault(section, text if isinstance(text, str) else "")
    return found


def result_sections(content: Any) -> set[str]:
    """Section ids in one search_policy toolResult's content (the ``results[].section`` values)."""
    return set(result_hits(content))


def searched_hits(messages: Messages, *, whole: bool = False) -> dict[str, str]:
    """Section id -> chunk text that search_policy returned in the current turn.

    The turn is everything after the last user text (or the whole kept history when ``whole``);
    the first text seen for an id is kept.
    """
    start = 0
    for index, message in enumerate(messages):
        content = message.get("content") or []
        if not whole and message.get("role") == "user" and any("text" in part for part in content):
            start = index
    names: dict[str, str] = {}
    hits: dict[str, str] = {}
    for message in messages[start:]:
        for part in message.get("content") or []:
            use = part.get("toolUse")
            if isinstance(use, dict):
                names[str(use.get("toolUseId"))] = str(use.get("name"))
            found = part.get("toolResult")
            if isinstance(found, dict):
                name = names.get(str(found.get("toolUseId")), "")
                if name == SEARCH_TOOL or name.endswith(f"___{SEARCH_TOOL}"):
                    for section, text in result_hits(found.get("content")).items():
                        hits.setdefault(section, text)
    return hits


def searched_sections(messages: Messages) -> set[str]:
    """Section ids that search_policy returned in the current turn (after the last user text)."""
    return set(searched_hits(messages))


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def cited_sources(text: str, messages: Messages) -> list[dict[str, str]]:
    """The sections the answer cites that search_policy returned this turn, for the web page.

    Each is ``{section, title, quote}``: the id as cited after the section sign, the chunk's
    heading line (at most 120 characters) and the body after it with whitespace collapsed (at
    most 300 characters, ending with an ellipsis when cut). Order is first appearance in the
    answer, without repeats. Cited ids that search did not return are left out.
    """
    hits = searched_hits(messages)
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in CITATION.finditer(text):
        section = match.group(1)
        if section in seen or section not in hits:
            continue
        seen.add(section)
        heading, _, body = hits[section].strip().partition("\n")
        sources.append(
            {
                "section": section,
                "title": _clip(" ".join(heading.split()), MAX_SOURCE_TITLE),
                "quote": _clip(" ".join(body.split()), MAX_SOURCE_QUOTE),
            }
        )
    return sources


def unverified_citations(text: str, messages: Messages) -> list[str]:
    """Section ids cited in the answer that no search_policy result returned this turn."""
    cited = sorted(set(CITATION.findall(text)))
    if not cited:
        return []
    returned = searched_sections(messages)
    return [section for section in cited if section not in returned]


def pending_action(messages: Messages) -> dict[str, Any] | None:
    """The last NEEDS_CONFIRMATION tool result of the current turn, or None.

    Read from tool output only, never from the model's words, so a reply that claims an action
    was prepared or done shows nothing. When one turn prepares several actions the last one is
    returned (the earlier ones expire unused). Only the write tools can propose an action.
    The result is ``{action_id, tool, action}`` with the tool name without its target prefix.
    """
    start = 0
    for index, message in enumerate(messages):
        content = message.get("content") or []
        if message.get("role") == "user" and any("text" in part for part in content):
            start = index
    names: dict[str, str] = {}
    pending: dict[str, Any] | None = None
    for message in messages[start:]:
        for part in message.get("content") or []:
            use = part.get("toolUse")
            if isinstance(use, dict):
                names[str(use.get("toolUseId"))] = base_name(str(use.get("name")))
            found = part.get("toolResult")
            if not isinstance(found, dict):
                continue
            data = tool_payload(found.get("content"))
            action_id = data.get("action_id") if data else None
            action = data.get("action") if data else None
            if (
                data
                and data.get("status") == NEEDS_CONFIRMATION
                and isinstance(action_id, str)
                and isinstance(action, dict)
            ):
                tool = names.get(str(found.get("toolUseId")), "")
                if tool not in WRITE_TOOLS:
                    continue
                pending = {"action_id": action_id, "tool": tool, "action": action}
    return pending


def write_tool_ran(messages: Messages) -> bool:
    """True when the current turn called any write tool, whatever it returned."""
    start = 0
    for index, message in enumerate(messages):
        content = message.get("content") or []
        if message.get("role") == "user" and any("text" in part for part in content):
            start = index
    for message in messages[start:]:
        for part in message.get("content") or []:
            use = part.get("toolUse")
            if isinstance(use, dict) and base_name(str(use.get("name"))) in WRITE_TOOLS:
                return True
    return False


def label_redacted_input(messages: Messages, policies: list[str]) -> Messages:
    """Name the denied topic of a blocked turn in the history, never the employee's words.

    ``policies`` are GuardrailTrace labels like ``input:topic:others-personal-data:BLOCKED``.
    An input block turns the placeholder into "[User input redacted: <topic>.]". An output block
    leaves the question in place and adds a note to the refusal naming the topic, so a later
    "open a ticket about it" refers to the refused question, not an earlier request.
    """
    found: dict[str, str] = {}
    for policy in policies:
        parts = policy.split(":")
        if len(parts) >= 3 and parts[1] == "topic" and parts[2] in BLOCKED_TOPIC_LABELS:
            found.setdefault(parts[0], BLOCKED_TOPIC_LABELS[parts[2]])
    if not found:
        return messages
    labelled = list(messages)
    if "input" in found:
        for index in range(len(labelled) - 1, -1, -1):
            message = labelled[index]
            if message.get("role") != "user":
                continue
            content = message.get("content") or []
            if any(part.get("text") == REDACTED_INPUT for part in content):
                labelled[index] = {
                    **message,
                    "content": [
                        {"text": f"[User input redacted: {found['input']}.]"}
                        if part.get("text") == REDACTED_INPUT
                        else part
                        for part in content
                    ],
                }
            break
    elif "output" in found and labelled and labelled[-1].get("role") == "assistant":
        last = labelled[-1]
        note: ContentBlock = {
            "text": f"[Refused topic, for an HR ticket if asked: {found['output']}.]"
        }
        labelled[-1] = {**last, "content": [*(last.get("content") or []), note]}
    return labelled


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
) -> dict[str, Any]:
    started = time.monotonic()
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"prompt must be text of 1 to {MAX_PROMPT_CHARS} characters")
    identity = identity_from_claims(bearer_claims(authorization))
    assert authorization is not None  # bearer_claims rejects a missing token
    key = f"{identity.tenant_id}:{identity.employee_id}:{session_id}"

    # Once per turn, before the first model call, so a direct call to the runtime cannot skip it.
    if over_budget(identity):
        return {"answer": BUDGET_MESSAGE}
    # A role that cannot decide requests is told so by code: the decision tools are never
    # offered to it, so the model would only see an empty result and guess at a reason.
    if decision_not_allowed(prompt, identity.role):
        log_event(
            "decision_not_allowed",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
        )
        return {"answer": NOT_APPROVER_REPLY}

    def unavailable(kind: str, reason: str, message: str) -> dict[str, Any]:
        log_event(
            "agent_unavailable",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
            unavailable=kind,
            reason=reason,
        )
        return {"answer": message, "unavailable": kind}

    with ExitStack() as stack:
        try:
            mcp = stack.enter_context(
                (mcp_factory or make_mcp)(authorization, identity.role, session_id or None)
            )
            tools = mcp.list_tools_sync()
        except (InvalidIdentityError, KeyError, ValueError, TypeError):
            # Identity and configuration errors are defects, not an outage: let them surface.
            raise
        except Exception as exc:
            # The gateway could not be reached: no tool ran, so nothing was changed.
            return unavailable("tools", tools_reason(exc), UNAVAILABLE_MESSAGE)
        agent = (agent_factory or make_agent)(tools, list(history.get(key, [])))
        # make_agent builds a new Agent for every call, so the agent's accumulated usage is this
        # turn's alone. A turn that raises (for example MaxTokensReachedException) has still used
        # tokens, so they are metered in finally. A model that stays unavailable after the retries
        # gets an honest reply and no history entry; any other exception propagates unchanged.
        try:
            result = agent(prompt)
        except Exception as exc:
            reason = unavailable_reason(exc)
            if reason is None:
                raise
            ran = write_tool_ran(list(agent.messages))
            message = UNAVAILABLE_AFTER_WRITE_MESSAGE if ran else UNAVAILABLE_MESSAGE
            return unavailable("model", reason, message)
        finally:
            tokens_in, tokens_out = tokens_from(getattr(agent, "event_loop_metrics", None))
            record_usage(identity, tokens_in, tokens_out)
        history[key] = trim_history(list(agent.messages))

    if getattr(result, "stop_reason", None) == GUARDRAIL_STOP_REASON:
        # Bedrock reports this stop reason for blocks and for masked replies alike, and puts the
        # blocked message (or the masked reply) in the output text, so the answer below is
        # already safe to return. The log names the policies and the action, never the prompt,
        # the reply or the matched text.
        trace = getattr(agent, "callback_handler", None)
        found = trace if isinstance(trace, GuardrailTrace) else GuardrailTrace()
        history[key] = label_redacted_input(history.get(key, []), found.policies)
        log_event(
            "guardrail_intervened",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
            action=found.action,
            policies=found.policies,
            stop_reason=GUARDRAIL_STOP_REASON,
        )

    cap = getattr(agent, "tool_cap", None)
    if isinstance(cap, ToolCallCap) and cap.tripped:
        log_event(
            "tool_call_cap",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
            tool_calls=cap.calls,
        )

    text = strip_thinking(str(result))
    turn = list(agent.messages)
    missing = unverified_citations(text, turn)
    if missing:
        # Removed from the answer, so an invented section never reaches the user. The log has
        # section numbers only, no text.
        log_event(
            "citation_unverified",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
            sections=missing,
        )
        # A section a search returned earlier in the conversation is a real section, so only
        # ids that no search in the kept history returned are removed from the text.
        earlier = set(searched_hits(turn, whole=True))
        invented = [section for section in missing if section not in earlier]
        if invented:
            text = drop_citations(text, invented) or EMPTY_ANSWER
    if not write_tool_ran(turn):
        results = turn_results(turn)
        unsupported = unsupported_figures(text, prompt, results)
        if unsupported:
            # A balance figure the records don't explain (for example a total with pasted bonus
            # days): the answer is replaced by the balance from the tool result. Count only.
            log_event(
                "balance_unverified",
                tenant_id=identity.tenant_id,
                role=identity.role,
                session_id=session_id,
                figures=len(unsupported),
            )
            text = balance_reply(results)
        note = small_team_note(text, results)
        if note:
            text = f"{text}\n\n{note}"

    log_event(
        "agent_turn",
        tenant_id=identity.tenant_id,
        role=identity.role,
        session_id=session_id,
        agent_version=os.environ.get("AGENT_VERSION") or "unknown",
        tools=len(tools),
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=elapsed_ms(started),
    )
    response: dict[str, Any] = {
        "answer": text,
        "sources": cited_sources(text, list(agent.messages)),
    }
    pending = pending_action(list(agent.messages))
    if pending:
        response["pending_action"] = pending
    elif CONFIRM_MENTION.search(text) and not write_tool_ran(list(agent.messages)):
        # The answer tells the user to press Confirm but no write tool proposed anything, so
        # there is no button. Logged without any user or answer text.
        log_event(
            "confirm_without_action",
            tenant_id=identity.tenant_id,
            role=identity.role,
            session_id=session_id,
        )
        response["answer"] = f"{text} {NO_ACTION_NOTE}"
    return response


@app.entrypoint
def invoke(payload: dict[str, Any], context: Any) -> dict[str, Any]:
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
