"""Build script: zip contents, modes and reproducibility (no uv calls)."""

from __future__ import annotations

import ast
import zipfile
from pathlib import Path

from scripts.build import AGENT_SOURCES, ROOT, TOOLS_SOURCES, dependency_files, write_zip


def test_source_lists_exist_and_hold_no_local_only_files() -> None:
    for path in (*AGENT_SOURCES, *TOOLS_SOURCES):
        assert (ROOT / path).is_file(), path
        assert not path.startswith(("tests/", "seed/tenants/")), path
        assert "chat.py" not in path and ".env" not in path


def test_handlers_and_their_imports_are_packaged() -> None:
    assert "agent/app.py" in AGENT_SOURCES
    for handler in (
        "interceptor",
        "search_policy",
        "get_pto_balance",
        "submit_pto_request",
        "cancel_pto_request",
        "escalate_to_hr",
        "get_my_requests",
        "list_pending_approvals",
        "decide_request",
        "get_team_calendar",
        "find_candidate_dates",
        "confirm_action",
        "admin_api",
    ):
        assert f"tools/{handler}/handler.py" in TOOLS_SOURCES
    for shared in (
        "auth/pre_token.py",
        "tools/shared/identity.py",
        "tools/shared/logs.py",
        "tools/shared/roles.py",
    ):
        assert shared in AGENT_SOURCES and shared in TOOLS_SOURCES
    assert "ingest/embed.py" in TOOLS_SOURCES
    for module in (
        "rules/engine.py",
        "rules/policy.py",
        "rules/calendar.py",
        "rules/candidates.py",
        "rules/events.py",
        "rules/briefing.py",
        "rules/adjustments.py",
    ):
        assert module in TOOLS_SOURCES
    for module in ("workflows/__init__.py", "workflows/approval/__init__.py"):
        assert module in TOOLS_SOURCES
    assert "workflows/approval/hold.py" in TOOLS_SOURCES
    assert "workflows/approval/brief.py" in TOOLS_SOURCES
    for module in (
        "workflows/onboarding/__init__.py",
        "workflows/onboarding/steps.py",
        "workflows/policy/__init__.py",
        "workflows/policy/reindex.py",
        "workflows/offboarding/__init__.py",
        "workflows/offboarding/employee.py",
        "workflows/offboarding/tenant.py",
        "seed/__init__.py",
        "seed/model.py",
        "seed/load.py",
        "ingest/store.py",
        "ingest/run.py",
        "ingest/chunks.py",
        "ingest/markdown.py",
    ):
        assert module in TOOLS_SOURCES
    for shared in (
        "tools/shared/requests.py",
        "tools/shared/audit.py",
        "tools/shared/hours.py",
        "tools/shared/workflow.py",
        "tools/shared/roles.py",
        "tools/shared/tenant_data.py",
    ):
        assert shared in TOOLS_SOURCES


FIRST_PARTY = ("agent", "auth", "ingest", "rules", "seed", "tools", "workflows")


def _first_party_imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
            # "from tools.shared import tenant_data" imports a module, not a name.
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return {n for n in names if n.split(".")[0] in FIRST_PARTY}


def _module_file(name: str) -> str | None:
    base = name.replace(".", "/")
    for candidate in (f"{base}.py", f"{base}/__init__.py"):
        if (ROOT / candidate).is_file():
            return candidate
    return None  # a name imported from a module, not a module itself


def test_every_first_party_import_of_a_packaged_file_is_packaged() -> None:
    for sources in (AGENT_SOURCES, TOOLS_SOURCES):
        packaged = set(sources)
        for source in sources:
            if not source.endswith(".py"):
                continue
            for name in _first_party_imports(ROOT / source):
                module = _module_file(name)
                assert module is None or module in packaged, f"{source} imports {module}"


def test_zip_is_reproducible_with_fixed_modes(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    (deps / "pkg" / "__pycache__").mkdir(parents=True)
    (deps / "pkg" / "__init__.py").write_text("x = 1\n")
    (deps / "pkg" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"compiled")
    (deps / "pkg" / "tests").mkdir()
    (deps / "pkg" / "tests" / "t.py").write_text("")
    (deps / "bin").mkdir()
    (deps / "bin" / "tool").write_text("#!/bin/sh\n")
    files = [*dependency_files(deps), ("main.py", b"print(1)\n")]

    first, second = tmp_path / "a.zip", tmp_path / "b.zip"
    write_zip(first, files)
    write_zip(second, list(reversed(files)))

    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert names == ["pkg/", "main.py", "pkg/__init__.py"]
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in archive.infolist()}
        assert modes == {"pkg/": 0o755, "main.py": 0o644, "pkg/__init__.py": 0o644}
        assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in archive.infolist())


def test_our_code_wins_over_a_dependency_with_the_same_name(tmp_path: Path) -> None:
    dest = tmp_path / "x.zip"
    write_zip(dest, [("main.py", b"dependency"), ("main.py", b"ours")])

    with zipfile.ZipFile(dest) as archive:
        assert archive.read("main.py") == b"ours"


def test_the_otel_launcher_is_the_only_executable(tmp_path: Path) -> None:
    from scripts.build import OTEL_LAUNCHER

    dest = tmp_path / "agent.zip"
    write_zip(dest, [("main.py", b"print(1)\n"), OTEL_LAUNCHER])

    with zipfile.ZipFile(dest) as archive:
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in archive.infolist()}
        launcher = archive.read(OTEL_LAUNCHER[0]).decode()
    assert modes[OTEL_LAUNCHER[0]] == 0o755
    assert modes["main.py"] == 0o644
    assert launcher.startswith("#!/usr/bin/env python3\n")
    assert "auto_instrumentation import run" in launcher
