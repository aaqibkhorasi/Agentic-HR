"""Compute the agent version: a short hash of what decides the agent's behaviour.

    python -m scripts.agent_version        # prints the version
    python -m scripts.agent_version --write   # also writes dist/agent_version.txt

The version is the first 12 hex characters of a sha256 over, in order:

1. the bytes of the files in CODE_FILES: the prompt, the tool roles and the role definitions
   (agent/), the gateway tool schemas and descriptions the model reads
   (infra/modules/agent/gateway.tf), the interceptor's role filter, the briefing prompt and
   its validator, and the locked dependencies (uv.lock);
2. the model id, parsed from `model_id = "..."` in the dev environment's locals
   (infra/envs/dev/main.tf), the one place the model is configured;
3. the bytes of the guardrail definition (infra/modules/agent/guardrail.tf), which
   holds every guardrail setting;
4. the eval case files (evals/cases/*.toml, sorted by name), so a case cannot be dropped or
   loosened while the committed scores still match.

Files are read as bytes; only line endings are normalised (CRLF to LF), so the
hash is the same on every machine. Each part is length-prefixed with its name, so
moving text between two parts changes the hash.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parent.parent
DIST: Final = ROOT / "dist"
VERSION_LENGTH: Final = 12

CODE_FILES: Final = (
    "agent/prompt.py",
    "agent/app.py",
    "agent/grounding.py",
    "agent/tools_by_role.py",
    "tools/shared/roles.py",
    "tools/interceptor/handler.py",
    "infra/modules/agent/gateway.tf",
    "workflows/approval/brief.py",
    "rules/briefing.py",
    "uv.lock",
)
CASES_DIR: Final = "evals/cases"
MODEL_FILE: Final = "infra/envs/dev/main.tf"
GUARDRAIL_FILE: Final = "infra/modules/agent/guardrail.tf"
_MODEL_ID: Final = re.compile(r'^\s*model_id\s*=\s*"([^"\n]+)"\s*$', re.MULTILINE)


def model_id(main_tf: Path) -> str:
    """The model id from the dev environment's `model_id = "..."` local."""
    matches = _MODEL_ID.findall(main_tf.read_text(encoding="utf-8"))
    if len(matches) != 1:
        raise ValueError(f"expected exactly one model_id assignment in {main_tf}")
    return str(matches[0])


def _bytes(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def compute(
    root: Path = ROOT,
    code_files: tuple[str, ...] = CODE_FILES,
    model_file: str = MODEL_FILE,
    guardrail_file: str = GUARDRAIL_FILE,
    cases_dir: str = CASES_DIR,
) -> str:
    parts: list[tuple[str, bytes]] = [(name, _bytes(root / name)) for name in code_files]
    parts.extend(
        (f"{cases_dir}/{case.name}", _bytes(case))
        for case in sorted((root / cases_dir).glob("*.toml"))
    )
    parts.append(("model_id", model_id(root / model_file).encode()))
    parts.append(("guardrail", _bytes(root / guardrail_file)))
    digest = hashlib.sha256()
    for name, data in parts:
        digest.update(f"{name}:{len(data)}\n".encode())
        digest.update(data)
    return digest.hexdigest()[:VERSION_LENGTH]


def write(dest: Path = DIST / "agent_version.txt") -> str:
    version = compute()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(version + "\n")
    return version


def main(argv: list[str]) -> int:
    print(write() if "--write" in argv else compute())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
