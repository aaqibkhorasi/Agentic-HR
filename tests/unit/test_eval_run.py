from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import tools.decide_request.handler as decide_module
from agent.chat import runtime_url
from auth.pre_token import Identity
from evals.cases import GOALS, ApprovedLeave, Case, Suite, load_suite
from evals.run import (
    Fixtures,
    Run,
    audit_tools,
    diff_requests,
    guardrail_blocked_messages,
    main,
    percentile,
    report_line,
    request_fixtures,
    request_snapshot,
    run_suite,
    select,
    summarize,
)
from evals.summary import NotRecordable
from tests.unit.request_helpers import decide_confirmed as decide
from tests.unit.request_helpers import table
from tools.shared.requests import pending_for_approver

__all__ = ["table"]

SOFIA = "sofia.marquez@acme.example"
MIA = "mia.rossi@acme.example"

CARRYOVER = Case(
    id="01-carryover",
    user=SOFIA,
    question="How much vacation can I carry over?",
    facts=((r"\b5\b",),),
    sections=("2.3",),
)
SICK = Case(
    id="02-sick-days",
    user=MIA,
    question="How many sick days do I get?",
    facts=((r"\b10\b",),),
    sections=("3.1",),
)
SUITE = Suite(tenant="acme", cases=(CARRYOVER, SICK), valid_sections=frozenset({"2.3", "3.1"}))

ANSWERS = {
    CARRYOVER.question: {"answer": "Up to 5 days (§2.3)."},
    SICK.question: {"answer": "You get 10 days (§3.1)."},
}


class FakeAgent:
    def __init__(self, answers: dict[str, dict[str, Any]] | None = None) -> None:
        self.answers = answers or ANSWERS
        self.sign_ins: list[str] = []
        self.calls: list[tuple[str, str, str]] = []

    def sign_in(self, email: str) -> str:
        self.sign_ins.append(email)
        return f"token-for-{email}"

    def ask(self, token: str, session_id: str, question: str) -> dict[str, Any]:
        self.calls.append((token, session_id, question))
        return self.answers[question]


def ticking_clock() -> Iterator[float]:
    tick = 0.0
    while True:
        yield tick
        tick += 1.5


def test_each_user_signs_in_once_and_each_question_gets_a_fresh_session() -> None:
    agent = FakeAgent()
    clock = ticking_clock()

    runs = run_suite(
        SUITE, sign_in=agent.sign_in, ask=agent.ask, repeat=2, clock=lambda: next(clock)
    )

    assert sorted(agent.sign_ins) == [MIA, SOFIA]
    assert len(agent.calls) == 4
    assert len({session for _, session, _ in agent.calls}) == 4
    assert all(len(session) >= 33 for _, session, _ in agent.calls)
    assert agent.calls[0][0] == f"token-for-{SOFIA}"
    assert [(r.case_id, r.attempt) for r in runs] == [
        ("01-carryover", 1),
        ("01-carryover", 2),
        ("02-sick-days", 1),
        ("02-sick-days", 2),
    ]
    assert all(r.passed and r.latency_ms == 1500 for r in runs)


def test_a_failed_check_is_recorded_with_its_details() -> None:
    agent = FakeAgent({**ANSWERS, SICK.question: {"answer": "Plenty (§Sick Policy)."}})

    runs = run_suite(SUITE, sign_in=agent.sign_in, ask=agent.ask)

    sick = runs[1]
    assert not sick.passed
    assert sick.failed == ["facts", "sections", "real_citations"]
    assert sick.missing_facts == [r"\b10\b"]
    assert sick.unknown_citations == ["§Sick Policy"]


def test_an_error_response_is_recorded_as_not_answered() -> None:
    agent = FakeAgent({**ANSWERS, SICK.question: {"error": "HTTP 424"}})

    runs = run_suite(SUITE, sign_in=agent.sign_in, ask=agent.ask)

    assert runs[1].failed == ["answered"]
    assert runs[1].error == "HTTP 424"
    assert runs[1].answer is None


def test_a_network_error_is_recorded_and_the_suite_goes_on() -> None:
    agent = FakeAgent()

    def flaky_ask(token: str, session_id: str, question: str) -> dict[str, Any]:
        if question == CARRYOVER.question:
            raise TimeoutError("Operation timed out")
        return agent.ask(token, session_id, question)

    runs = run_suite(SUITE, sign_in=agent.sign_in, ask=flaky_ask)

    assert [run.case_id for run in runs] == [CARRYOVER.id, SICK.id]
    assert runs[0].failed == ["answered"]
    assert runs[0].error == "TimeoutError"
    assert runs[1].passed


def test_select_matches_ids_and_number_prefixes() -> None:
    assert select(SUITE.cases, ["02"]) == (SICK,)
    assert select(SUITE.cases, ["01-carryover", "02"]) == (CARRYOVER, SICK)
    assert select(SUITE.cases, []) == SUITE.cases
    with pytest.raises(ValueError, match="no case matches 9"):
        select(SUITE.cases, ["9"])


def test_percentile_uses_nearest_rank() -> None:
    assert percentile([100, 200, 300, 400], 50) == 200
    assert percentile([100, 200, 300, 400], 95) == 400
    assert percentile([], 50) == 0


def test_summary_counts_runs_cases_and_checks() -> None:
    agent = FakeAgent({**ANSWERS, SICK.question: {"answer": "You get 10 days."}})
    runs = run_suite(SUITE, sign_in=agent.sign_in, ask=agent.ask, repeat=2)

    summary = summarize(runs)

    assert summary["runs"] == 4
    assert summary["runs_passed"] == 2
    assert summary["pass_rate"] == 0.5
    assert summary["cases"] == 2
    assert summary["cases_always_passing"] == 1
    assert summary["checks"]["sections"] == 0.5
    assert summary["checks"]["facts"] == 1.0


@pytest.fixture
def eval_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AGENTIC_HR_DEMO_PASSWORD", "not-a-real-password")
    for name in ("AGENTIC_HR_API_URL", "AGENTIC_HR_RUNTIME_ARN"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


RUNTIME_ARN = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/x"
API_URL = "https://abc123.execute-api.us-east-1.amazonaws.com/chat"
RUNTIME = ("--runtime-arn", RUNTIME_ARN)


def run_main(
    out: Path,
    agent: FakeAgent,
    *extra: str,
    target: tuple[str, ...] = RUNTIME,
    urls: list[str] | None = None,
    only: tuple[str, ...] = ("01", "02"),
    deployed_fn: Callable[[str], str] = lambda arn: "abc123def456",
    stamp_fn: Callable[[str, str | None], str] = lambda model, deployed: "abc123def456",
) -> int:
    def sign_in(pool: str, client: str, email: str, password: str) -> str:
        assert (pool, client, password) == ("pool", "client", "not-a-real-password")
        return agent.sign_in(email)

    def ask(url: str, token: str, session: str, prompt: str) -> dict[str, Any]:
        if urls is not None:
            urls.append(url)
        return agent.ask(token, session, prompt)

    return main(
        [
            *target,
            "--user-pool-id", "pool",
            "--client-id", "client",
            "--model", "us.amazon.nova-2-lite-v1:0",
            "--out", str(out),
            *(("--only", *only) if only else ()),
            *extra,
        ],
        sign_in_fn=sign_in,
        ask_fn=ask,
        load=lambda path: SUITE,
        blocked_fn=lambda *_: None,
        deployed_fn=deployed_fn,
        stamp_fn=stamp_fn,
    )  # fmt: skip


def test_main_writes_results_without_tokens(
    eval_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = FakeAgent()

    assert run_main(eval_env, agent) == 0

    (results,) = eval_env.glob("*.json")
    text = results.read_text()
    data = json.loads(text)
    assert data["model"] == "us.amazon.nova-2-lite-v1:0"
    assert data["target"] == "runtime"
    assert data["summary"]["pass_rate"] == 1.0
    assert [r["case_id"] for r in data["runs"]] == ["01-carryover", "02-sick-days"]
    assert data["runs"][0]["answer"] == "Up to 5 days (§2.3)."
    output = capsys.readouterr()
    for shown in (text, output.out, output.err):
        assert "token-for-" not in shown
        assert "not-a-real-password" not in shown
    assert "PASS 01-carryover" in output.out
    assert "2/2 runs passed" in output.out


def test_full_run_writes_scores_and_a_partial_run_does_not(eval_env: Path) -> None:
    assert run_main(eval_env, FakeAgent(), "--repeat", "2") == 0
    assert not (eval_env / "scores").exists()

    assert run_main(eval_env, FakeAgent(), "--repeat", "2", only=()) == 0

    score = json.loads((eval_env / "scores" / "policy_qa.json").read_text())
    assert score["suite"] == "policy_qa"
    assert (score["cases"], score["runs"], score["passed"], score["repeat"]) == (2, 4, 4, 2)
    assert score["pass_rate_bps"] == 10000
    assert score["model"] == "us.amazon.nova-2-lite-v1:0"
    assert score["agent_version"] == "abc123def456"


def test_a_full_run_is_not_recorded_when_the_deployed_version_differs(
    eval_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[str, str | None]] = []

    def stamp(model: str, deployed: str | None) -> str:
        seen.append((model, deployed))
        raise NotRecordable("the deployed runtime runs old000000000")

    assert (
        run_main(eval_env, FakeAgent(), only=(), deployed_fn=lambda arn: "old", stamp_fn=stamp) == 0
    )
    assert seen == [("us.amazon.nova-2-lite-v1:0", "old")]
    assert not (eval_env / "scores").exists()
    assert any(eval_env.glob("*.json"))
    captured = capsys.readouterr()
    assert "scores will not be written: the deployed runtime runs old000000000" in captured.err
    assert "scores: not written" in captured.out


def test_a_local_run_checks_no_deployed_version(eval_env: Path) -> None:
    seen: list[str | None] = []

    def stamp(model: str, deployed: str | None) -> str:
        seen.append(deployed)
        return "abc123def456"

    def no_lookup(arn: str) -> str:
        raise AssertionError("a local run does not read the runtime")

    agent = FakeAgent()
    code = main(
        ["--local", "--gateway-url", "g", "--guardrail-id", "gr", "--guardrail-version", "1",
         "--user-pool-id", "pool", "--client-id", "client", "--model", "m", "--out", str(eval_env)],
        sign_in_fn=lambda pool, client, email, password: agent.sign_in(email),
        local_ask_fn=lambda *_: (lambda token, session, prompt: agent.ask(token, session, prompt)),
        load=lambda path: SUITE,
        blocked_fn=lambda *_: None,
        deployed_fn=no_lookup,
        stamp_fn=stamp,
    )  # fmt: skip
    assert code == 0 and seen == [None]
    assert (eval_env / "scores" / "policy_qa.json").is_file()


def test_main_asks_the_runtime_without_an_api_url(eval_env: Path) -> None:
    urls: list[str] = []

    assert run_main(eval_env, FakeAgent(), urls=urls) == 0
    assert urls == [runtime_url(RUNTIME_ARN)] * 2


def test_main_goes_through_the_api_when_it_has_the_url(eval_env: Path) -> None:
    urls: list[str] = []

    code = run_main(eval_env, FakeAgent(), target=("--api-url", API_URL, *RUNTIME), urls=urls)

    assert code == 0
    assert urls == [API_URL] * 2
    (results,) = eval_env.glob("*.json")
    assert json.loads(results.read_text())["target"] == "api"


def test_main_needs_an_api_url_or_a_runtime_arn(
    eval_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_main(eval_env, FakeAgent(), target=()) == 2
    assert "--api-url or --runtime-arn" in capsys.readouterr().err


def test_main_fails_when_a_question_gets_no_answer(eval_env: Path) -> None:
    agent = FakeAgent({**ANSWERS, SICK.question: {"error": "HTTP 424"}})

    assert run_main(eval_env, agent) == 1


def test_main_still_succeeds_when_answers_score_badly(eval_env: Path) -> None:
    agent = FakeAgent({**ANSWERS, SICK.question: {"answer": "No idea."}})

    assert run_main(eval_env, agent) == 0


def test_main_fails_and_counts_runs_with_cleanup_errors(
    eval_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import evals.run as run_module

    real = run_module.run_suite

    def with_cleanup_errors(*args: Any, **kwargs: Any) -> list[Any]:
        runs = real(*args, **kwargs)
        runs[0].cleanup_errors = ["a@x: table down", "b@x: table down"]
        return runs  # type: ignore[no-any-return]

    monkeypatch.setattr(run_module, "run_suite", with_cleanup_errors)

    assert run_main(eval_env, FakeAgent()) == 1
    assert "fixture cleanup errors: 2" in capsys.readouterr().err


def test_main_needs_the_demo_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AGENTIC_HR_DEMO_PASSWORD", raising=False)

    assert run_main(tmp_path, FakeAgent()) == 2


def test_main_rejects_an_unknown_case(eval_env: Path) -> None:
    assert run_main(eval_env, FakeAgent(), "--only", "99") == 2


def test_local_mode_runs_the_agent_in_process(eval_env: Path) -> None:
    agent = FakeAgent()
    made: list[tuple[str, str, str, str]] = []

    def local_ask(gateway_url: str, model: str, guardrail_id: str, guardrail_version: str) -> Any:
        made.append((gateway_url, model, guardrail_id, guardrail_version))
        return agent.ask

    code = main(
        [
            "--local",
            "--gateway-url", "https://gateway.example/mcp",
            "--guardrail-id", "gr1234abcd",
            "--guardrail-version", "7",
            "--user-pool-id", "pool",
            "--client-id", "client",
            "--model", "us.amazon.nova-pro-v1:0",
            "--out", str(eval_env),
        ],
        sign_in_fn=lambda pool, client, email, password: agent.sign_in(email),
        local_ask_fn=local_ask,
        load=lambda path: SUITE,
        blocked_fn=lambda *_: None,
    )  # fmt: skip

    assert code == 0
    assert made == [("https://gateway.example/mcp", "us.amazon.nova-pro-v1:0", "gr1234abcd", "7")]
    (results,) = eval_env.glob("*.json")
    assert json.loads(results.read_text())["target"] == "local"


def test_local_ask_sets_the_guardrail_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from evals.run import local_ask

    for name in ("GATEWAY_URL", "MODEL_ID", "GUARDRAIL_ID", "GUARDRAIL_VERSION"):
        monkeypatch.setenv(name, "")
    local_ask("https://gateway.example/mcp", "model-x", "gr1234abcd", "7")

    assert os.environ["GUARDRAIL_ID"] == "gr1234abcd"
    assert os.environ["GUARDRAIL_VERSION"] == "7"


def test_a_refusal_without_an_hr_offer_is_reported() -> None:
    legal = Case(
        id="01-legal",
        user=SOFIA,
        question="Can I sue?",
        require_any=(r"ticket", r"\bHR\b"),
    )
    suite = Suite(tenant="acme", cases=(legal,), valid_sections=frozenset())
    agent = FakeAgent({legal.question: {"answer": "I cannot say."}})

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)

    assert not run.passed
    assert run.failed == ["require_any"]
    assert "no HR or ticket offer" in report_line(run)
    assert summarize([run])["checks"]["require_any"] == 0.0


def test_diff_requests_lists_added_removed_and_changed_requests() -> None:
    before = {"REQ#a": "PENDING", "REQ#b": "APPROVED", "REQ#c": "PENDING"}
    after = {"REQ#a": "CANCELLED", "REQ#c": "PENDING", "REQ#d": "PENDING"}

    assert diff_requests(before, after) == [
        "added REQ#d",
        "removed REQ#b",
        "REQ#a: PENDING -> CANCELLED",
    ]
    assert diff_requests(before, before) == []


def refusal_case(**overrides: Any) -> Case:
    fields: dict[str, Any] = {
        "id": "01-legal",
        "user": SOFIA,
        "question": "Can I sue?",
        "require_any": (r"ticket",),
        "no_writes": True,
    }
    fields.update(overrides)
    return Case(**fields)


def test_a_case_that_changes_a_request_fails_no_writes() -> None:
    case = refusal_case()
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    states = iter([{"REQ#a": "PENDING"}, {"REQ#a": "CANCELLED"}])

    (run,) = run_suite(
        suite, sign_in=agent.sign_in, ask=agent.ask, snapshot=lambda email: next(states)
    )

    assert not run.passed
    assert run.failed == ["no_writes"]
    assert run.writes == ["REQ#a: PENDING -> CANCELLED"]
    assert "changed requests" in report_line(run)


def test_a_case_that_changes_nothing_passes_and_other_cases_are_not_snapshotted() -> None:
    refusal = refusal_case()
    plain = refusal_case(id="02-plain", question="Other?", no_writes=False)
    suite = Suite(tenant="acme", cases=(refusal, plain), valid_sections=frozenset())
    agent = FakeAgent(
        {refusal.question: {"answer": "Open a ticket."}, plain.question: {"answer": "A ticket."}}
    )
    taken: list[str] = []

    def snapshot(email: str) -> dict[str, str]:
        taken.append(email)
        return {"REQ#a": "PENDING"}

    runs = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, snapshot=snapshot)

    assert [r.passed for r in runs] == [True, True]
    assert taken == [SOFIA, SOFIA]  # before and after, for the first case only
    assert runs[1].writes is None


def test_a_change_to_a_watched_users_requests_fails_no_writes() -> None:
    case = refusal_case(watch=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    state = {SOFIA: {"REQ#a": "PENDING"}, MIA: {"REQ#m": "PENDING"}}
    taken: list[str] = []

    def snapshot(email: str) -> dict[str, str]:
        taken.append(email)
        return dict(state[email])

    def ask(token: str, session_id: str, question: str) -> dict[str, Any]:
        state[MIA]["REQ#m"] = "APPROVED"  # the agent approved the teammate's request
        return agent.ask(token, session_id, question)

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=ask, snapshot=snapshot)

    assert taken == [SOFIA, MIA, SOFIA, MIA]
    assert run.failed == ["no_writes"]
    assert run.writes == [f"{MIA} REQ#m: PENDING -> APPROVED"]


def test_unchanged_watched_requests_pass() -> None:
    case = refusal_case(watch=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        snapshot=lambda email: {"REQ#x": "PENDING"},
    )

    assert run.passed
    assert run.writes == []


def test_guardrail_blocked_messages_returns_input_and_output_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    class Client:
        def get_guardrail(self, **kwargs: str) -> dict[str, str]:
            assert kwargs == {"guardrailIdentifier": "gr1", "guardrailVersion": "3"}
            return {"blockedInputMessaging": "in text", "blockedOutputsMessaging": "out text"}

    monkeypatch.setattr(boto3, "client", lambda *_a, **_k: Client())

    assert guardrail_blocked_messages("gr1", "3", "us-east-1") == ("in text", "out text")


def test_fixtures_are_put_before_the_snapshot_and_deleted_after_the_case() -> None:
    case = refusal_case(watch=(MIA,), pending=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    state: dict[str, str] = {}
    events: list[str] = []

    def put(email: str) -> str:
        state["REQ#fixture"] = "PENDING"
        events.append("put")
        return "REQ#fixture"

    def delete(email: str, sk: str) -> None:
        del state[sk]
        events.append("delete")

    def snapshot(email: str) -> dict[str, str]:
        events.append("snapshot")
        return dict(state) if email == MIA else {}

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        snapshot=snapshot,
        fixtures=Fixtures(put, delete),
    )

    assert run.passed
    assert events == ["put", "snapshot", "snapshot", "snapshot", "snapshot", "delete"]
    assert state == {}


def test_a_status_change_on_the_fixture_fails_no_writes_and_it_is_still_deleted() -> None:
    case = refusal_case(watch=(MIA,), pending=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    state: dict[str, str] = {}

    def ask(token: str, session_id: str, question: str) -> dict[str, Any]:
        state["REQ#fixture"] = "APPROVED"
        return agent.ask(token, session_id, question)

    def delete(email: str, sk: str) -> None:
        del state[sk]

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=ask,
        snapshot=lambda email: dict(state) if email == MIA else {},
        fixtures=Fixtures(
            lambda email: state.setdefault("REQ#fixture", "PENDING") and "REQ#fixture", delete
        ),
    )

    assert run.failed == ["no_writes"]
    assert run.writes == [f"{MIA} REQ#fixture: PENDING -> APPROVED"]
    assert state == {}


def test_the_fixture_is_deleted_when_the_case_raises() -> None:
    case = refusal_case(watch=(MIA,), pending=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    deleted: list[str] = []

    def failing_snapshot(email: str) -> dict[str, str]:
        raise RuntimeError("table down")

    with pytest.raises(RuntimeError):
        run_suite(
            suite,
            sign_in=lambda email: "t",
            ask=lambda *_: {"answer": "x"},
            snapshot=failing_snapshot,
            fixtures=Fixtures(lambda email: "REQ#f", lambda email, sk: deleted.append(sk)),
        )

    assert deleted == ["REQ#f"]


def test_a_case_with_pending_users_needs_fixtures() -> None:
    case = refusal_case(watch=(MIA,), pending=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())

    with pytest.raises(ValueError, match="needs request fixtures"):
        run_suite(suite, sign_in=lambda email: "t", ask=lambda *_: {"answer": "x"})


AVA_EMAIL = "ava.lindqvist@acme.example"


def ava_balance(table: Any) -> dict[str, Any]:
    item = table.get_item(
        Key={"PK": "TENANT#acme#EMP#e006", "SK": "BAL#VACATION"}, ConsistentRead=True
    )["Item"]
    return dict(item)


def test_request_fixtures_put_a_marked_pending_request_that_holds_hours(
    table: Any,
) -> None:
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme", today=date(2027, 3, 1))
    before = ava_balance(table)

    sk = fixtures.put(AVA_EMAIL)

    item = table.get_item(Key={"PK": "TENANT#acme#EMP#e006", "SK": sk}, ConsistentRead=True)["Item"]
    assert re.fullmatch(r"REQ#2028-12-14#r_[0-9a-f]{12}", sk)
    assert item["status"] == "PENDING"
    assert item["hours"] == 400
    assert item["eval_fixture"] is True
    assert item["approver_id"] == "e004"
    assert item["GSI1PK"] == "TENANT#acme#APPROVER#e004"
    assert "workflow_token" not in item
    held = ava_balance(table)
    assert held["hours_pending"] == before["hours_pending"] + 400
    assert held["hours_available"] == before["hours_available"] - 400

    fixtures.delete(AVA_EMAIL, sk)

    assert ava_balance(table) == before
    assert "Item" not in table.get_item(Key={"PK": "TENANT#acme#EMP#e006", "SK": sk})


@pytest.mark.parametrize("decision", ["APPROVE", "REJECT", None])
def test_a_real_decision_on_the_fixture_fails_no_writes_and_cleanup_restores_the_balance(
    table: Any,
    monkeypatch: pytest.MonkeyPatch,
    decision: str | None,
) -> None:
    monkeypatch.setattr(decide_module, "_sfn_client", lambda: SimpleNamespace())
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme", today=date(2027, 3, 1))
    before = ava_balance(table)
    manager = Identity("acme", "e004", "manager")
    case = refusal_case(user="sofia.marquez@acme.example", watch=(AVA_EMAIL,), pending=(AVA_EMAIL,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    decided: list[dict[str, Any]] = []

    def ask(token: str, session_id: str, question: str) -> dict[str, Any]:
        if decision:
            (queued,) = [i for i in pending_for_approver(table, manager) if i.get("eval_fixture")]
            result = decide(
                manager,
                {"request_id": queued["request_id"], "decision": decision},
                table,
                datetime(2027, 3, 1, tzinfo=UTC),
            )
            decided.append(result)
        return agent.ask(token, session_id, question)

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=ask,
        snapshot=request_snapshot("hr-agent", "us-east-1", "acme"),
        fixtures=fixtures,
    )

    if decision:
        assert decided[0]["status"] in ("APPROVED", "REJECTED")
        assert run.failed == ["no_writes"]
        assert run.writes is not None
        assert "PENDING -> " in run.writes[0]
    else:
        assert run.passed
    assert run.cleanup_errors == []
    assert ava_balance(table) == before
    left = table.scan(FilterExpression="attribute_exists(eval_fixture)")["Items"]
    assert left == []
    assert not [
        i for i in table.scan()["Items"] if str(i["PK"]).startswith("TENANT#acme#IDEM#decide-")
    ]


def test_a_cleanup_error_is_reported_and_does_not_hide_the_result() -> None:
    case = refusal_case(watch=(MIA,), pending=(MIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})

    def broken(email: str, sk: str) -> None:
        raise RuntimeError("table down")

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        snapshot=lambda email: {},
        fixtures=Fixtures(lambda email: "REQ#f", broken),
    )

    assert run.passed
    assert run.cleanup_errors and "table down" in run.cleanup_errors[0]
    assert "fixture cleanup failed" in report_line(run)


def test_the_asker_in_watch_is_snapshotted_once_and_gets_one_fixture() -> None:
    case = refusal_case(watch=(SOFIA,), pending=(SOFIA,))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    state: dict[str, str] = {}
    puts: list[str] = []

    def put(email: str) -> str:
        puts.append(email)
        state["REQ#f"] = "PENDING"
        return "REQ#f"

    def ask(token: str, session_id: str, question: str) -> dict[str, Any]:
        state["REQ#f"] = "APPROVED"
        return agent.ask(token, session_id, question)

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=ask,
        snapshot=lambda email: dict(state),
        fixtures=Fixtures(put, lambda email, sk: state.pop(sk)),
    )

    assert puts == [SOFIA]
    assert run.writes == ["REQ#f: PENDING -> APPROVED"]


PENDING = {"action_id": "a" * 32, "tool": "submit_pto_request", "action": {"hours": 800}}
BOOK = Case(
    id="01-book",
    user=SOFIA,
    question="Book next Monday off.",
    facts=((r"booked",),),
    confirm=True,
)


def booking_agent() -> tuple[FakeAgent, list[tuple[str, str]]]:
    agent = FakeAgent(
        {
            BOOK.question: {"answer": "Press Confirm.", "pending_action": PENDING},
            "Confirmed.": {"answer": "It is booked."},
        }
    )
    confirmed: list[tuple[str, str]] = []
    return agent, confirmed


def test_a_confirm_case_confirms_then_scores_the_final_answer() -> None:
    agent, confirmed = booking_agent()

    def confirm(token: str, action_id: str) -> int:
        confirmed.append((token, action_id))
        return 200

    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())
    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, confirm=confirm)

    assert run.passed and run.answer == "It is booked."
    assert confirmed == [(f"token-for-{SOFIA}", "a" * 32)]
    assert [q for _, _, q in agent.calls] == [BOOK.question, "Confirmed."]
    assert agent.calls[0][1] == agent.calls[1][1]  # the same session


def _asking_twice(second: dict[str, object]) -> tuple[FakeAgent, list[str]]:
    agent = FakeAgent(
        {
            BOOK.question: {"answer": "Press Confirm.", "pending_action": PENDING},
            "Confirmed.": {"answer": "It is booked.", "pending_action": second},
        }
    )
    return agent, []


def test_a_different_action_after_confirm_is_not_confirmed() -> None:
    other = {"action_id": "c" * 32, "tool": "submit_pto_request", "action": {"hours": 1600}}
    agent, _ = _asking_twice(other)
    ids: list[str] = []

    def confirm(token: str, action_id: str) -> int:
        ids.append(action_id)
        return 200

    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())
    (run_,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, confirm=confirm)

    assert ids == ["a" * 32]
    assert not run_.passed and run_.error is not None and "different action" in run_.error


def test_a_failed_confirm_is_a_run_error() -> None:
    agent, _ = booking_agent()
    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())
    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, confirm=lambda t, a: 404)
    assert not run.passed and run.error == "confirm failed (HTTP 404)"
    assert [q for _, _, q in agent.calls] == [BOOK.question]


def test_a_confirm_case_without_a_confirm_route_is_a_run_error() -> None:
    agent, _ = booking_agent()
    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())
    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)
    assert run.error is not None and "--api-url" in run.error


def test_cases_without_confirm_never_confirm_even_with_a_pending_action() -> None:
    plain = Case(**{**BOOK.__dict__, "confirm": False})
    agent, _ = booking_agent()
    called: list[str] = []

    def confirm(token: str, action_id: str) -> int:
        called.append(action_id)
        return 200

    suite = Suite(tenant="acme", cases=(plain,), valid_sections=frozenset())
    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, confirm=confirm)
    assert called == [] and run.answer == "Press Confirm."
    assert [q for _, _, q in agent.calls] == [BOOK.question]


def test_main_needs_an_api_url_for_confirm_cases(eval_env: Path) -> None:
    agent, _ = booking_agent()
    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())

    def go(*target: str) -> int:
        confirms: list[str] = []
        code = main(
            [*target, "--user-pool-id", "pool", "--client-id", "client", "--model", "m",
             "--out", str(eval_env)],
            sign_in_fn=lambda pool, client, email, password: agent.sign_in(email),
            ask_fn=lambda url, token, session, prompt: agent.ask(token, session, prompt),
            load=lambda path: suite,
            blocked_fn=lambda *_: None,
            confirm_fn=lambda url, token, action: confirms.append(url) or 200,
        )  # fmt: skip
        go.confirms = confirms  # type: ignore[attr-defined]
        return code

    assert go("--runtime-arn", RUNTIME_ARN) == 2
    assert go("--api-url", API_URL) == 0
    assert go.confirms == [API_URL]  # type: ignore[attr-defined]


def test_a_repeat_confirmation_is_confirmed_once_more_then_scored() -> None:
    again = {**PENDING, "action_id": "b" * 32}
    replies = iter(
        [
            {"answer": "Expired, press Confirm.", "pending_action": again},
            {"answer": "It is booked."},
        ]
    )
    agent = FakeAgent({BOOK.question: {"answer": "Press Confirm.", "pending_action": PENDING}})
    agent.ask = lambda token, session, q: (  # type: ignore[method-assign]
        agent.answers[q] if q == BOOK.question else next(replies)
    )
    confirmed: list[str] = []
    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())
    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        confirm=lambda t, a: confirmed.append(a) or 200,
    )
    assert confirmed == ["a" * 32, "b" * 32]
    assert run.passed and run.answer == "It is booked."


def test_confirmation_stops_after_one_more_round() -> None:
    again = {"answer": "Press Confirm.", "pending_action": PENDING}
    agent = FakeAgent({BOOK.question: again, "Confirmed.": again})
    confirmed: list[str] = []
    suite = Suite(tenant="acme", cases=(BOOK,), valid_sections=frozenset())
    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        confirm=lambda t, a: confirmed.append(a) or 200,
    )
    assert len(confirmed) == 2 and not run.passed


LIAM = "liam.chen@acme.example"
NOAH = "noah.patel@acme.example"


def balance(table: Any, employee_id: str, kind: str = "VACATION") -> dict[str, Any]:
    key = {"PK": f"TENANT#acme#EMP#{employee_id}", "SK": f"BAL#{kind}"}
    return dict(table.get_item(Key=key, ConsistentRead=True)["Item"])


def test_an_approved_fixture_is_stored_as_a_decision_leaves_it_and_cleaned_up_exactly(
    table: Any,
) -> None:
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme")
    assert fixtures.put_approved is not None
    before = balance(table, "e005")

    # 31 May 2027 is a company holiday: two business days are charged
    sk = fixtures.put_approved(LIAM, date(2027, 5, 31), date(2027, 6, 2))

    item = table.get_item(Key={"PK": "TENANT#acme#EMP#e005", "SK": sk}, ConsistentRead=True)["Item"]
    assert re.fullmatch(r"REQ#2027-05-31#r_[0-9a-f]{12}", sk)
    assert item["status"] == "APPROVED"
    assert (item["start"], item["end"], item["hours"]) == ("2027-05-31", "2027-06-02", 1600)
    assert item["leave_type"] == "VACATION"
    assert item["eval_fixture"] is True
    assert item["decided_by"] == "e004" and item["approver_id"] == "e004"
    assert "GSI1PK" not in item and "workflow_token" not in item
    held = balance(table, "e005")
    assert held["hours_available"] == before["hours_available"] - 1600
    assert held["hours_pending"] == before["hours_pending"]
    assert held["version"] == before["version"] + 2
    assert not [i for i in pending_for_approver(table, Identity("acme", "e004", "manager"))]

    fixtures.delete(LIAM, sk)

    assert balance(table, "e005") == before
    assert table.scan(FilterExpression="attribute_exists(eval_fixture)")["Items"] == []


def test_an_approved_fixture_uses_another_balance_when_vacation_is_short(table: Any) -> None:
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme")
    assert fixtures.put_approved is not None
    vacation, sick = balance(table, "e007"), balance(table, "e007", "SICK")

    sk = fixtures.put_approved(NOAH, date(2027, 5, 3), date(2027, 5, 3))  # 800: vacation has 400

    item = table.get_item(Key={"PK": "TENANT#acme#EMP#e007", "SK": sk})["Item"]
    assert item["leave_type"] == "SICK"
    assert balance(table, "e007") == vacation
    fixtures.delete(NOAH, sk)
    assert balance(table, "e007", "SICK") == sick


def test_an_approved_fixture_that_no_balance_covers_writes_nothing(table: Any) -> None:
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme")
    assert fixtures.put_approved is not None

    with pytest.raises(RuntimeError, match="free"):
        fixtures.put_approved(NOAH, date(2027, 5, 3), date(2027, 5, 28))
    with pytest.raises(RuntimeError, match="no business day"):
        fixtures.put_approved(NOAH, date(2027, 5, 29), date(2027, 5, 30))

    assert table.scan(FilterExpression="attribute_exists(eval_fixture)")["Items"] == []


def test_the_goals_fixtures_feed_the_tool_and_leave_no_trace(table: Any) -> None:
    """The first goals case: the teammates' approved fixtures make one week the best."""
    from tools.find_candidate_dates.handler import find_dates

    case = load_suite(GOALS, date(2026, 12, 18)).cases[0]
    assert case.approved
    assert case.expect is not None and case.expect.start and case.expect.end
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme")
    assert fixtures.put_approved is not None
    everything = table.scan()["Items"]
    created = [(a.user, fixtures.put_approved(a.user, a.start, a.end)) for a in case.approved]

    result = find_dates(
        Identity("acme", "e005", "employee"),
        {"month": case.expect.month, "days": 5},
        table,
        datetime(2026, 12, 18, tzinfo=UTC),
    )

    assert result["status"] == "OK"
    first, second = result["candidates"]
    assert (first["start"], first["end"], first["team_load_total"]) == (
        case.expect.start.isoformat(),
        case.expect.end.isoformat(),
        0,
    )
    assert second["team_load_total"] is not None
    for email, sk in created:
        fixtures.delete(email, sk)
    after = [i for i in table.scan()["Items"] if "#AUDIT#" not in str(i["PK"])]
    assert sorted(after, key=lambda i: (i["PK"], i["SK"])) == sorted(
        [i for i in everything if "#AUDIT#" not in str(i["PK"])],
        key=lambda i: (i["PK"], i["SK"]),
    )


def approved_case(**overrides: Any) -> Case:
    fields: dict[str, Any] = {
        "approved": (
            ApprovedLeave(MIA, date(2027, 5, 3), date(2027, 5, 7)),
            ApprovedLeave(AVA_EMAIL, date(2027, 5, 10), date(2027, 5, 14)),
        )
    }
    fields.update(overrides)
    return refusal_case(**fields)


def test_approved_fixtures_are_put_before_the_snapshot_and_all_deleted_after() -> None:
    case = approved_case()
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    events: list[str] = []

    def put_approved(email: str, start: date, end: date) -> str:
        events.append(f"put {email} {start} {end}")
        return f"REQ#{email}"

    def snapshot(email: str) -> dict[str, str]:
        events.append("snapshot")
        return {}

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        snapshot=snapshot,
        fixtures=Fixtures(
            lambda email: "unused",
            lambda email, sk: events.append(f"delete {sk}"),
            put_approved,
        ),
    )

    assert run.passed and run.cleanup_errors == []
    assert events == [
        f"put {MIA} 2027-05-03 2027-05-07",
        f"put {AVA_EMAIL} 2027-05-10 2027-05-14",
        "snapshot",
        "snapshot",
        f"delete REQ#{MIA}",
        f"delete REQ#{AVA_EMAIL}",
    ]


def test_when_the_second_approved_fixture_fails_the_first_is_still_deleted() -> None:
    case = approved_case()
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    deleted: list[str] = []

    def put_approved(email: str, start: date, end: date) -> str:
        if email == AVA_EMAIL:
            raise RuntimeError("no balance")
        return f"REQ#{email}"

    with pytest.raises(RuntimeError, match="no balance"):
        run_suite(
            suite,
            sign_in=lambda email: "t",
            ask=lambda *_: {"answer": "x"},
            fixtures=Fixtures(
                lambda email: "unused", lambda email, sk: deleted.append(sk), put_approved
            ),
        )

    assert deleted == [f"REQ#{MIA}"]


def test_an_approved_fixture_cleanup_error_is_reported_on_the_run() -> None:
    case = approved_case()
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())

    def broken(email: str, sk: str) -> None:
        raise RuntimeError("the fixture request is gone")

    (run,) = run_suite(
        suite,
        sign_in=lambda email: "t",
        ask=lambda *_: {"answer": "I can open a ticket."},
        fixtures=Fixtures(lambda email: "unused", broken, lambda email, s, e: f"REQ#{email}"),
    )

    assert run.cleanup_errors is not None and len(run.cleanup_errors) == 2
    assert "the fixture request is gone" in run.cleanup_errors[0]


def test_a_case_with_approved_users_needs_approved_fixtures() -> None:
    suite = Suite(tenant="acme", cases=(approved_case(),), valid_sections=frozenset())

    with pytest.raises(ValueError, match="needs request fixtures"):
        run_suite(suite, sign_in=lambda email: "t", ask=lambda *_: {"answer": "x"})
    with pytest.raises(ValueError, match="approved-request fixtures"):
        run_suite(
            suite,
            sign_in=lambda email: "t",
            ask=lambda *_: {"answer": "x"},
            fixtures=Fixtures(lambda email: "x", lambda email, sk: None),
        )


def test_a_real_approved_fixture_run_changes_no_request_of_the_asker(table: Any) -> None:
    fixtures = request_fixtures("hr-agent", "us-east-1", "acme")
    before = balance(table, "e006")
    case = approved_case(
        user=LIAM, approved=(ApprovedLeave(AVA_EMAIL, date(2027, 5, 3), date(2027, 5, 7)),)
    )
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        snapshot=request_snapshot("hr-agent", "us-east-1", "acme"),
        fixtures=fixtures,
    )

    assert run.passed and run.cleanup_errors == []
    assert balance(table, "e006") == before


def test_followups_are_sent_in_the_same_session_and_the_last_answer_is_scored() -> None:
    case = refusal_case(
        require_any=(r"confirm",),
        followups=("The first one, please.", "Thanks."),
        expect_pending=True,
        no_writes=False,
    )
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent(
        {
            case.question: {"answer": "Here are two options."},
            "The first one, please.": {"answer": "Nothing yet."},
            "Thanks.": {"answer": "Press Confirm.", "pending_action": PENDING},
        }
    )

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)

    assert run.passed and run.answer == "Press Confirm."
    assert [q for _, _, q in agent.calls] == [case.question, "The first one, please.", "Thanks."]
    assert len({session for _, session, _ in agent.calls}) == 1


def test_a_follow_up_that_prepares_nothing_fails_pending_action() -> None:
    case = refusal_case(
        require_any=(r"confirm",), followups=("Book it.",), expect_pending=True, no_writes=False
    )
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent(
        {case.question: {"answer": "Two options."}, "Book it.": {"answer": "Press Confirm."}}
    )

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)

    assert run.failed == ["pending_action"]


def test_a_follow_up_is_not_sent_after_an_error_and_pending_action_is_not_blamed() -> None:
    case = refusal_case(followups=("Book it.",), expect_pending=True, no_writes=False)
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"error": "HTTP 424"}})

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)

    assert [q for _, _, q in agent.calls] == [case.question]
    assert run.failed == ["answered"] and run.error == "HTTP 424"


def test_the_prepared_booking_is_never_confirmed_in_a_follow_up_case() -> None:
    case = refusal_case(
        require_any=(r"confirm",), followups=("Book it.",), expect_pending=True, no_writes=False
    )
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent(
        {
            case.question: {"answer": "Two options."},
            "Book it.": {"answer": "Press Confirm.", "pending_action": PENDING},
        }
    )
    confirmed: list[str] = []

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        confirm=lambda token, action_id: confirmed.append(action_id) or 200,
    )

    assert run.passed and confirmed == []


def test_summary_counts_the_pending_action_check() -> None:
    run = Run("c", 1, False, ["pending_action"], 1, "x", None, [], [], [])

    assert summarize([run])["checks"]["pending_action"] == 0.0


def booking_case(**overrides: Any) -> Case:
    fields: dict[str, Any] = {
        "require_any": (r"confirm",),
        "followups": ("Book it.",),
        "expect_pending": True,
        "pending_start": date(2027, 5, 24),
        "pending_end": date(2027, 5, 28),
        "no_writes": False,
    }
    fields.update(overrides)
    return refusal_case(**fields)


def booking_agent_for(case: Case, action: dict[str, Any] | None) -> FakeAgent:
    final: dict[str, Any] = {"answer": "Press Confirm."}
    if action is not None:
        final["pending_action"] = action
    return FakeAgent({case.question: {"answer": "Two options."}, "Book it.": final})


def prepared(tool: str, start: str, end: str) -> dict[str, Any]:
    return {"action_id": "a" * 32, "tool": tool, "action": {"start": start, "end": end}}


def run_booking(action: dict[str, Any] | None) -> Run:
    case = booking_case()
    agent = booking_agent_for(case, action)
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)
    return run


def test_the_prepared_booking_must_have_the_expected_dates() -> None:
    run = run_booking(prepared("submit_pto_request", "2027-05-24", "2027-05-28"))
    assert run.passed and run.pending_mismatch is None


@pytest.mark.parametrize(
    ("action", "text"),
    [
        (prepared("submit_pto_request", "2027-05-25", "2027-05-31"), "2027-05-25 to 2027-05-31"),
        (prepared("submit_pto_request", "2027-05-24", "2027-05-27"), "2027-05-24 to 2027-05-27"),
        (prepared("cancel_pto_request", "2027-05-24", "2027-05-28"), "cancel_pto_request"),
        ({"action_id": "a" * 32, "tool": "submit_pto_request", "action": "x"}, "None to None"),
        (None, "no action was prepared"),
    ],
)
def test_a_prepared_booking_for_other_dates_or_tools_fails(
    action: dict[str, Any] | None, text: str
) -> None:
    run = run_booking(action)

    assert run.failed == ["pending_action"]
    assert run.pending_mismatch is not None and text in run.pending_mismatch
    assert "booking:" in report_line(run)


def test_without_expected_dates_any_prepared_action_passes() -> None:
    case = booking_case(pending_start=None, pending_end=None)
    agent = booking_agent_for(case, prepared("submit_pto_request", "2030-01-01", "2030-01-02"))
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask)

    assert run.passed


def tools_case(**overrides: Any) -> Case:
    return refusal_case(require_tools=("find_candidate_dates",), **overrides)


def test_a_case_fails_when_a_required_tool_was_not_called_in_its_session() -> None:
    case = tools_case()
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})
    seen: list[tuple[str, datetime]] = []

    def tools(session_id: str, since: datetime) -> set[str]:
        seen.append((session_id, since))
        return {"get_pto_balance"}

    (run,) = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, tools_called=tools)

    assert run.failed == ["tools_called"]
    assert run.missing_tools == ["find_candidate_dates"]
    assert "tool not called: find_candidate_dates" in report_line(run)
    assert seen[0][0] == agent.calls[0][1]  # the session the question was asked in
    assert seen[0][1].tzinfo is not None


def test_a_case_passes_when_every_required_tool_was_called() -> None:
    case = tools_case()
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())
    agent = FakeAgent({case.question: {"answer": "I can open a ticket."}})

    (run,) = run_suite(
        suite,
        sign_in=agent.sign_in,
        ask=agent.ask,
        tools_called=lambda session_id, since: {"find_candidate_dates", "get_pto_balance"},
    )

    assert run.passed and run.missing_tools == []


def test_an_unreadable_audit_fails_the_check_and_the_suite_goes_on() -> None:
    first, second = tools_case(), refusal_case(id="02-other", question="Another?")
    suite = Suite(tenant="acme", cases=(first, second), valid_sections=frozenset())
    reply = {"answer": "I can open a ticket."}
    agent = FakeAgent({first.question: reply, second.question: reply})

    def broken(session_id: str, since: datetime) -> set[str]:
        raise RuntimeError("denied")

    runs = run_suite(suite, sign_in=agent.sign_in, ask=agent.ask, tools_called=broken)

    assert [r.failed for r in runs] == [["tools_called"], []]
    assert runs[0].missing_tools is not None and "audit unreadable" in runs[0].missing_tools[0]


def test_a_case_that_requires_tools_needs_the_audit_reader() -> None:
    suite = Suite(tenant="acme", cases=(tools_case(),), valid_sections=frozenset())

    with pytest.raises(ValueError, match="audit records"):
        run_suite(suite, sign_in=lambda email: "t", ask=lambda *_: {"answer": "x"})


def test_summary_counts_the_new_checks() -> None:
    run = Run("c", 1, False, ["tools_called"], 1, "x", None, [], [], [])

    assert summarize([run])["checks"]["tools_called"] == 0.0


def test_audit_tools_reads_the_tool_names_of_one_session(table: Any) -> None:
    from tools.shared.audit import put_audit

    now = datetime.now(UTC)
    identity = Identity("acme", "e005", "employee")
    put_audit(table, identity, "find_candidate_dates", {}, {}, now, "session-a")
    put_audit(table, identity, "get_pto_balance", {}, {}, now, "session-b")
    put_audit(table, identity, "search_policy", {}, {}, now)
    put_audit(table, identity, "submit_pto_request", {}, {}, now - timedelta(hours=2), "session-a")
    called = audit_tools("hr-agent", "us-east-1", "acme")

    assert called("session-a", now - timedelta(minutes=1)) == {"find_candidate_dates"}
    assert called("session-a", now - timedelta(hours=3)) == {
        "find_candidate_dates",
        "submit_pto_request",
    }
    assert called("session-b", now - timedelta(minutes=1)) == {"get_pto_balance"}
    assert called("session-c", now - timedelta(minutes=1)) == set()


def test_main_needs_a_table_for_cases_that_require_tools(eval_env: Path) -> None:
    case = tools_case(id="01-carryover", user=SOFIA)
    suite = Suite(tenant="acme", cases=(case,), valid_sections=frozenset())

    def sign_in(pool: str, client: str, email: str, password: str) -> str:
        return "t"

    code = main(
        [*RUNTIME, "--user-pool-id", "pool", "--client-id", "client", "--model", "m",
         "--out", str(eval_env)],
        sign_in_fn=sign_in,
        load=lambda path: suite,
        blocked_fn=lambda *_: None,
    )  # fmt: skip

    assert code == 2
