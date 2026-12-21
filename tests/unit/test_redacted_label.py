"""A blocked prompt stays redacted in the history but names the denied topic it hit."""

from __future__ import annotations

from typing import Any

from agent.app import BLOCKED_TOPIC_LABELS, REDACTED_INPUT, label_redacted_input


def _history(*texts: tuple[str, str]) -> list[Any]:
    return [{"role": role, "content": [{"text": text}]} for role, text in texts]


def test_the_last_redacted_prompt_names_the_denied_topic() -> None:
    messages = _history(
        ("user", "Book June 21 and 22"),
        ("assistant", "Sent to your manager."),
        ("user", REDACTED_INPUT),
        ("assistant", "Sorry, the HR agent can't help with that here."),
    )
    out = label_redacted_input(messages, ["input:topic:others-personal-data:BLOCKED"])
    assert out[2]["content"][0]["text"] == ("[User input redacted: a privacy question.]")
    assert out[0] == messages[0] and out[3] == messages[3]
    assert messages[2]["content"][0]["text"] == REDACTED_INPUT  # input list is not changed


def test_every_denied_topic_has_a_label_and_none_hold_user_words() -> None:
    assert set(BLOCKED_TOPIC_LABELS) == {"legal-advice", "medical-advice", "others-personal-data"}
    for label in BLOCKED_TOPIC_LABELS.values():
        assert label.startswith("a ") and label.endswith("question")
        # Never close to the denied topics' own wording, which the output guardrail blocks.
        assert "personal data" not in label and "advice" not in label


def test_unknown_or_output_policies_leave_the_history_alone() -> None:
    messages = _history(("user", REDACTED_INPUT))
    assert label_redacted_input(messages, ["input:content:PROMPT_ATTACK:BLOCKED"]) == messages
    assert label_redacted_input(messages, []) == messages


def test_only_the_most_recent_user_message_is_looked_at() -> None:
    messages = _history(("user", REDACTED_INPUT), ("assistant", "No."), ("user", "Thanks"))
    assert label_redacted_input(messages, ["input:topic:medical-advice:BLOCKED"]) == messages


def test_an_output_block_notes_the_refused_topic_on_the_refusal() -> None:
    messages = _history(
        ("user", "Book July 12 and 13"),
        ("assistant", "Sent to your manager."),
        ("user", "What is Yuki's balance?"),
        ("assistant", "Sorry, the HR agent can't help with that here."),
    )
    out = label_redacted_input(messages, ["output:topic:others-personal-data:BLOCKED"])
    assert out[:3] == messages[:3]
    assert out[3]["content"] == [
        {"text": "Sorry, the HR agent can't help with that here."},
        {"text": "[Refused topic, for an HR ticket if asked: a privacy question.]"},
    ]
