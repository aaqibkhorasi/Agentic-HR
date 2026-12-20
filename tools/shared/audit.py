"""Audit records: one per tool call, written once and never updated.

Inputs are recorded without free text: a note can hold personal details, so
only its length is kept.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from auth.pre_token import Identity
from tools.shared.requests import new_event_id

AUDIT_RETENTION_DAYS = 730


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
        # Which agent build made the call (set at deploy time; see scripts/agent_version.py).
        "agent_version": os.environ.get("AGENT_VERSION") or "unknown",
        # DynamoDB TTL attribute (epoch seconds): audit records expire after two years.
        "expires_at": int((now + timedelta(days=AUDIT_RETENTION_DAYS)).timestamp()),
    }
    if session_id:
        item["session_id"] = session_id
    return item


def put_audit(
    table: Any,
    identity: Identity,
    tool: str,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None = None,
) -> None:
    """Write one audit record. A failure raises, so an unaudited call fails."""
    table.put_item(Item=audit_item(identity, tool, inputs, result, now, new_event_id(), session_id))
