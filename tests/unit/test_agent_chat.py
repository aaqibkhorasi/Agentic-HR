"""Chat command: runtime URL, session id and no secrets in the output."""

from __future__ import annotations

from typing import Any

import pytest

from agent.chat import main, new_session_id, runtime_url

ARN = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/hr_agent-AbC123"
ENV = {
    "AGENTIC_HR_RUNTIME_ARN": ARN,
    "AGENTIC_HR_USER_POOL_ID": "us-east-1_Pool",
    "AGENTIC_HR_CLIENT_ID": "web-client",
    "AGENTIC_HR_DEMO_PASSWORD": "Secret-password-123",
}


def test_runtime_url_escapes_the_arn() -> None:
    assert runtime_url(ARN) == (
        "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
        "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A111111111111%3Aruntime%2Fhr_agent-AbC123"
        "/invocations?qualifier=DEFAULT"
    )


def test_session_ids_are_long_enough_and_unique() -> None:
    first, second = new_session_id(), new_session_id()
    assert len(first) >= 33
    assert first != second


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)


def test_main_asks_and_never_prints_secrets(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_sign_in(pool: str, client: str, email: str, password: str) -> str:
        calls.append(("sign_in", pool, client, email))
        assert password == ENV["AGENTIC_HR_DEMO_PASSWORD"]
        return "header.payload.signature"

    def fake_ask(arn: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        calls.append(("ask", arn, token, prompt))
        return {"answer": "You can carry over up to 5 days (§2.3)."}

    code = main(
        ["sofia.marquez@acme.example", "carryover?"], sign_in_fn=fake_sign_in, ask_fn=fake_ask
    )

    out = capsys.readouterr()
    assert code == 0
    assert "You can carry over up to 5 days (§2.3)." in out.out
    assert calls == [
        ("sign_in", "us-east-1_Pool", "web-client", "sofia.marquez@acme.example"),
        ("ask", ARN, "header.payload.signature", "carryover?"),
    ]
    for secret in ("header.payload.signature", ENV["AGENTIC_HR_DEMO_PASSWORD"]):
        assert secret not in out.out + out.err


def test_main_reports_errors(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(
        ["a@acme.example", "hi"], sign_in_fn=lambda *a: "t", ask_fn=lambda *a: {"error": "HTTP 401"}
    )

    assert code == 1
    assert "error: HTTP 401" in capsys.readouterr().out


def test_main_needs_the_password(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENTIC_HR_DEMO_PASSWORD")

    assert main(["a@acme.example", "hi"], sign_in_fn=lambda *a: "t", ask_fn=lambda *a: {}) == 2
    assert "AGENTIC_HR_DEMO_PASSWORD" in capsys.readouterr().err
