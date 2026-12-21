"""When a run may be recorded as the score of the current agent version."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from evals import summary
from scripts import agent_version

RUNTIME_ARN = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/agentic_hr_dev_agent-abc"
MODEL = "us.amazon.nova-pro-v1:0"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in agent_version.CODE_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}\n")
    main_tf = tmp_path / agent_version.MODEL_FILE
    main_tf.parent.mkdir(parents=True, exist_ok=True)
    main_tf.write_text(f'locals {{\n  model_id = "{MODEL}"\n}}\n')
    guardrail = tmp_path / agent_version.GUARDRAIL_FILE
    guardrail.parent.mkdir(parents=True, exist_ok=True)
    guardrail.write_text("guardrail\n")
    (tmp_path / agent_version.CASES_DIR).mkdir(parents=True)
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "agent_version.txt").write_text(agent_version.compute(tmp_path) + "\n")
    return tmp_path


class Control:
    def __init__(self, env: dict[str, str] | None = None, error: Exception | None = None) -> None:
        self.env, self.error, self.asked = env, error, []

    def get_agent_runtime(self, **kwargs: Any) -> dict[str, Any]:
        self.asked.append(kwargs)
        if self.error:
            raise self.error
        return {"environmentVariables": self.env} if self.env is not None else {}


def test_a_matching_build_and_deployment_is_recordable(tree: Path) -> None:
    version = agent_version.compute(tree)
    assert summary.recordable_version(MODEL, version, tree) == version
    assert summary.recordable_version(MODEL, None, tree) == version


def test_another_model_is_refused(tree: Path) -> None:
    with pytest.raises(summary.NotRecordable, match="not the configured model"):
        summary.recordable_version("us.amazon.nova-lite-v1:0", None, tree)


def test_a_deployed_version_that_differs_is_refused(tree: Path) -> None:
    with pytest.raises(summary.NotRecordable, match="deployed runtime runs old000000000"):
        summary.recordable_version(MODEL, "old000000000", tree)


def test_a_stale_or_missing_build_is_refused(tree: Path) -> None:
    (tree / "agent/prompt.py").write_text("# edited\n")
    with pytest.raises(summary.NotRecordable, match="run make build"):
        summary.recordable_version(MODEL, None, tree)
    (tree / "dist" / "agent_version.txt").unlink()
    with pytest.raises(summary.NotRecordable, match="missing"):
        summary.recordable_version(MODEL, None, tree)


def test_an_unreadable_model_id_is_refused_not_raised(tree: Path) -> None:
    (tree / agent_version.MODEL_FILE).write_text("locals {}\n")
    with pytest.raises(summary.NotRecordable, match="cannot compute"):
        summary.recordable_version(MODEL, None, tree)


def test_the_deployed_version_is_read_from_the_runtime_configuration() -> None:
    control = Control({"AGENT_VERSION": "abc123def456", "MODEL_ID": MODEL})
    assert summary.deployed_agent_version(RUNTIME_ARN, control) == "abc123def456"
    assert control.asked == [{"agentRuntimeId": "agentic_hr_dev_agent-abc"}]


@pytest.mark.parametrize("control", [Control({}), Control(), Control({"AGENT_VERSION": ""})])
def test_a_runtime_without_a_version_is_refused(control: Control) -> None:
    with pytest.raises(summary.NotRecordable, match="no AGENT_VERSION"):
        summary.deployed_agent_version(RUNTIME_ARN, control)


def test_a_failed_lookup_is_refused() -> None:
    with pytest.raises(summary.NotRecordable, match="cannot read the deployed runtime"):
        summary.deployed_agent_version(RUNTIME_ARN, Control(error=PermissionError("x")))
    with pytest.raises(summary.NotRecordable, match="not a runtime ARN"):
        summary.deployed_agent_version("nope", Control())
