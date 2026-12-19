"""brief: the approval workflow's briefing step.

Step Functions invokes this just before the manager is told about a request. The
step builds the briefing (facts and flags, decided in code by rules/briefing.py),
optionally asks the model for one short summary sentence, and stores the result
on the request. It never recommends approve or reject.

Leave types the tenant's policy protects get only a label and no model call.
The summary is kept only when validate_summary accepts it; otherwise the facts
and flags stand alone and summary_status says why (rejected, error, skipped).

Keys the step writes (the Lambda's data role needs UpdateItem on the first and third,
PutItem on the second), see WRITTEN_KEYS:
- the request item itself, TENANT#<t>#EMP#<e> / REQ#...  (SET briefing, if PENDING, not yet briefed)
- the audit record, TENANT#<t>#AUDIT#<yyyy-mm-dd> / TS#...
- the usage item, TENANT#<t>#USAGE#<yyyy-mm> / DAY#<dd>  (token counts)

A request that is missing, no longer PENDING or already briefed (a duplicate
execution) is not briefed: nothing is written and no audit record is made.
Keys come only from the event's pk and sk.
One audit record per briefing holds counts and codes only, never text or names.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from rules.briefing import (
    MAX_SUMMARY_CHARS,
    Briefing,
    PeerLeave,
    build_briefing,
    validate_summary,
)
from rules.events import events_from_list
from rules.policy import policy_from_dict
from tools.shared.audit import audit_item
from tools.shared.logs import log_event
from tools.shared.requests import PENDING, employee_requests, new_event_id, peer_ids
from tools.shared.tenant_data import tenant_table
from tools.shared.usage import over_budget, record_usage

WRITTEN_KEYS: Final = (
    "TENANT#<t>#EMP#<e> / REQ#<start>#<request_id>",
    "TENANT#<t>#AUDIT#<yyyy-mm-dd> / TS#<timestamp>#<event_id>",
    "TENANT#<t>#USAGE#<yyyy-mm> / DAY#<dd>",
)
MAX_TOKENS: Final = 200
SYSTEM_PROMPT: Final = (
    "You write a short note for a manager about a leave request. Write one or two plain "
    "sentences that restate only the facts and flags you are given. Do not mention dates. "
    "Do not give advice or an opinion about the request. Use the words 'booked leave' for "
    "leave that is already booked. Use only numbers that appear in the facts. "
    f"The note must be under {MAX_SUMMARY_CHARS} characters, in one or two sentences. "
    "Do not say that there are no flags. Do not restate facts that have nothing to report."
)


def utc_now() -> datetime:
    return datetime.now(UTC)


BEDROCK_CONFIG: Final = Config(
    read_timeout=8, connect_timeout=3, retries={"mode": "standard", "total_max_attempts": 2}
)
EVENT_FLAG: Final = "TEAM_EVENT"
EVENT_FLAG_PROMPT_TEXT: Final = "A team event overlaps this request."
_client: Any = None


def bedrock_client() -> Any:
    """The bedrock-runtime client, built once per container."""
    global _client
    if _client is None:
        _client = boto3.client("bedrock-runtime", config=BEDROCK_CONFIG)
    return _client


def brief(
    table: Any, bedrock: Any, event: dict[str, Any], now: datetime, model_id: str
) -> dict[str, Any]:
    pk, sk = _parse(event)
    tenant_id = pk.split("#")[1]
    employee_id = pk.split("#EMP#", 1)[-1]
    identity = Identity(tenant_id, "workflow", "system")

    item = table.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item")
    # A request that already has a briefing was briefed by another execution: no model call.
    if item is None or item.get("status") != PENDING or item.get("briefing") is not None:
        return _not_briefed(tenant_id)

    tenant_key = f"TENANT#{tenant_id}"
    meta = table.get_item(Key={"PK": tenant_key, "SK": "META"}, ConsistentRead=True)["Item"]
    employee = table.get_item(
        Key={"PK": tenant_key, "SK": f"EMP#{employee_id}"}, ConsistentRead=True
    ).get("Item")
    if employee is None:
        raise RuntimeError("requester not found")
    policy = policy_from_dict(meta["policy"])
    leave_type = str(item["leave_type"])
    start, end = date.fromisoformat(item["start"]), date.fromisoformat(item["end"])
    request_hours = int(item["hours"])

    balance = table.get_item(Key={"PK": pk, "SK": f"BAL#{leave_type}"}, ConsistentRead=True)["Item"]
    # Submitting moves hours from available to pending, so the stored available hours are
    # already net of every pending request, this one included. build_briefing wants the
    # balance before any pending request (available + pending) and the other pending hours.
    pending_total = int(balance["hours_pending"])
    other_pending = max(pending_total - request_hours, 0)

    manager_id = employee.get("manager_id")
    peers = peer_ids(table, Identity(tenant_id, employee_id, "employee"), manager_id)
    leaves = [
        PeerLeave(
            peer, date.fromisoformat(r["start"]), date.fromisoformat(r["end"]), str(r["status"])
        )
        for peer in peers
        for r in employee_requests(table, Identity(tenant_id, peer, "employee"), peer, end)
        if date.fromisoformat(r["end"]) >= start
    ]
    briefing = build_briefing(
        policy,
        leave_type=leave_type,
        start=start,
        end=end,
        hours=request_hours,
        department=str(employee["department"]),
        available_hours=int(balance["hours_available"]) + pending_total,
        pending_hours=other_pending,
        peers=leaves,
        team_size=len(peers),
        events=events_from_list(meta.get("team_events")),
        today=now.date(),
    )

    created = now.isoformat(timespec="milliseconds")
    stored: dict[str, Any] = {**briefing.to_dict(), "created_at": created}
    if briefing.facts is None:
        stored["summary_status"] = "protected"
    else:
        summary, status = _summary(identity, table, bedrock, briefing, model_id, now)
        stored["summary_status"] = status
        stored["model_id"] = model_id
        if summary is not None:
            stored["summary"] = summary

    try:
        table.update_item(
            Key={"PK": pk, "SK": sk},
            UpdateExpression="SET briefing = :b",
            ConditionExpression="#s = :pending AND attribute_not_exists(briefing)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":b": stored, ":pending": PENDING},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return _not_briefed(tenant_id)

    table.put_item(
        Item=audit_item(
            identity,
            "brief",
            {"request_id": item["request_id"]},
            _audit_summary(leave_type, briefing, stored["summary_status"]),
            now,
            new_event_id(),
        )
    )
    log_event(
        "approval_brief", tenant_id=tenant_id, briefed=True, summary_status=stored["summary_status"]
    )
    return {
        "briefed": True,
        "request_id": item["request_id"],
        "summary_status": stored["summary_status"],
    }


def _parse(event: dict[str, Any]) -> tuple[str, str]:
    values = []
    for key in ("pk", "sk"):
        value = event.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{key} is required")
        values.append(value)
    pk, sk = values
    parts = pk.split("#")
    if len(parts) < 4 or parts[0] != "TENANT" or not parts[1] or parts[2] != "EMP" or not parts[3]:
        raise ValueError("pk must be TENANT#<tenant_id>#EMP#<employee_id>")
    return pk, sk


def _not_briefed(tenant_id: str) -> dict[str, Any]:
    log_event("approval_brief", tenant_id=tenant_id, briefed=False)
    return {"briefed": False}


@dataclass(frozen=True)
class Summary:
    """What the model said about a briefing and whether the code accepted it."""

    text: str | None  # the reply, also when it was rejected; None when the call failed
    status: str  # ok, rejected or error
    reason: str | None  # the validate_summary reason code when rejected
    tokens_in: int = 0
    tokens_out: int = 0


def summary_prompt(briefing: Briefing) -> str:
    """The user message sent to the model for a briefing that has facts."""
    facts = briefing.facts
    if facts is None:
        raise ValueError("a protected briefing has no summary")
    return json.dumps(
        {
            "facts": facts.prompt_lines(),
            "flags": [
                EVENT_FLAG_PROMPT_TEXT if f.code == EVENT_FLAG else f.text for f in briefing.flags
            ],
        }
    )


def generate_summary(bedrock: Any, model_id: str, briefing: Briefing) -> Summary:
    """Ask the model for the summary sentence and validate it. Never raises.

    One model call. Shared with the briefing eval so both use the same prompt and checks.
    """
    facts = briefing.facts
    if facts is None:
        raise ValueError("a protected briefing has no summary")
    tokens_in = tokens_out = 0
    try:
        response = bedrock.converse(
            modelId=model_id,
            system=[{"text": SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": [{"text": summary_prompt(briefing)}]}],
            inferenceConfig={"maxTokens": MAX_TOKENS, "temperature": 0},
        )
        usage = response.get("usage") or {}
        tokens_in = int(usage.get("inputTokens", 0) or 0)
        tokens_out = int(usage.get("outputTokens", 0) or 0)
        text = "".join(
            str(part.get("text", "")) for part in response["output"]["message"]["content"]
        )
        text = " ".join(text.split())
    except Exception as exc:  # noqa: BLE001 - a failed summary must never block the briefing
        log_event("brief_summary_failed", error=type(exc).__name__)
        return Summary(None, "error", None, tokens_in, tokens_out)
    reason = validate_summary(text, facts)
    return Summary(text, "ok" if reason is None else "rejected", reason, tokens_in, tokens_out)


def _summary(
    identity: Identity,
    table: Any,
    bedrock: Any,
    briefing: Briefing,
    model_id: str,
    now: datetime,
) -> tuple[str | None, str]:
    """(summary text or None, summary_status) for a briefing that has facts."""
    if briefing.facts is None:
        return None, "protected"
    if over_budget(identity, table=table, now=now):
        return None, "skipped"
    result = generate_summary(bedrock, model_id, briefing)
    try:
        if result.tokens_in or result.tokens_out:
            record_usage(identity, result.tokens_in, result.tokens_out, table=table, now=now)
    except Exception as exc:  # noqa: BLE001 - a failed summary must never block the briefing
        log_event("brief_summary_failed", tenant_id=identity.tenant_id, error=type(exc).__name__)
        return None, "error"
    return (result.text if result.status == "ok" else None), result.status


def _audit_summary(leave_type: str, briefing: Briefing, status: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "leave_type": leave_type,
        "protected": briefing.facts is None,
        "flags": [f.code for f in briefing.flags],
        "summary_status": status,
    }
    if briefing.facts is not None:
        out["peers_off_max"] = briefing.facts.peers_off_max
        out["days_with_peers_off"] = briefing.facts.days_with_peers_off
        out["team_size"] = briefing.facts.team_size
        out["events"] = len(briefing.facts.events)
    return out


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    pk, _ = _parse(event)
    identity = Identity(pk.split("#")[1], "workflow", "system")
    table = tenant_table(identity, os.environ["TABLE_NAME"], tool="brief")
    return brief(table, bedrock_client(), event, utc_now(), os.environ["MODEL_ID"])
