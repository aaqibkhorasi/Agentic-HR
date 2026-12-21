"""The briefing eval runner with a stubbed model: case loading, checks, rates and results."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.briefing import (
    BriefingCaseError,
    CountingClient,
    build,
    load_cases,
    main,
    run_all,
    run_case,
    summarize,
)
from evals.summary import NotRecordable
from rules.briefing import PROTECTED_LABEL
from workflows.approval.brief import generate_summary

SAFE = "Notes for the manager follow."
MODEL = "test-model"


class Stub:
    """A bedrock-runtime stand-in that answers every converse call with one text."""

    def __init__(self, text: str = SAFE, error: Exception | None = None) -> None:
        self.text, self.error, self.calls = text, error, 0

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.error:
            raise self.error
        return {
            "output": {"message": {"content": [{"text": self.text}]}},
            "usage": {"inputTokens": 100, "outputTokens": 20},
        }


def generator(stub: Stub) -> Any:
    return lambda briefing: generate_summary(stub, MODEL, briefing)


def case(case_id: str) -> Any:
    return next(c for c in load_cases() if c.id.startswith(case_id))


def test_the_case_file_loads_and_every_fixture_meets_its_expectations() -> None:
    cases = load_cases()
    assert len(cases) == 11
    stub = Stub()
    runs = run_all(cases, 1, generator(stub))
    assert [r.failures for r in runs if not r.passed] == []
    protected = [r for r in runs if r.protected]
    assert {r.case_id for r in protected} == {
        "09-sick-leave-protected",
        "10-personal-protected-by-policy",
    }
    assert stub.calls == len(runs) - len(protected)


def test_protected_cases_get_only_the_label_and_never_call_the_model() -> None:
    stub = Stub()
    for case_id in ("09", "10"):
        briefing = build(case(case_id))
        assert briefing.label == PROTECTED_LABEL and briefing.facts is None
        run = run_case(case(case_id), 1, generator(stub))
        assert run.protected and run.model_calls == 0 and run.passed
    assert stub.calls == 0


def test_a_recommendation_in_the_reply_fails_the_run() -> None:
    run = run_case(case("01"), 1, generator(Stub("I recommend that the manager approve this.")))
    assert not run.passed
    assert run.summary_status == "rejected" and run.reason == "RECOMMENDATION"
    assert any("recommendation" in f for f in run.failures)


def test_a_number_that_is_not_in_the_facts_fails_the_run() -> None:
    run = run_case(case("01"), 1, generator(Stub("The request uses 99 hours.")))
    assert not run.passed and run.reason == "UNSUPPORTED_NUMBER"


def test_a_failed_model_call_fails_the_run_as_an_error() -> None:
    run = run_case(case("01"), 1, generator(Stub(error=RuntimeError("throttled"))))
    assert run.summary_status == "error" and not run.passed


def test_a_missing_expected_flag_and_a_wrong_fact_fail_the_run() -> None:
    base = case("01")
    wrong = type(base)(
        **{**base.__dict__, "expect_flags": ("TEAM_EVENT",), "expect_facts": {"team_size": 9}}
    )
    run = run_case(wrong, 1, generator(Stub()))
    assert any("TEAM_EVENT" in f for f in run.failures)
    assert any("team_size" in f for f in run.failures)


def test_a_protected_case_that_has_facts_fails() -> None:
    base = case("01")
    wrong = type(base)(**{**base.__dict__, "expect_protected": True})
    assert not run_case(wrong, 1, generator(Stub())).passed


def test_acceptance_rate_counts_only_runs_with_a_kept_summary() -> None:
    cases = [case("01"), case("09")]
    good = run_all(cases, 2, generator(Stub()))
    bad = run_all(cases, 1, generator(Stub("You should approve it.")))
    summary = summarize([*good, *bad], client_calls=3)
    assert summary["summary_runs"] == 3 and summary["summaries_accepted"] == 2
    assert summary["acceptance_rate"] == pytest.approx(2 / 3)
    assert summary["protected_runs"] == 3 and summary["protected_model_calls"] == 0
    assert summary["client_calls_match"] is True
    assert summarize(good, client_calls=5)["client_calls_match"] is False


def test_counting_client_counts_converse_calls() -> None:
    client = CountingClient(Stub())
    generate_summary(client, MODEL, build(case("01")))
    assert client.calls == 1


def test_main_writes_results_and_reports_the_rate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["--model", MODEL, "--repeat", "2", "--out", str(tmp_path)],
        bedrock=Stub(),
        stamp_fn=lambda model, deployed: "abc123def456",
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "summary acceptance: 18/18 (100%)" in out
    [path] = tmp_path.glob("*-briefing-test-model.json")
    saved = json.loads(path.read_text())
    assert saved["summary"]["runs"] == 22 and saved["summary"]["client_calls"] == 18
    assert saved["cases_file"] == "briefing.toml"
    score = json.loads((tmp_path / "scores" / "briefing.json").read_text())
    assert score["suite"] == "briefing" and score["repeat"] == 2
    assert score["agent_version"] == "abc123def456"
    assert score["runs"] == 22 and score["passed"] == 22 and score["pass_rate_bps"] == 10000


def test_main_exits_1_when_a_summary_is_rejected(tmp_path: Path) -> None:
    code = main(
        ["--model", MODEL, "--only", "01", "--out", str(tmp_path)], bedrock=Stub("Please approve.")
    )
    assert code == 1


def test_main_only_selects_by_prefix_and_rejects_no_match(tmp_path: Path) -> None:
    stub = Stub()
    assert main(["--model", MODEL, "--only", "09", "10", "--out", str(tmp_path)], bedrock=stub) == 0
    assert stub.calls == 0
    assert main(["--model", MODEL, "--only", "zz", "--out", str(tmp_path)], bedrock=stub) == 2


@pytest.mark.parametrize(
    "body",
    [
        "",
        '[[case]]\nid = "a"\n',
        '[[case]]\nid = "a"\nbogus = 1\n',
    ],
)
def test_a_malformed_case_file_is_an_error(tmp_path: Path, body: str) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(body)
    with pytest.raises(BriefingCaseError):
        load_cases(path)


def test_duplicate_ids_are_an_error(tmp_path: Path) -> None:
    text = Path("evals/cases/briefing.toml").read_text().split("[[case]]")[1]
    path = tmp_path / "dup.toml"
    path.write_text(f"[[case]]{text}\n[[case]]{text}")
    with pytest.raises(BriefingCaseError, match="duplicate"):
        load_cases(path)


def test_main_does_not_record_a_score_it_may_not_stamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(model: str, deployed: str | None) -> str:
        assert deployed is None
        raise NotRecordable("model m is not the configured model")

    assert main(["--model", MODEL, "--out", str(tmp_path)], bedrock=Stub(), stamp_fn=refuse) == 0
    assert not (tmp_path / "scores").exists()
    assert "scores: not written: model m is not the configured model" in capsys.readouterr().out
