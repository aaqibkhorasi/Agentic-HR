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


def base_name(name: str) -> str:
    return name.split("___", 1)[-1]


def is_allowed(name: str, role: str) -> bool:
    return role in TOOL_ROLES.get(base_name(name), frozenset())
