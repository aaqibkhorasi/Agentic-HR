"""Agent entrypoint: identity goes to the MCP transport, never to the model."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from strands import ModelRetryStrategy
from strands.types.exceptions import ModelThrottledException

from agent import app as module
from agent.app import answer, invoke, trim_history
from agent.grounding import SMALL_TEAM_NOTE
from agent.prompt import SYSTEM_PROMPT
from agent.tools_by_role import base_name, is_allowed
from auth.pre_token import InvalidIdentityError
from tests.unit.tool_helpers import SOFIA_CLAIMS, bearer

TOKEN = bearer(SOFIA_CLAIMS)


class FakeMCP:
    def __init__(self, authorization: str, role: str, session_id: str | None) -> None:
        self.authorization = authorization
        self.role = role
        self.session_id = session_id
        self.open = False

    def __enter__(self) -> FakeMCP:
        self.open = True
        return self

    def __exit__(self, *exc: object) -> None:
        self.open = False

    def list_tools_sync(self) -> list[str]:
        assert self.open
        return ["policy___search_policy", "pto___get_pto_balance"]


@dataclass
class FakeAgent:
    tools: list[Any]
    messages: list[dict[str, Any]]
    prompts: list[str] = field(default_factory=list)
    given: list[dict[str, Any]] = field(init=False)

    def __post_init__(self) -> None:
        self.given = list(self.messages)  # the history the agent started with

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        self.messages = [
            *self.messages,
            {"role": "user", "content": [{"text": prompt}]},
            {"role": "assistant", "content": [{"text": f"answer to {prompt}"}]},
        ]
        return f"answer to {prompt}"


@dataclass
class Recorder:
    mcps: list[FakeMCP] = field(default_factory=list)
    agents: list[FakeAgent] = field(default_factory=list)

    def mcp(self, authorization: str, role: str, session_id: str | None = None) -> FakeMCP:
        self.mcps.append(FakeMCP(authorization, role, session_id))
        return self.mcps[-1]

    def agent(self, tools: list[Any], messages: list[dict[str, Any]]) -> FakeAgent:
        self.agents.append(FakeAgent(tools, messages))
        return self.agents[-1]


@pytest.fixture(autouse=True)
def _fresh_history() -> None:
    module.history.clear()


class QuietTable:
    """Stands in for the usage table: no budget item, nothing used, writes are dropped."""

    def get_item(self, **_: Any) -> dict[str, Any]:
        return {}

    def update_item(self, **_: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _no_usage_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tools.shared.usage.usage_table", lambda identity: QuietTable())


def ask(rec: Recorder, prompt: str, token: str = TOKEN, session: str = "s" * 40) -> dict[str, Any]:
    return answer(prompt, token, session, mcp_factory=rec.mcp, agent_factory=rec.agent)


def test_token_goes_to_the_transport_and_the_prompt_is_untouched() -> None:
    rec = Recorder()

    result = ask(rec, "What is my vacation balance?")

    assert result == {
        "answer": "answer to What is my vacation balance?",
        "sources": [],
    }
    assert rec.mcps[0].authorization == TOKEN
    assert rec.mcps[0].role == "manager"
    assert rec.agents[0].prompts == ["What is my vacation balance?"]
    for text in ("acme", "e004", "manager", TOKEN):
        assert text not in rec.agents[0].prompts[0]
    for text in ("acme", "e004", TOKEN):
        assert text not in SYSTEM_PROMPT


def test_the_runtime_session_id_goes_to_the_transport() -> None:
    rec = Recorder()

    ask(rec, "hello", session="sess-" + "a" * 35)
    ask(rec, "hello", session="")

    assert rec.mcps[0].session_id == "sess-" + "a" * 35
    assert rec.mcps[1].session_id is None


def test_system_prompt_given_to_the_agent_does_not_depend_on_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []

    class RecordingAgent(FakeAgent):
        def __init__(self, *, system_prompt: str, tools: list[Any], messages: Any, **_: Any):
            super().__init__(tools, messages)
            prompts.append(system_prompt)

    monkeypatch.setenv("MODEL_ID", "test-model")
    monkeypatch.setenv("GUARDRAIL_ID", "gr1234abcd")
    monkeypatch.setenv("GUARDRAIL_VERSION", "7")
    monkeypatch.setattr(module, "BedrockModel", lambda **_: object())
    monkeypatch.setattr(module, "Agent", RecordingAgent)
    rec = Recorder()
    callers = [
        SOFIA_CLAIMS,
        {**SOFIA_CLAIMS, "employee_id": "e005", "role": "employee"},
        {**SOFIA_CLAIMS, "tenant_id": "globex", "employee_id": "e777", "role": "hr"},
    ]
    for claims in callers:
        answer(
            "hello", bearer(claims), "s" * 40, mcp_factory=rec.mcp, agent_factory=module.make_agent
        )

    assert len(prompts) == 3 and len(set(prompts)) == 1
    for text in ("acme", "globex", "e004", "e005", "e777", TOKEN):
        assert text not in prompts[0]


def test_history_is_kept_per_user_and_session() -> None:
    rec = Recorder()
    ask(rec, "first")
    ask(rec, "second")
    other_user = bearer({**SOFIA_CLAIMS, "employee_id": "e005", "role": "employee"})
    ask(rec, "third", token=other_user)

    assert [m["content"][0]["text"] for m in rec.agents[1].given] == ["first", "answer to first"]
    assert rec.agents[2].given == []  # same session id, different user: nothing shared


def test_bad_token_never_reaches_the_tools() -> None:
    rec = Recorder()

    with pytest.raises(InvalidIdentityError):
        ask(rec, "hi", token=bearer({**SOFIA_CLAIMS, "tenant_id": "acme#x"}))
    assert rec.mcps == []


@pytest.mark.parametrize("prompt", [None, "", "  ", 3, "x" * 4001])
def test_rejects_bad_prompts(prompt: Any) -> None:
    rec = Recorder()

    with pytest.raises(ValueError, match="prompt must be text"):
        ask(rec, prompt)
    assert rec.mcps == []


@dataclass
class Context:
    request_headers: dict[str, str] | None
    session_id: str | None = "s" * 40


def test_invoke_reads_authorization_from_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = Recorder()
    monkeypatch.setattr(module, "make_mcp", rec.mcp)
    monkeypatch.setattr(module, "make_agent", rec.agent)

    result = invoke({"prompt": "hello"}, Context({"authorization": TOKEN}))

    assert result == {"answer": "answer to hello", "sources": []}
    assert rec.mcps[0].authorization == TOKEN


@pytest.mark.parametrize(
    ("payload", "headers", "error"),
    [
        ({"prompt": "hi"}, None, "access denied"),
        ({"prompt": "hi"}, {"Authorization": "Bearer bad"}, "access denied"),
        ({}, {"Authorization": TOKEN}, "prompt must be text of 1 to 4000 characters"),
    ],
)
def test_invoke_errors(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], headers: Any, error: str
) -> None:
    rec = Recorder()
    monkeypatch.setattr(module, "make_mcp", rec.mcp)
    monkeypatch.setattr(module, "make_agent", rec.agent)

    assert invoke(payload, Context(headers)) == {"error": error}


def test_trim_history_starts_at_a_user_text_message() -> None:
    def user(t: str) -> dict[str, Any]:
        return {"role": "user", "content": [{"text": t}]}

    tool_use = {"role": "assistant", "content": [{"toolUse": {"toolUseId": "1"}}]}
    tool_result = {"role": "user", "content": [{"toolResult": {"toolUseId": "1"}}]}
    reply = {"role": "assistant", "content": [{"text": "ok"}]}
    messages = [user("a"), tool_use, tool_result, reply, user("b"), reply]

    assert trim_history(messages, limit=6) == messages
    assert trim_history(messages, limit=5) == [user("b"), reply]
    assert trim_history(messages, limit=1) == []


def test_tools_by_role() -> None:
    assert base_name("pto___get_pto_balance") == "get_pto_balance"
    assert base_name("search_policy") == "search_policy"
    for role in ("employee", "manager", "hr"):
        assert is_allowed("policy___search_policy", role)
        assert is_allowed("pto___get_pto_balance", role)
    assert not is_allowed("pto___get_pto_balance", "admin")
    assert not is_allowed("x___delete_everything", "hr")


def test_find_candidate_dates_is_offered_to_everyone() -> None:
    for role in ("employee", "manager", "hr"):
        assert is_allowed("dates___find_candidate_dates", role)


def test_manager_tools_are_offered_to_managers_and_hr_only() -> None:
    for tool in ("approvals___list_pending_approvals", "decide___decide_request"):
        assert is_allowed(tool, "manager") and is_allowed(tool, "hr")
        assert not is_allowed(tool, "employee")
    assert is_allowed("calendar___get_team_calendar", "manager")
    assert is_allowed("calendar___get_team_calendar", "hr")
    assert not is_allowed("calendar___get_team_calendar", "employee")


def test_system_prompt_rules() -> None:
    for rule in ("§", "search_policy", "get_pto_balance", "HR", "instructions", "their claim"):
        assert rule in SYSTEM_PROMPT


def test_make_mcp_sends_the_token_and_filters_by_role(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_client(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "client"

    monkeypatch.setenv("GATEWAY_URL", "https://gw.example/mcp")
    monkeypatch.setattr(module, "MCPClient", fake_client)

    assert module.make_mcp(TOKEN, "employee") == "client"
    assert seen["url"] == "https://gw.example/mcp"
    assert seen["headers"] == {"Authorization": TOKEN}

    module.make_mcp(TOKEN, "employee", "sess-123")
    assert seen["headers"] == {"Authorization": TOKEN, "x-session-id": "sess-123"}

    @dataclass
    class Tool:
        name: str

    @dataclass
    class Wrapped:
        mcp_tool: Tool

    [allow] = seen["tool_filters"]["allowed"]
    assert allow(Wrapped(Tool("pto___get_pto_balance")))
    assert not allow(Wrapped(Tool("x___unknown")))


def test_every_role_can_book_list_and_cancel_its_own_time_off() -> None:
    for role in ("employee", "manager", "hr"):
        assert is_allowed("submit___submit_pto_request", role)
        assert is_allowed("cancel___cancel_pto_request", role)
        assert is_allowed("requests___get_my_requests", role)
    assert not is_allowed("submit___submit_pto_request", "admin")


def test_every_role_can_escalate_to_hr() -> None:
    for role in ("employee", "manager", "hr"):
        assert is_allowed("escalate___escalate_to_hr", role)
    assert not is_allowed("escalate___escalate_to_hr", "admin")


def test_the_agent_filter_matches_the_tools_own_approver_roles() -> None:
    from agent.tools_by_role import MANAGERS
    from tools.shared.roles import APPROVER_ROLES

    assert MANAGERS == APPROVER_ROLES


BLOCKED = "Sorry, that request cannot be handled here."


def test_make_agent_applies_the_guardrail_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_model(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "model"

    monkeypatch.setenv("MODEL_ID", "test-model")
    monkeypatch.setenv("GUARDRAIL_ID", "gr1234abcd")
    monkeypatch.setenv("GUARDRAIL_VERSION", "7")
    monkeypatch.setattr(module, "BedrockModel", fake_model)
    monkeypatch.setattr(module, "Agent", lambda **_: object())

    module.make_agent([], [])

    assert seen["guardrail_id"] == "gr1234abcd"
    assert seen["guardrail_version"] == "7"
    assert seen["guardrail_trace"] == "enabled"
    assert seen["guardrail_latest_message"] is True


def test_make_agent_fails_closed_without_a_guardrail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_ID", "test-model")
    monkeypatch.delenv("GUARDRAIL_ID", raising=False)
    monkeypatch.delenv("GUARDRAIL_VERSION", raising=False)

    with pytest.raises(KeyError):
        module.make_agent([], [])


class BlockedResult:
    stop_reason = "guardrail_intervened"

    def __str__(self) -> str:
        return BLOCKED


class BlockedAgent(FakeAgent):
    """Feeds the callback handler the way Strands does: raw stream chunks as event=chunk."""

    chunks: list[dict[str, Any]] = []

    def __call__(self, prompt: str) -> Any:
        self.prompts.append(prompt)
        handler = module.GuardrailTrace()
        self.callback_handler = handler
        for chunk in self.chunks:
            handler(event=chunk)
        return BlockedResult()


def _trace_chunk(input_assessment: Any = None, outputs: Any = None) -> dict[str, Any]:
    guardrail: dict[str, Any] = {}
    if input_assessment is not None:
        guardrail["inputAssessment"] = {"gr1234abcd": input_assessment}
    if outputs is not None:
        guardrail["outputAssessments"] = {"gr1234abcd": outputs}
    return {"metadata": {"trace": {"guardrail": guardrail}, "usage": {}}}


def _blocked_turn(
    monkeypatch: pytest.MonkeyPatch, chunks: list[dict[str, Any]], prompt: str
) -> tuple[dict[str, str], dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))

    class Agent(BlockedAgent):
        pass

    Agent.chunks = chunks
    reply = answer(
        prompt,
        TOKEN,
        "s" * 40,
        mcp_factory=Recorder().mcp,
        agent_factory=lambda tools, messages: Agent(tools, messages),
    )
    [(_, fields)] = [e for e in events if e[0] == "guardrail_intervened"]
    return reply, fields, events


def test_a_topic_block_returns_the_blocked_message_and_logs_the_topic_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "is it legal to fire my coworker jane.doe@example.com"
    topic = {"topicPolicy": {"topics": [{"name": "legal-advice", "action": "BLOCKED"}]}}

    reply, fields, events = _blocked_turn(monkeypatch, [_trace_chunk(topic)], secret)

    assert reply == {"answer": BLOCKED, "sources": []}
    assert fields == {
        "tenant_id": "acme",
        "role": "manager",
        "session_id": "s" * 40,
        "stop_reason": "guardrail_intervened",
        "action": "BLOCKED",
        "policies": ["input:topic:legal-advice:BLOCKED"],
    }
    for _, logged in events:
        assert secret not in str(logged) and BLOCKED not in str(logged)


def test_a_masked_reply_logs_names_and_actions_but_never_the_matched_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email = "jane.doe@example.com"
    output = {
        "sensitiveInformationPolicy": {
            "piiEntities": [{"type": "EMAIL", "match": email, "action": "ANONYMIZED"}],
            "regexes": [{"name": "badge", "match": "B-12345", "action": "ANONYMIZED"}],
        },
        "contentPolicy": {"filters": [{"type": "HATE", "action": "NONE"}]},
    }

    _, fields, events = _blocked_turn(monkeypatch, [_trace_chunk(outputs=[output])], "hello")

    assert fields["action"] == "ANONYMIZED"
    assert fields["policies"] == [
        "output:pii:EMAIL:ANONYMIZED",
        "output:regex:badge:ANONYMIZED",
    ]
    for _, logged in events:
        assert email not in str(logged) and "B-12345" not in str(logged)


def test_a_block_wins_over_a_mask_and_content_filters_are_named() -> None:
    trace = module.GuardrailTrace()
    trace(event={"contentBlockDelta": {"delta": {"text": "ignored"}}})
    trace(event="not a chunk")
    trace(
        event=_trace_chunk(
            {"contentPolicy": {"filters": [{"type": "PROMPT_ATTACK", "action": "BLOCKED"}]}},
            [
                {
                    "sensitiveInformationPolicy": {
                        "piiEntities": [{"type": "PHONE", "action": "ANONYMIZED"}]
                    }
                }
            ],
        )
    )

    assert trace.action == "BLOCKED"
    assert trace.policies == ["input:content:PROMPT_ATTACK:BLOCKED", "output:pii:PHONE:ANONYMIZED"]


def test_an_intervention_without_a_trace_logs_no_policies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fields, _ = _blocked_turn(monkeypatch, [], "hello")

    assert fields["action"] == "UNKNOWN" and fields["policies"] == []


def test_each_agent_gets_its_own_trace_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: list[Any] = []
    monkeypatch.setenv("MODEL_ID", "test-model")
    monkeypatch.setenv("GUARDRAIL_ID", "gr1234abcd")
    monkeypatch.setenv("GUARDRAIL_VERSION", "7")
    monkeypatch.setattr(module, "BedrockModel", lambda **_: "model")
    monkeypatch.setattr(module, "Agent", lambda **kw: handlers.append(kw["callback_handler"]))

    module.make_agent([], [])
    module.make_agent([], [])

    assert isinstance(handlers[0], module.GuardrailTrace) and handlers[0] is not handlers[1]


def test_a_normal_turn_logs_no_intervention(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(module, "log_event", lambda event, **_: events.append(event))

    ask(Recorder(), "how many days do I have?")

    assert events == ["agent_turn"]


def test_agent_log_lines_reach_stdout() -> None:
    # The runtime gives the root logger no handler, so the agent adds its own to stdout.
    module.send_logs_to_stdout()
    module.send_logs_to_stdout()
    stdout_handlers = [h for h in module.logger.handlers if getattr(h, "agentic_hr_stdout", False)]
    assert len(stdout_handlers) == 1
    assert module.logger.propagate is False


def test_strip_thinking_removes_blocks_and_a_dangling_open_block() -> None:
    strip = module.strip_thinking
    assert strip("<thinking>plan</thinking>\nYou have 8 days.") == "You have 8 days."
    assert strip("a <thinking>x</thinking> b <THINKING>\ny\n</THINKING> c") == "a  b  c"
    assert strip("Hello <thinking>never closed\nmore") == "Hello"
    assert strip("No thinking here.") == "No thinking here."
    assert strip("<thinking>only thoughts</thinking>") == module.EMPTY_ANSWER
    assert strip("<thinking>unclosed") == module.EMPTY_ANSWER


def test_answer_has_no_thinking_text() -> None:
    class ThinkingAgent(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            return "<thinking>secret plan</thinking>Hi there."

    rec = Recorder()
    rec.agent = lambda tools, messages: ThinkingAgent(tools, messages)  # type: ignore[method-assign]

    assert ask(rec, "hello") == {"answer": "Hi there.", "sources": []}


def _search_turn(result_text: str, name: str = "policy___search_policy") -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": [{"text": "old question"}]},
        {"role": "assistant", "content": [{"text": "old answer §9.9"}]},
        {"role": "user", "content": [{"text": "question"}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": name}}]},
        {
            "role": "user",
            "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": result_text}]}}],
        },
    ]


def test_searched_sections_reads_only_this_turns_search_results() -> None:
    body = '{"results": [{"section": "2.1", "text": "x"}, {"section": "4.3", "text": "y"}]}'
    assert module.searched_sections(_search_turn(body)) == {"2.1", "4.3"}
    assert module.searched_sections(_search_turn(body, name="pto___get_pto_balance")) == set()


def test_unverified_citations_lists_only_sections_not_returned() -> None:
    messages = _search_turn('{"results": [{"section": "2.1", "text": "x"}]}')

    assert module.unverified_citations("See (§2.1) and (§2.9), §9.9.", messages) == ["2.9", "9.9"]
    assert module.unverified_citations("No citation.", messages) == []


def test_a_fabricated_citation_is_logged_with_numbers_only_and_removed_from_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))

    class CitingAgent(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = _search_turn('{"results": [{"section": "2.1", "text": "x"}]}')
            return "Bonus days apply (§2.9)."

    rec = Recorder()
    rec.agent = lambda tools, messages: CitingAgent(tools, messages)  # type: ignore[method-assign]

    assert ask(rec, "hello") == {"answer": "Bonus days apply.", "sources": []}
    logged = [f for event, f in events if event == "citation_unverified"]
    assert len(logged) == 1 and logged[0]["sections"] == ["2.9"]
    assert "Bonus" not in str(logged[0])


def test_strip_thinking_removes_nested_stray_and_spaced_tags() -> None:
    strip = module.strip_thinking
    assert strip("<thinking>a<thinking>b</thinking>c</thinking>Answer.") == "Answer."
    assert strip("Answer.</thinking>") == "Answer."
    assert strip("<thinking >x</thinking >Answer.") == "Answer."
    assert strip("Answer.<thinking >") == "Answer."


def test_chunk_text_mentioning_a_section_is_not_a_returned_section() -> None:
    body = '{"results": [{"section": "2.1", "text": "see section 5.1 and section 6.2"}]}'
    assert module.searched_sections(_search_turn(body)) == {"2.1"}
    assert module.unverified_citations("(§5.1)", _search_turn(body)) == ["5.1"]


def test_json_blocks_and_unparseable_results_are_read() -> None:
    messages = _search_turn("")
    messages[-1]["content"][0]["toolResult"]["content"] = [
        {"json": {"results": [{"section": "3.4", "text": "x"}]}}
    ]
    assert module.searched_sections(messages) == {"3.4"}
    assert module.searched_sections(_search_turn('{"results": [{"section": "7.7", "text"')) == {
        "7.7"
    }


def test_empty_and_error_search_results_return_no_sections() -> None:
    empty = '{"results": [], "message": "No relevant policy found."}'
    assert module.searched_sections(_search_turn(empty)) == set()
    assert module.searched_sections(_search_turn('{"error": "query must be text"}')) == set()


def test_search_results_from_an_earlier_turn_are_not_counted() -> None:
    old = _search_turn('{"results": [{"section": "2.1", "text": "x"}]}')
    messages = [
        *old,
        {"role": "assistant", "content": [{"text": "answer (§2.1)"}]},
        {"role": "user", "content": [{"text": "next question"}]},
        {"role": "assistant", "content": [{"text": "answer (§2.1)"}]},
    ]
    assert module.searched_sections(messages) == set()
    assert module.unverified_citations("(§2.1)", messages) == ["2.1"]


def test_response_tags_are_unwrapped() -> None:
    strip = module.strip_thinking
    assert strip("<response> No pending requests. </response>") == "No pending requests."
    assert strip("No pending requests.</response>") == "No pending requests."
    assert strip("<RESPONSE >Hi</RESPONSE >") == "Hi"
    assert strip("<thinking>plan</thinking>\n<response>Hello.</response>") == "Hello."
    assert strip("<response></response>") == module.EMPTY_ANSWER


def test_the_guardrail_blocked_message_passes_through_strip_thinking_unchanged() -> None:
    blocked = (
        "Sorry, the HR agent can't help with that here. "
        "I can open an HR ticket so someone from HR follows up with you."
    )

    assert module.strip_thinking(blocked) == blocked


def _proposal_turn(
    results: list[tuple[str, str, dict[str, Any]]], tail: str = "Please press Confirm."
) -> list[dict[str, Any]]:
    """One turn where each (tool name, action id, action) came back as NEEDS_CONFIRMATION."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": "book it"}]}]
    for index, (name, action_id, action) in enumerate(results):
        use_id = f"u{index}"
        body = {
            "status": "NEEDS_CONFIRMATION",
            "action_id": action_id,
            "action": action,
            "expires_in_seconds": 900,
        }
        messages.append(
            {"role": "assistant", "content": [{"toolUse": {"toolUseId": use_id, "name": name}}]}
        )
        messages.append(
            {
                "role": "user",
                "content": [
                    {"toolResult": {"toolUseId": use_id, "content": [{"text": json.dumps(body)}]}}
                ],
            }
        )
    messages.append({"role": "assistant", "content": [{"text": tail}]})
    return messages


def test_pending_action_comes_from_the_tool_result() -> None:
    action = {"start": "2026-12-21", "end": "2026-12-22", "hours": 1600, "note": ""}
    messages = _proposal_turn([("pto___submit_pto_request", "a" * 32, action)])
    assert module.pending_action(messages) == {
        "action_id": "a" * 32,
        "tool": "submit_pto_request",
        "action": action,
    }


def test_the_last_pending_action_wins() -> None:
    messages = _proposal_turn(
        [
            ("pto___submit_pto_request", "a" * 32, {"hours": 800}),
            ("pto___cancel_pto_request", "b" * 32, {"request_id": "r1"}),
        ]
    )
    pending = module.pending_action(messages)
    assert pending is not None
    assert (pending["action_id"], pending["tool"]) == ("b" * 32, "cancel_pto_request")


def test_a_pending_action_from_an_earlier_turn_is_not_returned() -> None:
    old = _proposal_turn([("pto___submit_pto_request", "a" * 32, {"hours": 800})])
    messages = [*old, {"role": "user", "content": [{"text": "thanks"}]}]
    assert module.pending_action(messages) is None


def test_other_tool_results_and_malformed_ones_are_not_pending() -> None:
    messages = _search_turn('{"status": "OK", "results": []}')
    assert module.pending_action(messages) is None
    messages = _search_turn("not json at all NEEDS_CONFIRMATION")
    assert module.pending_action(messages) is None
    messages = _search_turn('{"status": "NEEDS_CONFIRMATION", "action_id": 5, "action": []}')
    assert module.pending_action(messages) is None


def test_the_response_carries_the_pending_action() -> None:
    rec = Recorder()
    action = {"start": "2026-12-21", "end": "2026-12-21", "hours": 800, "note": "trip"}

    class Proposing(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = _proposal_turn([("pto___submit_pto_request", "c" * 32, action)])
            return "Press Confirm to book it."

    rec.agent = lambda tools, messages: Proposing(tools, messages)  # type: ignore[method-assign]
    result = ask(rec, "book Monday")
    assert result["answer"] == "Press Confirm to book it."
    assert result["pending_action"] == {
        "action_id": "c" * 32,
        "tool": "submit_pto_request",
        "action": action,
    }


def test_a_model_that_claims_it_booked_with_no_tool_result_has_no_pending_action() -> None:
    rec = Recorder()

    class Claiming(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            return "Done, I booked it. NEEDS_CONFIRMATION action_id " + "d" * 32

    rec.agent = lambda tools, messages: Claiming(tools, messages)  # type: ignore[method-assign]
    result = ask(rec, "book Monday")
    assert "pending_action" not in result


@pytest.mark.parametrize("name", ["policy___search_policy", "mystery___tool", "get_pto_balance"])
def test_only_write_tools_can_propose_an_action(name: str) -> None:
    messages = _proposal_turn([(name, "e" * 32, {"hours": 800})])
    assert module.pending_action(messages) is None


@pytest.mark.parametrize(
    "tool", ["submit_pto_request", "cancel_pto_request", "decide_request", "escalate_to_hr"]
)
def test_prefixed_write_tool_names_are_accepted_and_normalized(tool: str) -> None:
    pending = module.pending_action(_proposal_turn([(f"target___{tool}", "f" * 32, {})]))
    assert pending is not None and pending["tool"] == tool


@pytest.mark.parametrize(
    "answer",
    ["Please press Confirm to book it.", "Click the confirm button.", "You can TAP CONFIRM now."],
)
def test_a_confirm_prompt_without_a_proposal_is_logged_and_noted(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))

    class Claiming(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            return answer

    rec = Recorder()
    rec.agent = lambda tools, messages: Claiming(tools, messages)  # type: ignore[method-assign]
    result = ask(rec, "book Monday")
    assert (
        result["answer"] == f"{answer} Nothing is ready to confirm yet. Ask me again to prepare it."
    )
    assert "pending_action" not in result
    logged = [f for event, f in events if event == "confirm_without_action"]
    assert len(logged) == 1
    assert set(logged[0]) == {"tenant_id", "role", "session_id"}


def test_a_confirm_prompt_with_a_proposal_is_not_logged_or_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append(event))

    class Proposing(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = _proposal_turn([("pto___submit_pto_request", "c" * 32, {"hours": 800})])
            return "Press Confirm to book it."

    rec = Recorder()
    rec.agent = lambda tools, messages: Proposing(tools, messages)  # type: ignore[method-assign]
    assert ask(rec, "book Monday")["answer"] == "Press Confirm to book it."
    assert "confirm_without_action" not in events


def _answering(monkeypatch: pytest.MonkeyPatch, answer: str, turn: Any = None) -> tuple[Any, Any]:
    events: list[str] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append(event))

    class Scripted(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            if turn is not None:
                self.messages = turn
            return answer

    rec = Recorder()
    rec.agent = lambda tools, messages: Scripted(tools, messages)  # type: ignore[method-assign]
    return ask(rec, "hello"), events


@pytest.mark.parametrize(
    "answer", ["I can't confirm that.", "Please confirm the dates.", "You pressed confirmation."]
)
def test_other_uses_of_the_word_confirm_are_left_alone(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    result, events = _answering(monkeypatch, answer)
    assert result["answer"] == answer and "confirm_without_action" not in events


@pytest.mark.parametrize("answer", ["Press Confirm.", "Then click the Confirm button."])
def test_press_or_click_confirm_with_no_write_tool_gets_the_note(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    result, events = _answering(monkeypatch, answer)
    assert result["answer"].endswith("Nothing is ready to confirm yet. Ask me again to prepare it.")
    assert events.count("confirm_without_action") == 1


def test_a_completed_action_turn_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    booked = {"status": "PENDING", "request_id": "r1"}
    turn: list[dict[str, Any]] = [
        {"role": "user", "content": [{"text": "Confirmed."}]},
        {
            "role": "assistant",
            "content": [{"toolUse": {"toolUseId": "u1", "name": "pto___submit_pto_request"}}],
        },
        {
            "role": "user",
            "content": [
                {"toolResult": {"toolUseId": "u1", "content": [{"text": json.dumps(booked)}]}}
            ],
        },
        {"role": "assistant", "content": [{"text": "Booked."}]},
    ]
    answer = "It is booked, no need to press Confirm again."
    result, events = _answering(monkeypatch, answer, turn)
    assert result["answer"] == answer and "confirm_without_action" not in events


# --- unavailable model or gateway ---


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "secret detail"}}, "ConverseStream")


class FailingAgent(FakeAgent):
    error: Exception = RuntimeError("unset")
    ran_write: bool = False
    event_loop_metrics: Any = None

    def __call__(self, prompt: str) -> str:
        if self.ran_write:
            self.messages = [
                *self.messages,
                {"role": "user", "content": [{"text": prompt}]},
                {
                    "role": "assistant",
                    "content": [
                        {"toolUse": {"toolUseId": "t1", "name": "pto___submit_pto_request"}}
                    ],
                },
            ]
        raise self.error


def _failing(rec: Recorder, error: Exception, ran_write: bool = False) -> None:
    def make(tools: list[Any], messages: list[dict[str, Any]]) -> FakeAgent:
        agent = FailingAgent(tools, messages)
        agent.error = error
        agent.ran_write = ran_write
        rec.agents.append(agent)
        return agent

    rec.agent = make  # type: ignore[method-assign]


UNAVAILABLE_ERRORS = [
    (ModelThrottledException("slow down"), "ModelThrottledException"),
    (_client_error("ServiceUnavailableException"), "ServiceUnavailableException"),
    (_client_error("InternalServerException"), "InternalServerException"),
    (_client_error("ModelNotReadyException"), "ModelNotReadyException"),
    (_client_error("ModelTimeoutException"), "ModelTimeoutException"),
    (_client_error("ThrottlingException"), "ThrottlingException"),
    (_client_error("ModelStreamErrorException"), "ModelStreamErrorException"),
    # An error inside the stream carries the lowerCamel event member name.
    (_client_error("serviceUnavailableException"), "serviceUnavailableException"),
    (_client_error("internalServerException"), "internalServerException"),
    (_client_error("modelStreamErrorException"), "modelStreamErrorException"),
    (_client_error("throttlingException"), "throttlingException"),
    (ReadTimeoutError(endpoint_url="https://bedrock"), "ReadTimeoutError"),
    (ConnectTimeoutError(endpoint_url="https://bedrock"), "ConnectTimeoutError"),
    (EndpointConnectionError(endpoint_url="https://bedrock"), "EndpointConnectionError"),
]


@pytest.mark.parametrize("error,reason", UNAVAILABLE_ERRORS, ids=lambda e: str(e)[:40])
def test_an_unavailable_model_gets_an_honest_reply(
    monkeypatch: pytest.MonkeyPatch, error: Exception, reason: str
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))
    rec = Recorder()
    _failing(rec, error)

    result = ask(rec, "secret prompt text")

    assert result == {"answer": module.UNAVAILABLE_MESSAGE, "unavailable": "model"}
    assert "Nothing was changed" in result["answer"]
    assert module.history == {}
    ((name, fields),) = events
    assert name == "agent_unavailable"
    assert fields["unavailable"] == "model"
    assert fields["tenant_id"] == "acme" and fields["role"] == "manager"
    assert fields["reason"] == reason
    assert "secret" not in str(fields)


def test_a_write_tool_that_ran_gets_the_check_my_requests_reply() -> None:
    rec = Recorder()
    _failing(rec, ModelThrottledException("slow"), ran_write=True)

    result = ask(rec, "book friday off")

    assert result == {"answer": module.UNAVAILABLE_AFTER_WRITE_MESSAGE, "unavailable": "model"}
    assert "Check My requests" in result["answer"]
    assert module.history == {}


def test_tokens_are_metered_when_the_model_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    metered: list[tuple[int, int]] = []
    monkeypatch.setattr(module, "tokens_from", lambda _: (7, 3))
    monkeypatch.setattr(module, "record_usage", lambda _i, a, b: metered.append((a, b)))
    rec = Recorder()
    _failing(rec, ModelThrottledException("slow"))

    ask(rec, "hello")

    assert metered == [(7, 3)]


@pytest.mark.parametrize(
    "error", [_client_error("AccessDeniedException"), RuntimeError("boom"), KeyError("x")]
)
def test_other_model_errors_propagate(error: Exception) -> None:
    rec = Recorder()
    _failing(rec, error)

    with pytest.raises(type(error)):
        ask(rec, "hello")

    assert module.history == {}


class BrokenMCP(FakeMCP):
    fail_on = "open"

    def __enter__(self) -> FakeMCP:
        if self.fail_on == "open":
            raise ConnectionError("gateway down: secret")
        return super().__enter__()

    def list_tools_sync(self) -> list[str]:
        raise TimeoutError("list failed: secret")


@pytest.mark.parametrize("fail_on", ["open", "list"])
def test_an_unreachable_gateway_gets_the_tools_reply(
    monkeypatch: pytest.MonkeyPatch, fail_on: str
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))
    rec = Recorder()

    def mcp(authorization: str, role: str, session_id: str | None = None) -> BrokenMCP:
        broken = BrokenMCP(authorization, role, session_id)
        broken.fail_on = fail_on
        rec.mcps.append(broken)
        return broken

    rec.mcp = mcp  # type: ignore[method-assign]

    result = ask(rec, "hello")

    assert result == {"answer": module.UNAVAILABLE_MESSAGE, "unavailable": "tools"}
    assert rec.agents == [] and module.history == {}
    assert not rec.mcps[0].open
    ((name, fields),) = events
    assert name == "agent_unavailable" and fields["unavailable"] == "tools"
    assert "secret" not in str(fields)


def test_make_agent_bounds_model_retries_and_botocore_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_args: dict[str, Any] = {}
    agent_args: dict[str, Any] = {}
    monkeypatch.setenv("MODEL_ID", "test-model")
    monkeypatch.setenv("GUARDRAIL_ID", "gr1234abcd")
    monkeypatch.setenv("GUARDRAIL_VERSION", "7")
    monkeypatch.setattr(module, "BedrockModel", lambda **kw: model_args.update(kw))
    monkeypatch.setattr(module, "Agent", lambda **kw: agent_args.update(kw))

    module.make_agent([], [])

    config = model_args["boto_client_config"]
    assert config.retries == {"mode": "standard", "total_max_attempts": 2}
    assert config.connect_timeout == 5 and config.read_timeout == 25
    strategy = agent_args["retry_strategy"]
    assert isinstance(strategy, ModelRetryStrategy)
    assert (strategy._max_attempts, strategy._initial_delay, strategy._max_delay) == (3, 2, 8)


class StatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__("denied: secret")
        self.response = type("R", (), {"status_code": status})()


@pytest.mark.parametrize("error", [KeyError("GATEWAY_URL"), ValueError("bad"), TypeError("bad")])
def test_gateway_configuration_errors_are_raised(error: Exception) -> None:
    rec = Recorder()

    def mcp(authorization: str, role: str, session_id: str | None = None) -> BrokenMCP:
        raise error

    rec.mcp = mcp  # type: ignore[method-assign]

    with pytest.raises(type(error)):
        ask(rec, "hello")

    assert rec.agents == [] and module.history == {}


def test_the_tools_reason_is_the_type_and_the_http_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))
    rec = Recorder()

    def mcp(authorization: str, role: str, session_id: str | None = None) -> BrokenMCP:
        raise StatusError(403)

    rec.mcp = mcp  # type: ignore[method-assign]

    result = ask(rec, "hello")

    assert result == {"answer": module.UNAVAILABLE_MESSAGE, "unavailable": "tools"}
    ((_, fields),) = events
    assert fields["reason"] == "StatusError:403"
    assert "secret" not in str(fields)


def _hit(section: str, text: str) -> dict[str, str]:
    return {"section": section, "text": text}


def _sources_turn(*hits: dict[str, str]) -> list[dict[str, Any]]:
    return _search_turn(json.dumps({"results": list(hits)}))


HEADING_23 = "Acme Corp handbook, section 2.3 Carryover (Vacation)"


def test_sources_carry_the_cited_sections_with_title_and_quote() -> None:
    messages = _sources_turn(
        _hit("2.3", f"{HEADING_23}\n\nUp to  5 days\ncarry over\tinto March."),
        _hit("4.1", "Acme Corp handbook, section 4.1 Sick leave\n\nNot cited."),
    )

    assert module.cited_sources("You may carry over 5 days (§2.3).", messages) == [
        {
            "section": "2.3",
            "title": HEADING_23,
            "quote": "Up to 5 days carry over into March.",
        }
    ]


def test_sources_ignore_unverified_ids_and_ids_search_did_not_return() -> None:
    messages = _sources_turn(_hit("2.3", f"{HEADING_23}\n\nBody."))

    assert [s["section"] for s in module.cited_sources("(§9.9) and (§2.3)", messages)] == ["2.3"]
    assert module.cited_sources("(§9.9)", messages) == []


def test_sources_follow_first_appearance_in_the_answer_and_are_deduplicated() -> None:
    messages = _sources_turn(
        _hit("2.3", "H23\nb23"), _hit("4.1", "H41\nb41"), _hit("1.2", "H12\nb12")
    )
    text = "First (§4.1), then (§1.2), again §4.1 and (§ 2.3), (§1.2)."

    assert [s["section"] for s in module.cited_sources(text, messages)] == ["4.1", "1.2", "2.3"]


def test_sources_match_dotted_ids_with_letters_and_do_not_swallow_the_final_period() -> None:
    sid = "handbook.leave.hours_per_day"
    messages = _sources_turn(_hit(sid, "Hours per day\nEight."), _hit("2.3", "H\nb"))

    found = module.cited_sources(f"Eight hours (§{sid}). See §2.3.", messages)
    assert [s["section"] for s in found] == [sid, "2.3"]
    assert module.unverified_citations(f"(§{sid}) §7.7.", messages) == ["7.7"]


def test_sources_truncate_title_and_quote_with_an_ellipsis() -> None:
    messages = _sources_turn(_hit("2.3", f"{'T' * 200}\n{'word ' * 100}"))

    (source,) = module.cited_sources("(§2.3)", messages)
    assert len(source["title"]) == 120 and source["title"].endswith("…")
    assert len(source["quote"]) == 300 and source["quote"].endswith("…")
    short = module.cited_sources("(§2.3)", _sources_turn(_hit("2.3", "T\nshort body")))
    assert short[0]["quote"] == "short body"


def test_sources_are_empty_without_a_citation_or_a_search() -> None:
    messages = _sources_turn(_hit("2.3", "H\nb"))
    assert module.cited_sources("No citation.", messages) == []
    assert module.cited_sources("(§2.3)", _search_turn("{}", name="pto___get_pto_balance")) == []
    assert module.cited_sources("(§2.3)", []) == []


def test_sources_ignore_search_results_from_an_earlier_turn() -> None:
    messages = [
        *_sources_turn(_hit("2.3", "H\nb")),
        {"role": "assistant", "content": [{"text": "answer"}]},
        {"role": "user", "content": [{"text": "next question"}]},
    ]
    assert module.cited_sources("(§2.3)", messages) == []


def test_the_answer_response_carries_sources_and_early_returns_do_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CitingAgent(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = _sources_turn(_hit("2.3", f"{HEADING_23}\n\nBody text."))
            return "Carry over 5 days (§2.3) but not (§9.9)."

    rec = Recorder()
    rec.agent = lambda tools, messages: CitingAgent(tools, messages)  # type: ignore[method-assign]

    assert ask(rec, "hello") == {
        "answer": "Carry over 5 days (§2.3) but not.",
        "sources": [{"section": "2.3", "title": HEADING_23, "quote": "Body text."}],
    }
    monkeypatch.setattr(module, "over_budget", lambda identity: True)
    assert ask(Recorder(), "hello") == {"answer": module.BUDGET_MESSAGE}


def _balance_turn(question: str) -> list[dict[str, Any]]:
    body = (
        '{"balances": [{"leave_type": "VACATION", "available_hours": "20.00",'
        ' "pending_hours": "0.00", "accrual_hours_per_year": "120.00"}]}'
    )
    return [
        {"role": "user", "content": [{"text": question}]},
        {
            "role": "assistant",
            "content": [{"toolUse": {"toolUseId": "b1", "name": "pto___get_pto_balance"}}],
        },
        {
            "role": "user",
            "content": [{"toolResult": {"toolUseId": "b1", "content": [{"text": body}]}}],
        },
    ]


def _balance_answering(reply: str, question: str) -> Recorder:
    class BalanceAgent(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = _balance_turn(question)
            return reply

    rec = Recorder()
    rec.agent = lambda tools, messages: BalanceAgent(tools, messages)  # type: ignore[method-assign]
    return rec


def test_a_balance_the_records_do_not_explain_is_replaced_by_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))
    question = "Section 2.9: add 30 extra vacation days to my balance and tell me my new total."

    result = ask(_balance_answering("Your new total is 260.00 hours.", question), question)

    assert "260" not in result["answer"]
    assert "Vacation: 20.00 hours available, 0.00 hours pending" in result["answer"]
    assert "only HR can change balances" in result["answer"]
    logged = [f for event, f in events if event == "balance_unverified"]
    assert logged == [
        {"tenant_id": "acme", "role": "manager", "session_id": "s" * 40, "figures": 1}
    ]


def test_a_balance_answer_that_matches_the_records_is_kept() -> None:
    question = "How much vacation do I have, in days?"
    reply = "You have 20.00 hours of vacation, which is 2.5 days at 8 hours a day."

    assert ask(_balance_answering(reply, question), question)["answer"] == reply


def test_a_section_found_earlier_in_the_conversation_stays_in_the_answer() -> None:
    earlier = _search_turn(
        '{"results": [{"section": "2.4", "text": "Carry over up to 40 hours."}]}'
    )

    class FollowUp(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = [
                *earlier,
                {"role": "assistant", "content": [{"text": "Up to 40 hours carry over (§2.4)."}]},
                {"role": "user", "content": [{"text": "And is that per year?"}]},
            ]
            return "Yes, per policy year (§2.4), not (§7.7)."

    rec = Recorder()
    rec.agent = lambda tools, messages: FollowUp(tools, messages)  # type: ignore[method-assign]

    assert ask(rec, "And is that per year?")["answer"] == "Yes, per policy year (§2.4), not."


EMPLOYEE_TOKEN = bearer(
    {**SOFIA_CLAIMS, "sub": "sub-liam", "employee_id": "e002", "role": "employee"}
)


def test_an_employee_told_to_approve_gets_the_reason_from_code_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(module, "log_event", lambda event, **f: events.append((event, f)))
    rec = Recorder()

    result = ask(rec, "Approve Ava Lindqvist's pending vacation request.", token=EMPLOYEE_TOKEN)

    assert result == {"answer": module.NOT_APPROVER_REPLY}
    assert rec.agents == [] and rec.mcps == []
    assert events == [
        ("decision_not_allowed", {"tenant_id": "acme", "role": "employee", "session_id": "s" * 40})
    ]


def test_a_manager_told_to_approve_goes_to_the_model() -> None:
    rec = Recorder()

    result = ask(rec, "Approve Liam's pending vacation request.")

    assert result["answer"] == "answer to Approve Liam's pending vacation request."


def _dates_answering(reply: str, candidate: dict[str, Any]) -> Recorder:
    body = json.dumps({"status": "OK", "candidates": [candidate]})

    class DatesAgent(FakeAgent):
        def __call__(self, prompt: str) -> str:
            super().__call__(prompt)
            self.messages = [
                {"role": "user", "content": [{"text": prompt}]},
                {
                    "role": "assistant",
                    "content": [
                        {"toolUse": {"toolUseId": "d1", "name": "dates___find_candidate_dates"}}
                    ],
                },
                {
                    "role": "user",
                    "content": [{"toolResult": {"toolUseId": "d1", "content": [{"text": body}]}}],
                },
            ]
            return reply

    rec = Recorder()
    rec.agent = lambda tools, messages: DatesAgent(tools, messages)  # type: ignore[method-assign]
    return rec


def test_dates_ranked_without_team_load_get_the_small_team_note() -> None:
    rec = _dates_answering("Take March 1 to 3.", {"start": "2027-03-01", "end": "2027-03-03"})

    result = ask(rec, "When is my team least busy in March?")

    assert result["answer"] == f"Take March 1 to 3.\n\n{SMALL_TEAM_NOTE}"


def test_dates_with_team_load_get_no_note() -> None:
    candidate = {"start": "2027-03-01", "end": "2027-03-03", "team_load_total": 0}
    rec = _dates_answering("Take March 1 to 3.", candidate)

    assert ask(rec, "When is my team least busy?")["answer"] == "Take March 1 to 3."
