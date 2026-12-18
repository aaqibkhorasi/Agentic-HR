"""escalate_to_hr tool: open an HR ticket for the caller.

Identity comes only from the interceptor's headers; the event holds only the
model's arguments (topic, details), and anything else in it is ignored.

One transaction puts the ticket (in the HR queue index), the idempotency record
and the audit record. The idempotency key comes from the caller and a hash of
the normalised topic plus the UTC date, so the same question twice in a day
opens one ticket and the second call returns the first reply.

Without the employee's confirmation the call only stores a proposal and answers
NEEDS_CONFIRMATION (see tools/shared/confirm.py); no ticket is opened. The topic and
details are part of the confirmed action, because HR reads them. With the
confirmation, the same transaction also spends it.

The audit record holds the ticket id and the lengths of the text, never the text.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import time
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.shared.audit import audit_item
from tools.shared.confirm import action_id, consume_item, is_confirmed, propose
from tools.shared.errors import guarded
from tools.shared.identity import identity_from_context, session_id_from_context
from tools.shared.logs import elapsed_ms, log_event, tool_name
from tools.shared.requests import (
    employee_pk,
    failed_conditions,
    idempotency_item,
    new_event_id,
    stored_result,
)
from tools.shared.tenant_data import tenant_table

TOOL: Final = "escalate_to_hr"
MAX_TOPIC: Final = 120
MAX_DETAILS: Final = 1000
OPEN: Final = "OPEN"
OPENED: Final = "OPENED"


class InvalidInput(ValueError):
    pass


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_ticket_id() -> str:
    return "t_" + secrets.token_hex(6)


def hr_queue_pk(identity: Identity) -> str:
    return f"TENANT#{identity.tenant_id}#HRQUEUE"


def escalation_key(identity: Identity, topic: str, now: datetime) -> str:
    """Per employee, topic and UTC day: the same question twice in a day is one ticket."""
    normalised = " ".join(topic.lower().split())
    raw = "|".join((identity.tenant_id, identity.employee_id, normalised, now.date().isoformat()))
    return "escalate-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def _clean(value: Any, name: str, limit: int, allow_lines: bool) -> str:
    if not isinstance(value, str):
        raise InvalidInput(f"{name} must be text")
    text = value.strip()
    for ch in text:
        if unicodedata.category(ch) == "Cc" and not (allow_lines and ch in "\n\t"):
            raise InvalidInput(f"{name} must not contain control characters")
    if len(text) > limit:
        raise InvalidInput(f"{name} must be at most {limit} characters")
    return text


def _parse(args: Mapping[str, Any]) -> tuple[str, str | None]:
    topic = _clean(args.get("topic"), "topic", MAX_TOPIC, allow_lines=False)
    if not topic:
        raise InvalidInput("topic is required")
    raw = args.get("details")
    if raw is None:
        return topic, None
    details = _clean(raw, "details", MAX_DETAILS, allow_lines=True)
    return topic, details or None


def escalate(
    identity: Identity,
    args: Mapping[str, Any],
    table: Any,
    now: datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    try:
        topic, details = _parse(args)
    except InvalidInput as exc:
        invalid = {"status": "INVALID_INPUT", "message": str(exc)}
        _audit(table, identity, {}, invalid, now, session_id)
        return invalid

    key = escalation_key(identity, topic, now)
    inputs = {"topic_chars": len(topic), "details_chars": len(details or "")}
    previous = stored_result(table, identity, key)
    if previous is not None:
        return _replay(table, identity, inputs, previous, now, session_id)

    params = {"topic": topic, "details": details or ""}
    action = action_id(TOOL, params)
    if not is_confirmed(table, identity, action, now):
        return _propose(table, identity, params, inputs, now, session_id)

    ticket_id = new_ticket_id()
    created = now.isoformat(timespec="milliseconds")
    result = {"status": OPENED, "ticket_id": ticket_id, "message": "HR will contact you."}
    ticket: dict[str, Any] = {
        "PK": employee_pk(identity),
        "SK": f"TICKET#{created}#{ticket_id}",
        "ticket_id": ticket_id,
        "topic": topic,
        "status": OPEN,
        "created_at": created,
        "GSI1PK": hr_queue_pk(identity),
        "GSI1SK": f"{created}#{ticket_id}",
    }
    if details:
        ticket["details"] = details
    name = table.name
    try:
        table.meta.client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": name,
                        "Item": ticket,
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": name,
                        "Item": idempotency_item(identity, key, result, now),
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                {
                    "Put": {
                        "TableName": name,
                        "Item": _audit_item(identity, inputs, result, now, session_id),
                    }
                },
                consume_item(name, identity, action, now),
            ]
        )
    except ClientError as exc:
        failed = failed_conditions(exc)
        if len(failed) > 1 and failed[1]:
            won = stored_result(table, identity, key) or result
            return _replay(table, identity, inputs, won, now, session_id)
        if len(failed) > 3 and failed[3]:
            # The confirmation expired or was spent since the check: no ticket was opened.
            return _propose(table, identity, params, inputs, now, session_id)
        raise
    return result


def _propose(
    table: Any,
    identity: Identity,
    params: Mapping[str, Any],
    inputs: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    reply = {"status": "NEEDS_CONFIRMATION", "action_id": action_id(TOOL, params)}
    audit = _audit_item(identity, inputs, reply, now, session_id)
    return propose(table, identity, TOOL, params, now, audit)


def _audit_item(
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    summary = {
        k: v for k, v in result.items() if k in ("status", "ticket_id", "replay", "action_id")
    }
    summary.update({k: v for k, v in inputs.items() if k in ("topic_chars", "details_chars")})
    return audit_item(identity, TOOL, inputs, summary, now, new_event_id(), session_id)


def _replay(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    stored: dict[str, Any],
    now: datetime,
    session_id: str | None,
) -> dict[str, Any]:
    """A repeat of a call that already ran: audit it as its own call, return the stored reply."""
    _audit(table, identity, inputs, {**stored, "replay": True}, now, session_id)
    return stored


def _audit(
    table: Any,
    identity: Identity,
    inputs: Mapping[str, Any],
    result: Mapping[str, Any],
    now: datetime,
    session_id: str | None,
) -> None:
    table.put_item(Item=_audit_item(identity, inputs, result, now, session_id))


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    started = time.monotonic()
    identity = identity_from_context(context)
    session_id = session_id_from_context(context)

    def run(table: Any) -> dict[str, Any]:
        result = escalate(identity, event, table, utc_now(), session_id)
        log_event(
            "tool_call",
            tool=tool_name(context) or TOOL,
            tenant_id=identity.tenant_id,
            status=result["status"],
            latency_ms=elapsed_ms(started),
        )
        return result

    return guarded(
        identity,
        TOOL,
        session_id,
        started,
        lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool="escalate_to_hr"),
        run,
    )
