"""Offline eval gate: the committed scores must match the agent and meet the baseline.

    python -m evals.gate

For every suite in evals/baseline.json (minimum pass rate in basis points):

1. evals/scores/<suite>.json must exist;
2. its suite and model must be the suite and the configured dev model, and its pass_rate_bps
   must be consistent: 0-10000 and equal to passed * 10000 // runs;
3. its agent_version must equal the current agent version (scripts/agent_version.py), so a
   change to the prompt, tool roles, tool schemas, briefing step, interceptor, dependencies,
   model, guardrail or the eval cases cannot merge without the evals being run again;
4. its pass_rate_bps must be at least the baseline.

Every evals/cases/<suite>.toml must have a baseline entry, so a new suite cannot go ungated.
The baselines tolerate one failed case below the seeded run (see docs/architecture.md).

No AWS and no model calls. Exit code 0 when every suite passes, 1 otherwise.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from evals.summary import BASELINE, EVALS_DIR, SCORES_DIR
from scripts.agent_version import MODEL_FILE, ROOT, compute, model_id


def load_baseline(path: Path = BASELINE) -> dict[str, int]:
    raw = json.loads(path.read_text())
    suites = raw.get("suites") if isinstance(raw, dict) else None
    if not isinstance(suites, dict) or not suites:
        raise ValueError(f"{path}: expected a non-empty 'suites' object")
    result: dict[str, int] = {}
    for name, minimum in suites.items():
        if isinstance(minimum, bool) or not isinstance(minimum, int) or not 0 <= minimum <= 10_000:
            raise ValueError(f"{path}: {name}: minimum must be an integer 0-10000 (basis points)")
        result[str(name)] = minimum
    return result


def _bps(value: int) -> str:
    return f"{value // 100}.{value % 100:02d}%"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def check(
    baseline: dict[str, int],
    scores_dir: Path,
    version: str,
    model: str,
    cases_dir: Path | None = None,
) -> list[str]:
    """One message per failing suite; empty when the gate passes."""
    problems: list[str] = []
    if cases_dir is not None:
        problems.extend(
            f"{path.stem}: {path.name} has no entry in evals/baseline.json"
            for path in sorted(cases_dir.glob("*.toml"))
            if path.stem not in baseline
        )
    for suite, minimum in sorted(baseline.items()):
        path = scores_dir / f"{suite}.json"
        if not path.is_file():
            problems.append(
                f"{suite}: no scores: run make eval SUITE={suite} and commit {path.name}"
            )
            continue
        try:
            score = json.loads(path.read_text())
            recorded = score["agent_version"]
            rate = score["pass_rate_bps"]
            passed, runs = score["passed"], score["runs"]
            recorded_model, recorded_suite = score["model"], score["suite"]
            if not isinstance(recorded, str) or not isinstance(recorded_model, str):
                raise TypeError("bad field type")
            if not all(_is_int(v) for v in (rate, passed, runs)):
                raise TypeError("bad field type")
            if not 0 <= rate <= 10_000 or runs < 1 or not 0 <= passed <= runs:
                raise ValueError("out of range")
            if rate != passed * 10_000 // runs:
                raise ValueError("pass rate does not match passed and runs")
        except (ValueError, KeyError, TypeError):
            problems.append(f"{suite}: evals/scores/{suite}.json is not a valid score file")
            continue
        if recorded_suite != suite:
            problems.append(f"{suite}: evals/scores/{suite}.json is the score of {recorded_suite}")
        elif recorded_model != model:
            problems.append(
                f"{suite}: scored on model {recorded_model}, not the configured {model}: "
                f"run make eval SUITE={suite} and commit evals/scores/{suite}.json"
            )
        elif recorded != version:
            problems.append(
                f"{suite}: agent version changed: run make eval SUITE={suite} and commit "
                f"evals/scores/{suite}.json"
            )
        elif rate < minimum:
            problems.append(
                f"{suite}: pass rate {_bps(rate)} is below the baseline {_bps(minimum)}"
            )
    return problems


def main(
    baseline_path: Path = BASELINE,
    scores_dir: Path = SCORES_DIR,
    cases_dir: Path = EVALS_DIR / "cases",
) -> int:
    try:
        baseline = load_baseline(baseline_path)
    except (OSError, ValueError) as exc:
        print(f"eval gate: {exc}", file=sys.stderr)
        return 1
    try:
        version = compute()
        model = model_id(ROOT / MODEL_FILE)
    except (OSError, ValueError) as exc:
        print(f"eval gate: cannot compute agent version: {exc}", file=sys.stderr)
        return 1
    problems = check(baseline, scores_dir, version, model, cases_dir)
    for problem in problems:
        print(f"eval gate: FAIL {problem}")
    if problems:
        return 1
    print(f"eval gate: ok, {len(baseline)} suites at agent version {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
