"""Which roles may use which tools. Checked in code: in each tool, in the gateway interceptor
and in the agent, from this one table.

The gateway names tools `<target>___<tool>`; permissions use the tool part. A tool that is not
listed here is refused by the interceptor and never offered to the model.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from auth.pre_token import ROLES

APPROVER_ROLES: Final = frozenset({"manager", "hr"})
NOT_APPROVER_MESSAGE: Final = "Only managers and HR can do this."


def not_allowed() -> dict[str, str]:
    return {"status": "NOT_ALLOWED", "message": NOT_APPROVER_MESSAGE}


EVERYONE: Final = frozenset(ROLES)
# hr is included because the tenant's top approver approves people with no manager.
MANAGERS: Final = APPROVER_ROLES

TOOL_ROLES: Final[Mapping[str, frozenset[str]]] = {
    "search_policy": EVERYONE,
    "get_pto_balance": EVERYONE,
    # Everyone books, lists and cancels their own time off; the tools check ownership.
    "submit_pto_request": EVERYONE,
    "cancel_pto_request": EVERYONE,
    "get_my_requests": EVERYONE,
    # Everyone may ask HR to follow up; the ticket is filed under the caller.
    "escalate_to_hr": EVERYONE,
    # Everyone searches for dates for themselves; the tool reads only counts of the team.
    "find_candidate_dates": EVERYONE,
    # Approvers only; decide_request also checks the request is waiting on the caller.
    "list_pending_approvals": MANAGERS,
    "decide_request": MANAGERS,
    "get_team_calendar": MANAGERS,
}

# The gateway target that holds each tool (infra/modules/agent/gateway.tf, one tool each).
# The gateway names its tools `<target>___<tool>`.
TOOL_TARGETS: Final[Mapping[str, str]] = {
    "search_policy": "policy",
    "get_pto_balance": "pto",
    "submit_pto_request": "submit",
    "cancel_pto_request": "cancel",
    "escalate_to_hr": "escalate",
    "get_my_requests": "requests",
    "find_candidate_dates": "dates",
    "list_pending_approvals": "approvals",
    "decide_request": "decide",
    "get_team_calendar": "calendar",
}


def base_name(name: str) -> str:
    return name.split("___", 1)[-1]


def is_allowed(name: str, role: str) -> bool:
    return role in TOOL_ROLES.get(base_name(name), frozenset())


def gateway_tool(name: str) -> str | None:
    """The tool behind a gateway tool name `<target>___<tool>`, or None.

    None when the name has no target prefix, names an unknown tool, or names the wrong target
    for the tool. The gateway only ever lists prefixed names, so nothing else is valid.
    """
    target, sep, tool = name.partition("___")
    if not sep or TOOL_TARGETS.get(tool) != target:
        return None
    return tool
