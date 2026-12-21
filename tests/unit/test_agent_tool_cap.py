"""The per-turn tool-call cap: the ninth call is not run and the turn ends with a fixed answer."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from strands.hooks import BeforeModelCallEvent, BeforeToolCallEvent, HookRegistry

import agent.app as module
from agent.app import MAX_TOOL_CALLS, TOOL_CAP_MESSAGE, ToolCallCap, answer
from tests.unit.test_agent_app import SOFIA_CLAIMS, TOKEN, FakeMCP, QuietTable, Recorder  # noqa: F401


def tool_event() -> Any:
    return SimpleNamespace(cancel_tool=False)


def model_event() -> Any:
    return SimpleNamespace(cancel=False)


def test_the_cap_is_eight() -> None:
    assert MAX_TOOL_CALLS == 8


def test_calls_up_to_the_cap_run_and_the_next_is_cancelled() -> None:
    cap = ToolCallCap()
    for _ in range(MAX_TOOL_CALLS):
        event = tool_event()
        cap.before_tool(event)
        assert event.cancel_tool is False
    assert not cap.tripped

    extra = tool_event()
    cap.before_tool(extra)
    assert extra.cancel_tool == TOOL_CAP_MESSAGE
    assert cap.tripped
    assert cap.calls == MAX_TOOL_CALLS


def test_the_model_is_not_called_again_once_the_cap_is_reached() -> None:
    cap = ToolCallCap()
    before = model_event()
    cap.before_model(before)
    assert before.cancel is False

    for _ in range(MAX_TOOL_CALLS):
        cap.before_tool(tool_event())
    after = model_event()
    cap.before_model(after)
    assert after.cancel == TOOL_CAP_MESSAGE
    assert cap.tripped


def test_it_registers_on_the_strands_hook_registry() -> None:
    registry = HookRegistry()
    registry.add_hook(ToolCallCap())
    assert registry.has_callbacks()
    assert BeforeToolCallEvent in registry._registered_callbacks
    assert BeforeModelCallEvent in registry._registered_callbacks


class CappedAgent:
    def __init__(self, tools: list[Any], messages: list[dict[str, Any]]) -> None:
        self.messages = messages
        self.tool_cap = ToolCallCap()

    def __call__(self, prompt: str) -> str:
        for _ in range(MAX_TOOL_CALLS + 2):
            self.tool_cap.before_tool(tool_event())
        self.tool_cap.before_model(model_event())
        self.messages = [
            *self.messages,
            {"role": "user", "content": [{"text": prompt}]},
            {"role": "assistant", "content": [{"text": TOOL_CAP_MESSAGE}]},
        ]
        return TOOL_CAP_MESSAGE


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    module.history.clear()
    monkeypatch.setattr("tools.shared.usage.usage_table", lambda identity: QuietTable())


def test_a_capped_turn_answers_with_the_fixed_message_and_logs_the_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rec = Recorder()
    with caplog.at_level("INFO", logger="agentic_hr"):
        result = answer(
            "please do many things", TOKEN, "s" * 40, mcp_factory=rec.mcp, agent_factory=CappedAgent
        )
    assert result["answer"] == TOOL_CAP_MESSAGE
    events = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    caps = [e for e in events if e.get("event") == "tool_call_cap"]
    assert len(caps) == 1
    assert caps[0]["tool_calls"] == MAX_TOOL_CALLS
    assert "please do many things" not in json.dumps(caps[0])
