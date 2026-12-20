"""scripts/run_machine.sh validates operator ids before it calls AWS."""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run_machine.sh"

STUB = """#!/bin/sh
echo "$@" >> "$AWS_LOG"
case "$2" in
  start-execution) echo arn:exec ;;
  describe-execution) case "$*" in *"--query status"*) echo SUCCEEDED ;; *) echo '{}' ;; esac ;;
esac
"""


def _run(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    stub = tmp_path / "aws"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "AWS_LOG": str(log)}
    done = subprocess.run(
        [str(SCRIPT), "arn:machine", *args], env=env, capture_output=True, text=True, check=False
    )
    return done, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize(
    "args",
    [
        ("employee", "acme'; touch x; echo '", "e1"),
        ("employee", 'acme", "employee_id": "e1', "e1"),
        ("employee", "Acme", "e1"),
        ("employee", "acme", 'e1"'),
        ("employee", "acme", "e1 e2"),
        ("employee", "acme", ""),
        ("employee", "acme", "e" * 65),
        ("tenant", "demo", "demo'"),
        ("tenant", "demo", "other$(id)"),
        ("tenant", "x", "x"),
        ("other", "demo", "demo"),
        ("employee", "acme\nevil", "e1"),
        ("employee", "acme", "e1\nrm"),
        ("tenant", "demo", "demo\nx"),
    ],
)
def test_bad_values_are_rejected_without_calling_aws(tmp_path: Path, args: tuple[str, ...]) -> None:
    done, calls = _run(tmp_path, *args)
    assert done.returncode != 0
    assert calls == []
    assert not (tmp_path / "x").exists()


def _payload(calls: list[str]) -> dict[str, str]:
    start = next(c for c in calls if "start-execution" in c)
    return json.loads(start.split("--input ", 1)[1].split(" --query", 1)[0])  # type: ignore[no-any-return]


def test_valid_values_build_json(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, "employee", "acme", "e0007")
    assert done.returncode == 0, done.stderr
    assert _payload(calls) == {"tenant_id": "acme", "employee_id": "e0007"}


def test_valid_tenant_values_build_json(tmp_path: Path) -> None:
    done, calls = _run(tmp_path, "tenant", "demo", "demo")
    assert done.returncode == 0, done.stderr
    assert _payload(calls) == {"tenant_id": "demo", "confirm_tenant_id": "demo"}
