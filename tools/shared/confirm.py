"""Confirm before acting: a write tool does nothing until the employee has pressed Confirm.

The first call of a write tool validates the action and stores a PROPOSED
confirmation item, then answers NEEDS_CONFIRMATION. Only the confirm route
(called by the client after the employee clicks Confirm, never by the model)
flips the item to CONFIRMED. The next call with the same values consumes the
item in the same transaction as its writes, so one confirmation allows exactly
one action.

Confirmation item (every key starts with TENANT#<tenant_id>):

    PK TENANT#t / SK CONFIRM#<employee_id>#<action_id>
    tool, action (the normalized params), status PROPOSED|CONFIRMED,
    created_at, confirmed_at, expires_at (epoch seconds; the table's TTL
    attribute, and also checked here because TTL deletion is lazy)

The action id is a hash of the tool name and the normalized params, so the same
action always has the same id and any change to it needs a new confirmation.
The id is also scoped to the employee by the sort key.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from botocore.exceptions import ClientError

from auth.pre_token import Identity

NEEDS_CONFIRMATION: Final = "NEEDS_CONFIRMATION"
PROPOSED: Final = "PROPOSED"
CONFIRMED: Final = "CONFIRMED"
CONFIRMATION_TTL: Final = timedelta(minutes=15)
# propose() puts the confirmation item first in its transaction, so a cancellation reason at
# this index is about the confirmation condition. Keep it first if the items are reordered.
CONFIRMATION_ITEM_INDEX: Final = 0


def action_id(tool: str, params: Mapping[str, Any]) -> str:
    """Stable id of one action: same tool and params give the same id."""
    canonical = json.dumps({"tool": tool, "params": dict(params)}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def confirmation_key(identity: Identity, action: str) -> dict[str, str]:
    return {
        "PK": f"TENANT#{identity.tenant_id}",
        "SK": f"CONFIRM#{identity.employee_id}#{action}",
    }


def _expires_at(now: datetime) -> int:
    return int((now + CONFIRMATION_TTL).timestamp())


def is_confirmed(table: Any, identity: Identity, action: str, now: datetime) -> bool:
    """True if this employee has a live CONFIRMED item for the action."""
    item = table.get_item(Key=confirmation_key(identity, action), ConsistentRead=True).get("Item")
    return (
        item is not None
        and item.get("status") == CONFIRMED
        and int(item["expires_at"]) > int(now.timestamp())
    )


def consume_item(table_name: str, identity: Identity, action: str, now: datetime) -> dict[str, Any]:
    """The transaction item that spends the confirmation; it fails if it is gone or expired."""
    return {
        "Delete": {
            "TableName": table_name,
            "Key": confirmation_key(identity, action),
            "ConditionExpression": "#status = :confirmed AND expires_at > :now",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":confirmed": CONFIRMED,
                ":now": int(now.timestamp()),
            },
        }
    }


def propose(
    table: Any,
    identity: Identity,
    tool: str,
    params: Mapping[str, Any],
    now: datetime,
    audit: Mapping[str, Any],
) -> dict[str, Any]:
    """Store (or refresh) the PROPOSED item with the call's audit record; return the reply.

    A live CONFIRMED item is never overwritten. An expired one is replaced.
    """
    action = action_id(tool, params)
    item = {
        **confirmation_key(identity, action),
        "tool": tool,
        "action": dict(params),
        "status": PROPOSED,
        "created_at": now.isoformat(timespec="milliseconds"),
        "expires_at": _expires_at(now),
    }
    name = table.name
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": name,
                        "Item": item,
                        "ConditionExpression": "attribute_not_exists(PK) OR #status = :proposed "
                        "OR expires_at <= :now",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":proposed": PROPOSED,
                            ":now": int(now.timestamp()),
                        },
                    }
                },
                {"Put": {"TableName": name, "Item": dict(audit)}},
            ]
        )
    except ClientError as exc:
        # Confirmed in the meantime: nothing to refresh. The reply is the same and the
        # next call will use the confirmation. The call itself is still audited.
        if not _confirmation_condition_failed(exc):
            raise
        table.put_item(Item=dict(audit))
    return needs_confirmation(tool, action, params)


def _confirmation_condition_failed(exc: ClientError) -> bool:
    """True if the transaction was cancelled because the confirmation item's condition failed."""
    if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return False
    reasons = exc.response.get("CancellationReasons") or []
    return (
        len(reasons) > CONFIRMATION_ITEM_INDEX
        and reasons[CONFIRMATION_ITEM_INDEX].get("Code") == "ConditionalCheckFailed"
    )


def needs_confirmation(tool: str, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": NEEDS_CONFIRMATION,
        "action_id": action,
        "tool": tool,
        "action": dict(params),
        "expires_in_seconds": int(CONFIRMATION_TTL.total_seconds()),
        "message": "Nothing has been done yet. Tell the employee exactly what will happen and "
        "ask them to press Confirm.",
    }
