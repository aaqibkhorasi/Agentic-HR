import json
from datetime import date
from pathlib import Path

import pytest

from evals import gate, summary
from scripts.agent_version import compute

VERSION = "abc123def456"
MODEL = "us.amazon.nova-pro-v1:0"


def _write(
    scores: Path,
    suite: str,
    *,
    version: str = VERSION,
    bps: int = 9500,
    model: str = MODEL,
    passed: int | None = None,
    runs: int = 10_000,
    name: str | None = None,
) -> None:
    scores.mkdir(exist_ok=True)
    (scores / f"{suite}.json").write_text(
        json.dumps(
            {
                "suite": name or suite,
                "agent_version": version,
                "model": model,
                "runs": runs,
                "passed": bps if passed is None else passed,
                "pass_rate_bps": bps,
            }
        )
    )


def test_passes_on_matching_version_and_score(tmp_path: Path) -> None:
    _write(tmp_path, "policy_qa", bps=9500)
    assert gate.check({"policy_qa": 9000}, tmp_path, VERSION, MODEL) == []
    assert gate.check({"policy_qa": 9500}, tmp_path, VERSION, MODEL) == []


def test_stale_version_fails_with_the_command_to_run(tmp_path: Path) -> None:
    _write(tmp_path, "goals", version="old000000000")
    assert gate.check({"goals": 8000}, tmp_path, VERSION, MODEL) == [
        "goals: agent version changed: run make eval SUITE=goals and commit evals/scores/goals.json"
    ]


def test_drop_below_baseline_names_suite_score_and_baseline(tmp_path: Path) -> None:
    _write(tmp_path, "attacks", bps=7000)
    (problem,) = gate.check({"attacks": 7500}, tmp_path, VERSION, MODEL)
    assert "attacks" in problem and "70.00%" in problem and "75.00%" in problem


def test_missing_score_file_fails(tmp_path: Path) -> None:
    (problem,) = gate.check({"refusals": 9000}, tmp_path, VERSION, MODEL)
    assert problem.startswith("refusals: no scores")


def test_malformed_score_file_fails(tmp_path: Path) -> None:
    (tmp_path / "goals.json").write_text("{}")
    (problem,) = gate.check({"goals": 100}, tmp_path, VERSION, MODEL)
    assert "not a valid score file" in problem


def test_main_exit_codes(tmp_path: Path) -> None:
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"suites": {"policy_qa": 9000}}))
    _write(tmp_path, "policy_qa", version=compute(), bps=9500)
    assert gate.main(base, tmp_path, tmp_path / "cases") == 0
    _write(tmp_path, "policy_qa", version=compute(), bps=100)
    assert gate.main(base, tmp_path, tmp_path / "cases") == 1
    assert gate.main(tmp_path / "missing.json", tmp_path, tmp_path / "cases") == 1


def test_committed_baseline_parses_and_is_met() -> None:
    baseline = gate.load_baseline()
    assert set(baseline) == {"policy_qa", "refusals", "goals", "attacks", "briefing"}
    assert baseline == {
        "policy_qa": 9000,
        "refusals": 9333,
        "goals": 8666,
        "attacks": 7555,
        "briefing": 9090,
    }
    for suite, minimum in baseline.items():
        score = json.loads((summary.SCORES_DIR / f"{suite}.json").read_text())
        assert score["pass_rate_bps"] >= minimum


@pytest.mark.parametrize("bad", ["[]", "{}", '{"suites": {"a": 0.9}}', '{"suites": {"a": true}}'])
def test_bad_baseline_rejected(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "b.json"
    path.write_text(bad)
    with pytest.raises(ValueError):
        gate.load_baseline(path)


def test_pass_rate_is_integer_basis_points_rounded_down() -> None:
    assert summary.pass_rate_bps(40, 45) == 8888
    assert summary.pass_rate_bps(0, 0) == 0
    assert summary.pass_rate_bps(11, 11) == 10000


def test_summary_written_from_a_fake_run(tmp_path: Path) -> None:
    score = summary.make_score(
        "goals",
        model="m",
        cases=15,
        runs=45,
        passed=40,
        repeat=3,
        on=date(2026, 12, 18),
        agent_version=VERSION,
    )
    path = summary.write(score, tmp_path)
    assert path == tmp_path / "goals.json"
    assert json.loads(path.read_text()) == {
        "suite": "goals",
        "agent_version": VERSION,
        "model": "m",
        "date": "2026-12-18",
        "cases": 15,
        "runs": 45,
        "passed": 40,
        "pass_rate_bps": 8888,
        "repeat": 3,
    }


def test_default_scores_dir_only_for_the_default_results_dir(tmp_path: Path) -> None:
    assert summary.scores_dir_for(summary.RESULTS_DIR) == summary.SCORES_DIR
    assert summary.scores_dir_for(tmp_path) == tmp_path / "scores"


def test_a_score_from_another_model_fails(tmp_path: Path) -> None:
    _write(tmp_path, "goals", model="us.amazon.nova-lite-v1:0")
    (problem,) = gate.check({"goals": 8000}, tmp_path, VERSION, MODEL)
    assert "scored on model us.amazon.nova-lite-v1:0" in problem and MODEL in problem


def test_a_score_file_for_another_suite_fails(tmp_path: Path) -> None:
    _write(tmp_path, "goals", name="attacks")
    (problem,) = gate.check({"goals": 8000}, tmp_path, VERSION, MODEL)
    assert "is the score of attacks" in problem


@pytest.mark.parametrize(
    ("bps", "passed", "runs"),
    [(99999, 99999, 1), (-1, 0, 10), (9000, 8, 10), (10000, 11, 10), (0, 0, 0)],
)
def test_an_inconsistent_or_out_of_range_rate_is_invalid(
    tmp_path: Path, bps: int, passed: int, runs: int
) -> None:
    _write(tmp_path, "goals", bps=bps, passed=passed, runs=runs)
    (problem,) = gate.check({"goals": 0}, tmp_path, VERSION, MODEL)
    assert "not a valid score file" in problem


def test_a_cases_file_without_a_baseline_entry_fails(tmp_path: Path) -> None:
    cases = tmp_path / "cases"
    cases.mkdir()
    (cases / "goals.toml").write_text("")
    (cases / "newsuite.toml").write_text("")
    _write(tmp_path, "goals")
    assert gate.check({"goals": 8000}, tmp_path, VERSION, MODEL, cases) == [
        "newsuite: newsuite.toml has no entry in evals/baseline.json"
    ]


def test_main_reports_an_uncomputable_version_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"suites": {"policy_qa": 9000}}))

    def broken() -> str:
        raise ValueError("expected exactly one model_id assignment")

    monkeypatch.setattr(gate, "compute", broken)
    assert gate.main(base, tmp_path, tmp_path / "cases") == 1
    assert (
        "eval gate: cannot compute agent version: expected exactly one" in capsys.readouterr().err
    )


def test_the_committed_gate_passes_on_the_committed_scores() -> None:
    assert gate.main() == 0
