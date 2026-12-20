"""The offboarding state machines fail unless the report is verified and not refused."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "workflows" / "offboarding"


@pytest.mark.parametrize("name", ["employee", "tenant"])
def test_machine_fails_on_not_verified_or_refused(name: str) -> None:
    text = (ROOT / f"{name}.asl.json").read_text().replace("${function_arn}", "arn:test")
    machine = json.loads(text)
    states = machine["States"]
    task = states[machine["StartAt"]]
    assert task["Type"] == "Task" and task["Next"] == "CheckReport"
    assert "Lambda.ServiceException" in task["Retry"][0]["ErrorEquals"]
    choice = states["CheckReport"]
    assert choice["Type"] == "Choice"
    by_var = {c["Variable"]: c for c in choice["Choices"]}
    assert by_var["$.status"]["StringEquals"] == "refused"
    assert states[by_var["$.status"]["Next"]]["Error"] == "OffboardingRefused"
    assert by_var["$.verified"]["BooleanEquals"] is True
    assert states[by_var["$.verified"]["Next"]]["Type"] == "Succeed"
    assert states[choice["Default"]] == {
        "Type": "Fail",
        "Error": "OffboardingNotVerified",
        "Cause": states[choice["Default"]]["Cause"],
    }
