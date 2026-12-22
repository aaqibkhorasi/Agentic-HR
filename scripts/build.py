"""Build the deployment zips in dist/.

    python -m scripts.build

- dist/agent.zip: the agent for AgentCore Runtime (direct code deployment,
  Python 3.12 on arm64). Dependencies from the `agent` group are installed as
  arm64 wheels at the zip root, next to main.py, the entry point.
- dist/tools.zip: the tool and interceptor Lambdas (Python 3.12 on arm64),
  with the `tools` group (a pinned boto3, so the s3vectors client is the
  version we tested with).

Versions come from uv.lock. Zips are reproducible: entries are sorted, with a
fixed timestamp, mode 644 for files and 755 for directories.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Final

from scripts import agent_version

ROOT: Final = Path(__file__).resolve().parent.parent
DIST: Final = ROOT / "dist"
PLATFORM: Final = "aarch64-manylinux2014"
PYTHON: Final = "3.12"
FIXED_TIME: Final = (1980, 1, 1, 0, 0, 0)

AGENT_SOURCES: Final = (
    "agent/__init__.py",
    "agent/app.py",
    "agent/grounding.py",
    "agent/prompt.py",
    "agent/tools_by_role.py",
    "agent/usage.py",
    "auth/__init__.py",
    "auth/pre_token.py",
    "tools/__init__.py",
    "tools/shared/__init__.py",
    "tools/shared/identity.py",
    "tools/shared/logs.py",
    "tools/shared/roles.py",
    "tools/shared/tenant_data.py",
    "tools/shared/usage.py",
)
TOOLS_SOURCES: Final = (
    "auth/__init__.py",
    "auth/pre_token.py",
    "ingest/__init__.py",
    "ingest/embed.py",
    "ingest/errors.py",
    "ingest/chunks.py",
    "ingest/markdown.py",
    "ingest/run.py",
    "ingest/store.py",
    "seed/__init__.py",
    "seed/load.py",
    "seed/model.py",
    "tools/__init__.py",
    "tools/shared/__init__.py",
    "tools/shared/identity.py",
    "tools/shared/logs.py",
    "tools/interceptor/__init__.py",
    "tools/interceptor/handler.py",
    "tools/search_policy/__init__.py",
    "tools/search_policy/handler.py",
    "tools/get_pto_balance/__init__.py",
    "tools/get_pto_balance/handler.py",
    "tools/submit_pto_request/__init__.py",
    "tools/submit_pto_request/handler.py",
    "tools/cancel_pto_request/__init__.py",
    "tools/cancel_pto_request/handler.py",
    "tools/escalate_to_hr/__init__.py",
    "tools/escalate_to_hr/handler.py",
    "tools/get_my_requests/__init__.py",
    "tools/get_my_requests/handler.py",
    "tools/list_pending_approvals/__init__.py",
    "tools/list_pending_approvals/handler.py",
    "tools/decide_request/__init__.py",
    "tools/decide_request/handler.py",
    "tools/get_team_calendar/__init__.py",
    "tools/get_team_calendar/handler.py",
    "tools/find_candidate_dates/__init__.py",
    "tools/find_candidate_dates/handler.py",
    "tools/admin_api/__init__.py",
    "tools/admin_api/handler.py",
    "tools/inbox_api/__init__.py",
    "tools/inbox_api/handler.py",
    "tools/confirm_action/__init__.py",
    "tools/confirm_action/handler.py",
    "tools/shared/audit.py",
    "tools/shared/aws_config.py",
    "tools/shared/confirm.py",
    "tools/shared/errors.py",
    "tools/shared/hours.py",
    "tools/shared/requests.py",
    "tools/shared/roles.py",
    "tools/shared/tenant_data.py",
    "tools/shared/usage.py",
    "tools/shared/workflow.py",
    "rules/__init__.py",
    "rules/adjustments.py",
    "rules/briefing.py",
    "rules/calendar.py",
    "rules/candidates.py",
    "rules/engine.py",
    "rules/events.py",
    "rules/nudges.py",
    "rules/policy.py",
    "workflows/__init__.py",
    "workflows/approval/__init__.py",
    "workflows/approval/hold.py",
    "workflows/approval/brief.py",
    "workflows/events/__init__.py",
    "workflows/events/calendar.py",
    "workflows/events/publish.py",
    "workflows/nudges/__init__.py",
    "workflows/nudges/run.py",
    "workflows/nudges/send.py",
    "workflows/offboarding/__init__.py",
    "workflows/offboarding/employee.py",
    "workflows/offboarding/tenant.py",
    "workflows/onboarding/__init__.py",
    "workflows/onboarding/steps.py",
    "workflows/policy/__init__.py",
    "workflows/policy/reindex.py",
)
AGENT_MAIN: Final = b'from agent.app import app\n\nif __name__ == "__main__":\n    app.run()\n'
# The runtime starts the agent with `opentelemetry-instrument main.py` and looks for this
# launcher in the zip. pip's own launcher names the build machine's Python, so a portable
# one is written instead; it is the only executable file in the zip.
OTEL_LAUNCHER: Final = (
    "bin/opentelemetry-instrument",
    b"#!/usr/bin/env python3\n"
    b"import sys\n\n"
    b"from opentelemetry.instrumentation.auto_instrumentation import run\n\n"
    b'if __name__ == "__main__":\n'
    b"    sys.exit(run())\n",
)

_SKIP_PARTS: Final = frozenset({"__pycache__", "tests"})
_SKIP_SUFFIXES: Final = (".pyc", ".pyo")


def dependency_files(target: Path) -> list[tuple[str, Path]]:
    """Installed dependency files, without caches and compiled files."""
    entries = []
    for path in sorted(target.rglob("*")):
        relative = path.relative_to(target)
        if path.is_dir() or _SKIP_PARTS & set(relative.parts):
            continue
        if path.suffix in _SKIP_SUFFIXES or relative.parts[0] == "bin":
            continue
        entries.append((relative.as_posix(), path))
    return entries


def write_zip(dest: Path, files: Iterable[tuple[str, Path | bytes]]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    seen: dict[str, Path | bytes] = {}
    for name, source in files:
        seen[name] = source  # later entries (our code) win over dependencies
    directories = sorted({p for name in seen for p in _parents(name)})
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for directory in directories:
            info = zipfile.ZipInfo(directory + "/", FIXED_TIME)
            info.external_attr = (0o40755 << 16) | 0x10
            archive.writestr(info, b"")
        for name in sorted(seen):
            source = seen[name]
            data = source if isinstance(source, bytes) else source.read_bytes()
            info = zipfile.ZipInfo(name, FIXED_TIME)
            mode = 0o100755 if name == OTEL_LAUNCHER[0] else 0o100644
            info.external_attr = mode << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)


def install_group(group: str, target: Path) -> None:
    requirements = subprocess.run(
        [
            "uv",
            "export",
            "--only-group",
            group,
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements.txt",
            "--quiet",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    req_file = target.parent / f"{group}-requirements.txt"
    req_file.write_text(requirements)
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--quiet",
            "--no-deps",
            "--target",
            str(target),
            "--python-version",
            PYTHON,
            "--python-platform",
            PLATFORM,
            "--only-binary",
            ":all:",
            "-r",
            str(req_file),
        ],
        cwd=ROOT,
        check=True,
    )


def sources(paths: Sequence[str]) -> list[tuple[str, Path]]:
    return [(path, ROOT / path) for path in paths]


def build(work: Path) -> list[Path]:
    agent_deps, tools_deps = work / "agent", work / "tools"
    install_group("agent", agent_deps)
    install_group("tools", tools_deps)

    agent_zip, tools_zip = DIST / "agent.zip", DIST / "tools.zip"
    write_zip(
        agent_zip,
        [
            *dependency_files(agent_deps),
            *sources(AGENT_SOURCES),
            ("main.py", AGENT_MAIN),
            OTEL_LAUNCHER,
        ],
    )
    write_zip(tools_zip, [*dependency_files(tools_deps), *sources(TOOLS_SOURCES)])
    agent_version.write(DIST / "agent_version.txt")
    return [agent_zip, tools_zip, DIST / "agent_version.txt"]


def _parents(name: str) -> list[str]:
    parts = name.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        for path in build(Path(tmp)):
            print(f"{path.relative_to(ROOT)}: {path.stat().st_size / 1_000_000:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
