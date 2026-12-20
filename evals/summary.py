"""The committed eval score summary: evals/scores/<suite>.json.

One small file per suite, written after a full run, so the offline gate (evals/gate.py) can
check the scores against evals/baseline.json without a model call. Pass rates are integers in
basis points (10000 = 100%), rounded down, so nothing is compared as a float.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Final, TypedDict

from scripts.agent_version import compute

EVALS_DIR: Final = Path(__file__).parent
SCORES_DIR: Final = EVALS_DIR / "scores"
RESULTS_DIR: Final = EVALS_DIR / "results"
BASELINE: Final = EVALS_DIR / "baseline.json"


class Score(TypedDict, total=False):
    suite: str
    agent_version: str
    model: str
    date: str
    cases: int
    runs: int
    passed: int
    pass_rate_bps: int
    repeat: int
    seeded_from: str


def pass_rate_bps(passed: int, runs: int) -> int:
    """Passed runs over runs in basis points, rounded down; 0 when there were no runs."""
    return passed * 10_000 // runs if runs else 0


def suite_name(cases_file: Path) -> str:
    return cases_file.stem


def scores_dir_for(out: Path) -> Path:
    """The default results directory goes with the committed scores; any other `--out` keeps
    its scores beside it, so a test or a scratch run never touches evals/scores."""
    return SCORES_DIR if out == RESULTS_DIR else out / "scores"


def make_score(
    suite: str,
    *,
    model: str,
    cases: int,
    runs: int,
    passed: int,
    repeat: int,
    on: date,
    agent_version: str | None = None,
) -> Score:
    return Score(
        suite=suite,
        agent_version=agent_version if agent_version is not None else compute(),
        model=model,
        date=on.isoformat(),
        cases=cases,
        runs=runs,
        passed=passed,
        pass_rate_bps=pass_rate_bps(passed, runs),
        repeat=repeat,
    )


def write(score: Score, scores_dir: Path = SCORES_DIR) -> Path:
    scores_dir.mkdir(parents=True, exist_ok=True)
    path = scores_dir / f"{score['suite']}.json"
    path.write_text(json.dumps(score, indent=2) + "\n")
    return path
