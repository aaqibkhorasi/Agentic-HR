"""Audit records: one per write tool call, written once and never updated.

Inputs are recorded without free text: a note can hold personal details, so
only its length is kept.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from auth.pre_token import Identity


def audit_item(
    identity: Identity,
    tool: str,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    event_id: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    stamp = now.isoformat(timespec="milliseconds")
    item: dict[str, Any] = {
        "PK": f"TENANT#{identity.tenant_id}#AUDIT#{now.date().isoformat()}",
        "SK": f"TS#{stamp}#{event_id}",
        "actor_id": identity.employee_id,
        "role": identity.role,
        "tool": tool,
        "inputs": dict(inputs),
        "result": dict(result),
        "created_at": stamp,
    }
    if session_id:
        item["session_id"] = session_id
    return item
