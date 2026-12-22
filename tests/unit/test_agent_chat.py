"""Chat command: endpoint choice, session id and no secrets in the output."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from typing import Any

import pytest

from agent.chat import (
    SESSION_HEADER,
    ask,
    confirm_action,
    describe_action,
    endpoint,
    main,
    new_session_id,
    print_sources,
    runtime_url,
)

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
    status = 200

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


def test_ask_tries_a_502_again_then_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.HTTPError(API_URL, 502, "Bad Gateway", {}, None)  # type: ignore[arg-type]
        return FakeResponse(json.dumps({"answer": "hi"}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("agent.chat.time.sleep", lambda _: None)
    assert ask(API_URL, "tok", "s" * 40, "hi") == {"answer": "hi"}
    assert len(calls) == 3

    calls.clear()

    def always_502(request: urllib.request.Request, timeout: float) -> FakeResponse:
        calls.append(1)
        raise urllib.error.HTTPError(API_URL, 502, "Bad Gateway", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", always_502)
    assert ask(API_URL, "tok", "s" * 40, "hi") == {"error": "HTTP 502"}
    assert len(calls) == 3


def test_ask_does_not_retry_other_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        calls.append(1)
        raise urllib.error.HTTPError(API_URL, 503, "Unavailable", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert ask(API_URL, "tok", "s" * 40, "hi") == {"error": "HTTP 503"}
    assert len(calls) == 1


def test_warm_sends_an_empty_prompt_and_reports_ready(
    env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts: list[str] = []

    def fake_ask(url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        prompts.append(prompt)
        return {"error": "prompt must be text of 1 to 4000 characters"}

    code = main(["a@b.example", "--warm"], sign_in_fn=lambda *_: "tok", ask_fn=fake_ask)
    assert code == 0
    assert prompts == [""]
    assert "ready" in capsys.readouterr().out


def test_warm_fails_while_the_endpoint_returns_http_errors(
    env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["a@b.example", "--warm"],
        sign_in_fn=lambda *_: "tok",
        ask_fn=lambda *_: {"error": "HTTP 502"},
    )
    assert code == 1
    assert "not ready" in capsys.readouterr().out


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


PENDING = {
    "action_id": "a" * 32,
    "tool": "submit_pto_request",
    "action": {"start": "2026-12-21", "end": "2026-12-22", "hours": 1600, "note": "trip"},
}


class Script:
    """A fake chat API: a first reply with a pending action, then whatever follows."""

    def __init__(self, confirm_status: int = 200) -> None:
        self.asked: list[tuple[str, str]] = []
        self.confirmed: list[tuple[str, str, str]] = []
        self.confirm_status = confirm_status

    def sign_in(self, pool: str, client: str, email: str, password: str) -> str:
        return "header.payload.signature"

    def ask(self, url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        self.asked.append((session, prompt))
        if prompt == "Confirmed.":
            return {"answer": "Booked."}
        return {"answer": "Press Confirm.", "pending_action": PENDING}

    def confirm(self, api_url: str, token: str, action_id: str) -> int:
        self.confirmed.append((api_url, token, action_id))
        return self.confirm_status


def run_chat(script: Script, answers: list[str], *extra: str) -> tuple[int, list[str]]:
    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return answers.pop(0)

    code = main(
        ["sofia.marquez@acme.example", "book it", "--api-url", "https://api.example", *extra],
        sign_in_fn=script.sign_in,
        ask_fn=script.ask,
        confirm_fn=script.confirm,
        input_fn=fake_input,
    )
    return code, prompts


def test_a_yes_confirms_then_sends_confirmed_in_the_same_session(
    env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    script = Script()
    code, prompts = run_chat(script, ["y"])

    out = capsys.readouterr()
    assert code == 0
    assert prompts == ["Confirm? [y/N] "]
    assert script.confirmed == [("https://api.example", "header.payload.signature", "a" * 32)]
    assert [p for _, p in script.asked] == ["book it", "Confirmed."]
    assert len({s for s, _ in script.asked}) == 1
    assert "hours: 16" in out.out and "1600" not in out.out
    assert "Booked." in out.out
    assert "header.payload.signature" not in out.out + out.err


def test_a_no_does_not_confirm(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    script = Script()
    code, _ = run_chat(script, [""])
    assert code == 0
    assert script.confirmed == []
    assert [p for _, p in script.asked] == ["book it"]
    assert "Not confirmed" in capsys.readouterr().out


def test_no_input_at_the_confirm_prompt_does_not_confirm(
    env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    script = Script()

    def no_terminal(prompt: str) -> str:
        raise EOFError

    code = main(
        ["sofia.marquez@acme.example", "book it", "--api-url", "https://api.example"],
        sign_in_fn=script.sign_in,
        ask_fn=script.ask,
        confirm_fn=script.confirm,
        input_fn=no_terminal,
    )
    assert code == 0
    assert script.confirmed == []
    assert "Not confirmed" in capsys.readouterr().out


def test_yes_flag_confirms_without_asking(env: None) -> None:
    script = Script()
    code, prompts = run_chat(script, [], "--yes")
    assert code == 0
    assert prompts == []
    assert [p for _, p in script.asked] == ["book it", "Confirmed."]


def test_a_404_says_the_action_expired(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    script = Script(confirm_status=404)
    code, _ = run_chat(script, ["y"])
    assert code == 0
    assert [p for _, p in script.asked] == ["book it"]
    assert "expired or was already used" in capsys.readouterr().out


def test_other_confirm_errors_are_reported(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    run_chat(Script(confirm_status=400), ["y"])
    assert "Could not confirm (HTTP 400)" in capsys.readouterr().out


def test_describe_action_shows_hours_not_hundredths() -> None:
    text = describe_action(PENDING)
    assert "submit pto request" in text
    assert "hours: 16" in text
    assert "hours: 12.5" in describe_action({"tool": "t", "action": {"hours": 1250}})


def test_without_an_api_url_it_cannot_confirm(
    env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    script = Script()
    code = main(
        ["sofia.marquez@acme.example", "book it"],
        sign_in_fn=script.sign_in,
        ask_fn=script.ask,
        confirm_fn=script.confirm,
        input_fn=lambda _: "y",
    )
    assert code == 0
    assert script.confirmed == []
    assert "Cannot confirm without --api-url" in capsys.readouterr().out


def test_confirm_action_posts_to_the_confirm_route(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def fake_urlopen(request: Any, timeout: int) -> FakeResponse:
        seen.append(request)
        return FakeResponse(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert confirm_action("https://api.example/chat", "tok", "a" * 32) == 200
    assert seen[0].full_url == f"https://api.example/actions/{'a' * 32}/confirm"
    assert seen[0].get_header("Authorization") == "Bearer tok"


def test_control_characters_are_stripped_before_printing() -> None:
    text = describe_action(
        {"tool": "escalate_to_hr", "action": {"topic": "pay\x1b[2J\x07 issue", "note": "a\rb"}}
    )
    assert "\x1b" not in text and "\x07" not in text and "\r" not in text
    assert "pay [2J  issue" in text


def test_confirm_action_survives_network_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(request: Any, timeout: int) -> Any:
        raise urllib.error.URLError("down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    assert confirm_action("https://api.example", "tok", "a" * 32) == 0
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda r, timeout: (_ for _ in ()).throw(TimeoutError())
    )
    assert confirm_action("https://api.example", "tok", "a" * 32) == 0


def test_no_response_on_confirm_is_reported(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    run_chat(Script(confirm_status=0), ["y"])
    assert "Could not confirm (no response)" in capsys.readouterr().out


class Repeating(Script):
    """Every "Confirmed." reply asks again with a new action id."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def ask(self, url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        self.asked.append((session, prompt))
        if prompt == "Confirmed.":
            self.count += 1
            return {
                "answer": f"again {self.count}",
                "pending_action": {**PENDING, "action_id": f"{self.count:032x}"},
            }
        return {"answer": "Press Confirm.", "pending_action": PENDING}


def test_a_new_pending_action_after_confirmed_is_asked_again(
    env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    script = Script()
    original = script.ask
    replies = iter([{"answer": "Booked."}])

    def ask(url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        if prompt == "Confirmed." and script.confirmed:
            if len(script.confirmed) == 1:
                script.asked.append((session, prompt))
                return {"answer": "Expired.", "pending_action": {**PENDING, "action_id": "b" * 32}}
            script.asked.append((session, prompt))
            return next(replies)
        return original(url, token, session, prompt)

    script.ask = ask  # type: ignore[method-assign]
    code, prompts = run_chat(script, ["y", "y"])
    assert code == 0
    assert prompts == ["Confirm? [y/N] "] * 2
    assert [c[2] for c in script.confirmed] == ["a" * 32, "b" * 32]
    assert "Booked." in capsys.readouterr().out


def test_with_yes_it_confirms_at_most_twice(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    script = Repeating()
    code, prompts = run_chat(script, [], "--yes")
    assert code == 0 and prompts == []
    assert len(script.confirmed) == 2
    assert "stopping" in capsys.readouterr().out


def test_print_sources_lists_each_cited_section(capsys: pytest.CaptureFixture[str]) -> None:
    print_sources(
        {
            "answer": "Up to 5 days (§2.3).",
            "sources": [{"section": "2.3", "title": "Carryover (Vacation)", "quote": "..."}],
        }
    )
    assert capsys.readouterr().out == "  [1] §2.3 Carryover (Vacation)\n"


def test_print_sources_prints_nothing_without_sources(capsys: pytest.CaptureFixture[str]) -> None:
    print_sources({"answer": "Hello."})
    assert capsys.readouterr().out == ""
