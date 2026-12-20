"""The offboarding state machines fail unless the report is verified and not refused."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "workflows" / "offboarding"


@pytest.mark.parametrize("name", ["employee", "tenant"])
def test_machine_fails_on_not_verified_refused_or_not_found(name: str) -> None:
    text = (ROOT / f"{name}.asl.json").read_text().replace("${function_arn}", "arn:test")
    machine = json.loads(text)
    states = machine["States"]
    task = states[machine["StartAt"]]
    assert task["Type"] == "Task" and task["Next"] == "CheckReport"
    assert "Lambda.ServiceException" in task["Retry"][0]["ErrorEquals"]
    choice = states["CheckReport"]
    assert choice["Type"] == "Choice"
    by_rule = {
        (c["Variable"], c.get("StringEquals", c.get("BooleanEquals"))): c for c in choice["Choices"]
    }
    assert len(by_rule) == len(choice["Choices"]) == 3
    assert states[by_rule[("$.status", "refused")]["Next"]]["Error"] == "OffboardingRefused"
    not_found = states[by_rule[("$.status", "not_found")]["Next"]]
    assert not_found["Type"] == "Fail" and not_found["Error"] == "OffboardingNotFound"
    assert states[by_rule[("$.verified", True)]["Next"]]["Type"] == "Succeed"
    assert states[choice["Default"]] == {
        "Type": "Fail",
        "Error": "OffboardingNotVerified",
        "Cause": states[choice["Default"]]["Cause"],
    }
