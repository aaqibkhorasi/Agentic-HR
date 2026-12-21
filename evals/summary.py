"""The committed eval score summary: evals/scores/<suite>.json.

One small file per suite, written after a full run, so the offline gate (evals/gate.py) can
check the scores against evals/baseline.json without a model call. Pass rates are integers in
basis points (10000 = 100%), rounded down, so nothing is compared as a float.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Final, TypedDict

import boto3

from scripts.agent_version import DIST, MODEL_FILE, ROOT, compute, model_id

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


class NotRecordable(Exception):
    """The run cannot be recorded as the score of the current agent version."""


def deployed_agent_version(runtime_arn: str, client: Any = None) -> str:
    """The AGENT_VERSION environment variable of the deployed runtime, from its configuration."""
    parts = runtime_arn.split(":")
    if len(parts) < 6 or not parts[3] or "/" not in parts[5]:
        raise NotRecordable(f"not a runtime ARN: {runtime_arn!r}")
    control = client or boto3.client("bedrock-agentcore-control", region_name=parts[3])
    runtime_id = parts[5].rsplit("/", 1)[1]
    try:
        runtime = control.get_agent_runtime(agentRuntimeId=runtime_id)
    except Exception as exc:
        raise NotRecordable(f"cannot read the deployed runtime: {type(exc).__name__}") from exc
    version = (runtime.get("environmentVariables") or {}).get("AGENT_VERSION")
    if not isinstance(version, str) or not version:
        raise NotRecordable("the deployed runtime has no AGENT_VERSION")
    return version


def recordable_version(model: str, deployed: str | None, root: Path = ROOT) -> str:
    """The agent version to stamp on a score, or NotRecordable.

    The model must be the configured dev model, and dist/agent_version.txt (the last
    `make build`) must equal the version of the working tree. `deployed` is the version the
    runtime that answered runs; None for a run that does not use the deployed runtime
    (`--local`, the briefing eval), which runs the working tree.
    """
    try:
        configured = model_id(root / MODEL_FILE)
        current = compute(root)
    except (OSError, ValueError) as exc:
        raise NotRecordable(f"cannot compute the agent version: {exc}") from exc
    if model != configured:
        raise NotRecordable(f"model {model} is not the configured model {configured}")
    built_file = (DIST if root == ROOT else root / "dist") / "agent_version.txt"
    built = built_file.read_text().strip() if built_file.is_file() else None
    if built != current:
        raise NotRecordable(
            f"dist/agent_version.txt ({built or 'missing'}) is not the working tree version "
            f"({current}): run make build"
        )
    if deployed is not None and deployed != current:
        raise NotRecordable(
            f"the deployed runtime runs {deployed}, not {current}: apply dev (make build, "
            "terraform apply) and clear any rollback pin"
        )
    return current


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
    agent_version: str,
) -> Score:
    return Score(
        suite=suite,
        agent_version=agent_version,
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
