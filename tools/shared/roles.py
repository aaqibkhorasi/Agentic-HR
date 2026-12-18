"""Roles that may use the approver tools. Checked inside each tool, not only in the agent."""

from __future__ import annotations

from typing import Final

APPROVER_ROLES: Final = frozenset({"manager", "hr"})
NOT_APPROVER_MESSAGE: Final = "Only managers and HR can do this."


def not_allowed() -> dict[str, str]:
    return {"status": "NOT_ALLOWED", "message": NOT_APPROVER_MESSAGE}
