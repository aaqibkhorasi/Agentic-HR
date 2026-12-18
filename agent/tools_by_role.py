"""Which tools each role may use. Enforced in code, not in the prompt.

The gateway names tools `<target>___<tool>`; permissions use the tool part.
A tool that is not listed here is never offered to the model. Each tool also
reads the caller's identity itself, so this filter is not the only check.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from auth.pre_token import ROLES

EVERYONE: Final = frozenset(ROLES)
# hr is included because the tenant's top approver approves people with no manager.
MANAGERS: Final = frozenset({"manager", "hr"})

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
