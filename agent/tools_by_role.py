"""Which tools each role may use lives in tools.shared.roles; re-exported for the agent.

A tool that is not listed is never offered to the model. The gateway interceptor and each
tool check the role too, so this filter is not the only check.
"""

from __future__ import annotations

from tools.shared.roles import EVERYONE, MANAGERS, TOOL_ROLES, base_name, is_allowed

__all__ = ["EVERYONE", "MANAGERS", "TOOL_ROLES", "base_name", "is_allowed"]
