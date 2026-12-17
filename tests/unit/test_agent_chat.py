"""Chat command: endpoint choice, session id and no secrets in the output."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from typing import Any

import pytest

from agent.chat import SESSION_HEADER, ask, endpoint, main, new_session_id, runtime_url

ARN = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/hr_agent-AbC123"
API_URL = "https://abc123.execute-api.us-east-1.amazonaws.com/chat"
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


def test_endpoint_prefers_the_api() -> None:
    assert endpoint(API_URL, ARN) == API_URL
    assert endpoint(None, ARN) == runtime_url(ARN)
    assert endpoint("", ARN) == runtime_url(ARN)


def test_endpoint_needs_a_target() -> None:
    with pytest.raises(ValueError, match="api url or runtime arn"):
        endpoint(None, None)


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def test_ask_posts_the_token_prompt_and_session(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[urllib.request.Request] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        seen.append(request)
        return FakeResponse(json.dumps({"answer": "hi"}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert ask(API_URL, "tok", "s" * 40, "carryover?") == {"answer": "hi"}
    (request,) = seen
    assert request.full_url == API_URL
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer tok"
    assert request.get_header(SESSION_HEADER.capitalize()) == "s" * 40
    assert request.data == json.dumps({"prompt": "carryover?"}).encode()


def test_ask_returns_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        raise urllib.error.HTTPError(API_URL, 401, "Unauthorized", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert ask(API_URL, "tok", "s" * 40, "hi") == {"error": "HTTP 401"}


def test_session_ids_are_long_enough_and_unique() -> None:
    first, second = new_session_id(), new_session_id()
    assert len(first) >= 33
    assert first != second


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTIC_HR_API_URL", raising=False)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)


def test_main_asks_and_never_prints_secrets(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_sign_in(pool: str, client: str, email: str, password: str) -> str:
        calls.append(("sign_in", pool, client, email))
        assert password == ENV["AGENTIC_HR_DEMO_PASSWORD"]
        return "header.payload.signature"

    def fake_ask(url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        calls.append(("ask", url, token, prompt))
        return {"answer": "You can carry over up to 5 days (§2.3)."}

    code = main(
        ["sofia.marquez@acme.example", "carryover?"], sign_in_fn=fake_sign_in, ask_fn=fake_ask
    )

    out = capsys.readouterr()
    assert code == 0
    assert "You can carry over up to 5 days (§2.3)." in out.out
    assert calls == [
        ("sign_in", "us-east-1_Pool", "web-client", "sofia.marquez@acme.example"),
        ("ask", runtime_url(ARN), "header.payload.signature", "carryover?"),
    ]
    for secret in ("header.payload.signature", ENV["AGENTIC_HR_DEMO_PASSWORD"]):
        assert secret not in out.out + out.err


def test_main_goes_through_the_api_when_it_has_the_url(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTIC_HR_API_URL", API_URL)
    urls: list[str] = []

    def fake_ask(url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        urls.append(url)
        return {"answer": "ok"}

    assert main(["a@acme.example", "hi"], sign_in_fn=lambda *a: "t", ask_fn=fake_ask) == 0
    assert urls == [API_URL]


def test_main_needs_an_api_url_or_a_runtime_arn(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENTIC_HR_RUNTIME_ARN")

    with pytest.raises(SystemExit):
        main(["a@acme.example", "hi"], sign_in_fn=lambda *a: "t", ask_fn=lambda *a: {})
    assert "--api-url or --runtime-arn" in capsys.readouterr().err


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
