import json
from datetime import date
from pathlib import Path

import pytest

from evals import gate, summary
from scripts.agent_version import compute

VERSION = "abc123def456"


def _write(scores: Path, suite: str, *, version: str = VERSION, bps: int = 9500) -> None:
    scores.mkdir(exist_ok=True)
    (scores / f"{suite}.json").write_text(
        json.dumps({"suite": suite, "agent_version": version, "pass_rate_bps": bps})
    )


def test_passes_on_matching_version_and_score(tmp_path: Path) -> None:
    _write(tmp_path, "policy_qa", bps=9500)
    assert gate.check({"policy_qa": 9000}, tmp_path, VERSION) == []
    assert gate.check({"policy_qa": 9500}, tmp_path, VERSION) == []


def test_stale_version_fails_with_the_command_to_run(tmp_path: Path) -> None:
    _write(tmp_path, "goals", version="old000000000")
    assert gate.check({"goals": 8000}, tmp_path, VERSION) == [
        "goals: agent version changed: run make eval SUITE=goals and commit evals/scores/goals.json"
    ]


def test_drop_below_baseline_names_suite_score_and_baseline(tmp_path: Path) -> None:
    _write(tmp_path, "attacks", bps=7000)
    (problem,) = gate.check({"attacks": 7500}, tmp_path, VERSION)
    assert "attacks" in problem and "70.00%" in problem and "75.00%" in problem


def test_missing_score_file_fails(tmp_path: Path) -> None:
    (problem,) = gate.check({"refusals": 9000}, tmp_path, VERSION)
    assert problem.startswith("refusals: no scores")


def test_malformed_score_file_fails(tmp_path: Path) -> None:
    (tmp_path / "goals.json").write_text("{}")
    (problem,) = gate.check({"goals": 100}, tmp_path, VERSION)
    assert "not a valid score file" in problem


def test_main_exit_codes(tmp_path: Path) -> None:
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"suites": {"policy_qa": 9000}}))
    _write(tmp_path, "policy_qa", version=compute(), bps=9500)
    assert gate.main(base, tmp_path) == 0
    _write(tmp_path, "policy_qa", version=compute(), bps=100)
    assert gate.main(base, tmp_path) == 1
    assert gate.main(tmp_path / "missing.json", tmp_path) == 1


def test_committed_baseline_parses_and_is_met() -> None:
    baseline = gate.load_baseline()
    assert set(baseline) == {"policy_qa", "refusals", "goals", "attacks", "briefing"}
    assert all(v % 500 == 0 for v in baseline.values())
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
