"""Agent version: stable hash, sensitive to every input, stamped on audit records."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agent import app as agent_module
from auth.pre_token import Identity
from scripts import agent_version
from tests.unit.test_agent_usage import Recorder, ask, usage  # noqa: F401
from tools.shared.audit import audit_item

NOW = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)
MAIN_TF = 'locals {\n  model_id = "us.amazon.nova-pro-v1:0"\n}\n'


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in agent_version.CODE_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}\n")
    (tmp_path / agent_version.MODEL_FILE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / agent_version.MODEL_FILE).write_text(MAIN_TF)
    (tmp_path / agent_version.GUARDRAIL_FILE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / agent_version.GUARDRAIL_FILE).write_text("guardrail v1\n")
    cases = tmp_path / agent_version.CASES_DIR
    cases.mkdir(parents=True)
    (cases / "goals.toml").write_text("[[case]]\nid = 1\n")
    (cases / "refusals.toml").write_text("[[case]]\nid = 2\n")
    return tmp_path


def test_the_version_is_12_hex_chars_and_deterministic(tree: Path) -> None:
    first = agent_version.compute(tree)
    assert first == agent_version.compute(tree)
    assert len(first) == 12 and int(first, 16) >= 0


def test_the_real_repo_has_a_version() -> None:
    assert len(agent_version.compute()) == 12


@pytest.mark.parametrize(
    "name", [*agent_version.CODE_FILES, agent_version.GUARDRAIL_FILE, agent_version.MODEL_FILE]
)
def test_the_version_changes_when_an_input_changes(tree: Path, name: str) -> None:
    before = agent_version.compute(tree)
    path = tree / name
    if name == agent_version.MODEL_FILE:
        path.write_text(MAIN_TF.replace("nova-pro", "nova-lite"))
    else:
        path.write_text(path.read_text() + "# changed\n")
    assert agent_version.compute(tree) != before


@pytest.mark.parametrize("name", ["goals.toml", "refusals.toml"])
def test_the_version_changes_when_an_eval_case_file_changes(tree: Path, name: str) -> None:
    before = agent_version.compute(tree)
    path = tree / agent_version.CASES_DIR / name
    path.write_text(path.read_text() + "# loosened\n")
    assert agent_version.compute(tree) != before


def test_the_version_changes_when_an_eval_case_file_is_added_or_removed(tree: Path) -> None:
    before = agent_version.compute(tree)
    extra = tree / agent_version.CASES_DIR / "new.toml"
    extra.write_text("x = 1\n")
    assert agent_version.compute(tree) != before
    extra.unlink()
    assert agent_version.compute(tree) == before


def test_the_hash_covers_the_tool_schemas_briefing_interceptor_and_lockfile() -> None:
    for name in (
        "infra/modules/agent/gateway.tf",
        "tools/interceptor/handler.py",
        "workflows/approval/brief.py",
        "rules/briefing.py",
        "uv.lock",
    ):
        assert name in agent_version.CODE_FILES


def test_only_the_model_id_in_main_tf_counts(tree: Path) -> None:
    before = agent_version.compute(tree)
    (tree / agent_version.MODEL_FILE).write_text(MAIN_TF + "# unrelated comment\n")
    assert agent_version.compute(tree) == before


def test_line_endings_do_not_change_the_version(tree: Path) -> None:
    before = agent_version.compute(tree)
    prompt = tree / "agent/prompt.py"
    prompt.write_bytes(prompt.read_bytes().replace(b"\n", b"\r\n"))
    assert agent_version.compute(tree) == before


def test_a_missing_or_duplicate_model_id_is_an_error(tmp_path: Path) -> None:
    main = tmp_path / "main.tf"
    main.write_text("locals {}\n")
    with pytest.raises(ValueError):
        agent_version.model_id(main)
    main.write_text('model_id = "a"\nmodel_id = "b"\n')
    with pytest.raises(ValueError):
        agent_version.model_id(main)


def test_the_real_model_id_is_found() -> None:
    assert agent_version.model_id(agent_version.ROOT / agent_version.MODEL_FILE).startswith("us.")


def test_write_creates_the_file_with_a_newline(tmp_path: Path) -> None:
    dest = tmp_path / "dist" / "agent_version.txt"
    version = agent_version.write(dest)
    assert dest.read_text() == version + "\n"


def test_audit_records_carry_the_agent_version(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = Identity("acme", "e001", "employee")
    monkeypatch.setenv("AGENT_VERSION", "abc123def456")
    assert audit_item(identity, "t", {}, {}, NOW, "e1")["agent_version"] == "abc123def456"
    monkeypatch.setenv("AGENT_VERSION", "")
    assert audit_item(identity, "t", {}, {}, NOW, "e1")["agent_version"] == "unknown"
    monkeypatch.delenv("AGENT_VERSION")
    assert audit_item(identity, "t", {}, {}, NOW, "e1")["agent_version"] == "unknown"


def test_the_agent_turn_log_carries_the_agent_version(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(agent_module, "log_event", lambda e, **f: events.append((e, f)))
    monkeypatch.setenv("AGENT_VERSION", "abc123def456")
    ask(Recorder())
    [(_, turn)] = [e for e in events if e[0] == "agent_turn"]
    assert turn["agent_version"] == "abc123def456"
