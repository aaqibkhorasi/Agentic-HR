"""The gateway's tool list, the role table and the tools/ directories must agree.

Parsed from infra/modules/agent/gateway.tf with regexes (no HCL dependency). A tool that is in
the gateway but not in TOOL_ROLES is refused by the interceptor; one in TOOL_ROLES but not in
the gateway is offered to nobody. Either is a bug this test names.
"""

from __future__ import annotations

import re
from pathlib import Path

from tools.shared.roles import TOOL_ROLES, TOOL_TARGETS

ROOT = Path(__file__).resolve().parents[2]
GATEWAY_TF = ROOT / "infra" / "modules" / "agent" / "gateway.tf"
TOOLS_DIR = ROOT / "tools"

# Directories under tools/ that are not gateway tools: shared code, the gateway request
# interceptor, and handlers behind the HTTP API (confirm, admin and inbox), not the gateway.
NOT_GATEWAY_TOOLS = {"shared", "interceptor", "admin_api", "inbox_api", "confirm_action"}

TARGET_RE = re.compile(
    r'resource "aws_bedrockagentcore_gateway_target" "(?P<res>\w+)" \{(?P<body>.*?)\n\}\n',
    re.DOTALL,
)


def gateway_targets() -> dict[str, tuple[str, str]]:
    """tool name -> (target name, lambda key), from each gateway target resource."""
    found: dict[str, tuple[str, str]] = {}
    for match in TARGET_RE.finditer(GATEWAY_TF.read_text()):
        body = match["body"]
        target = re.search(r'^\s*name\s*=\s*"([^"]+)"', body, re.MULTILINE)
        lambda_key = re.search(r'function\["(\w+)"\]', body)
        tool = re.search(r'inline_payload \{\s*name\s*=\s*"([^"]+)"', body)
        assert target and lambda_key and tool, f"cannot parse gateway target {match['res']}"
        assert tool[1] not in found, f"gateway exposes tool {tool[1]!r} twice"
        assert lambda_key[1] == tool[1], (
            f"gateway target {match['res']}: tool {tool[1]!r} calls lambda {lambda_key[1]!r}"
        )
        found[tool[1]] = (target[1], lambda_key[1])
    return found


def test_gateway_file_has_targets() -> None:
    assert len(gateway_targets()) >= 10


def test_gateway_tools_equal_the_roles_table() -> None:
    gateway = set(gateway_targets())
    roles = set(TOOL_ROLES)

    assert gateway - roles == set(), (
        f"in gateway.tf but missing from TOOL_ROLES (nobody may call it): {sorted(gateway - roles)}"
    )
    assert roles - gateway == set(), (
        f"in TOOL_ROLES but missing from gateway.tf (never offered): {sorted(roles - gateway)}"
    )


def test_tool_targets_match_the_gateway() -> None:
    gateway = {tool: target for tool, (target, _) in gateway_targets().items()}

    for tool in sorted(set(gateway) | set(TOOL_TARGETS)):
        assert gateway.get(tool) == TOOL_TARGETS.get(tool), (
            f"tool {tool!r}: gateway.tf target is {gateway.get(tool)!r}, "
            f"TOOL_TARGETS says {TOOL_TARGETS.get(tool)!r}"
        )


def test_every_role_allowlist_entry_exists_in_the_gateway() -> None:
    gateway = set(gateway_targets())

    for tool, roles in TOOL_ROLES.items():
        assert roles, f"tool {tool!r} is allowed for no role"
        assert tool in gateway, f"tool {tool!r} is allowed for {sorted(roles)} but not in gateway"


def test_every_tool_directory_has_a_gateway_target() -> None:
    gateway = set(gateway_targets())
    directories = {
        p.name
        for p in TOOLS_DIR.iterdir()
        if p.is_dir() and not p.name.startswith("__") and (p / "handler.py").exists()
    }
    tool_dirs = directories - NOT_GATEWAY_TOOLS

    assert tool_dirs - gateway == set(), (
        f"tools/ handler directories with no gateway target: {sorted(tool_dirs - gateway)}"
    )
    assert gateway - tool_dirs == set(), (
        f"gateway tools with no tools/<name>/handler.py: {sorted(gateway - tool_dirs)}"
    )
    assert NOT_GATEWAY_TOOLS & gateway == set(), "a non-gateway directory is in the gateway"
