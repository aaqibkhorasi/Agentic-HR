"""publish_pto_events: turn request changes on the table stream into bus events.

The stream carries every change of a REQ# item, so the same status can arrive more than
once (the task token is removed, the briefing is written). Which event a record means
comes from the new image only:

    INSERT with status PENDING   -> PTORequested
    MODIFY  with status APPROVED -> PTOApproved
    MODIFY  with status CANCELLED -> PTOCancelled

Everything else is ignored. To publish once per transition the Lambda records a claim
PK TENANT#<t>#EVENT, SK <request_id>#<detail-type> with a conditional put (expires_at 30
days) after the bus accepts the event. An existing claim means the event is already published.
The claim expires, so a later change of an old request (for example a rewrite when a manager is
deleted) would look like a new transition. A transition whose stamp is more than a day older than
the stream record is stale and is skipped (pto_event_stale); a first publication is never that old
because the stream drops records after an hour.
If the publish fails nothing is claimed and the record is reported as failed, so the stream
retries it and finally sends it to the dead-letter queue. A crash after the publish and
before the claim repeats the event on retry: delivery is at least once, so consumers must be
idempotent on event_id.

The detail holds ids, dates, leave type, hours (integer, hours x 100) and status. It never
holds names, emails or notes.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from typing import Any, Final

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from tools.shared.logs import log_event
from tools.shared.tenant_data import valid_tenant_id

SOURCE: Final = "agentic-hr.pto"
CLAIM_TTL_SECONDS: Final = 30 * 24 * 3600
STALE_AFTER_SECONDS: Final = 24 * 3600

_DESERIALIZER: Final = TypeDeserializer()
_TRANSITIONS: Final = {
    ("INSERT", "PENDING"): ("PTORequested", "created_at"),
    ("MODIFY", "APPROVED"): ("PTOApproved", "decided_at"),
    ("MODIFY", "CANCELLED"): ("PTOCancelled", "cancelled_at"),
}


def _plain(image: dict[str, Any]) -> dict[str, Any]:
    return {k: _DESERIALIZER.deserialize(v) for k, v in image.items()}


def event_for(record: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The (detail-type, detail) a stream record stands for, or None to ignore it.

    Raises ValueError for a request record that cannot be read (bad key, missing field).
    """
    change = record.get("dynamodb") or {}
    image = change.get("NewImage")
    if not image:
        return None
    item = _plain(image)
    sk = item.get("SK")
    if not isinstance(sk, str) or not sk.startswith("REQ#"):
        return None
    transition = _TRANSITIONS.get((str(record.get("eventName")), str(item.get("status"))))
    if transition is None:
        return None
    detail_type, stamp = transition

    parts = str(item.get("PK")).split("#")
    if len(parts) != 4 or parts[0] != "TENANT" or parts[2] != "EMP" or not parts[3]:
        raise ValueError("unexpected request key")
    tenant_id, employee_id = parts[1], parts[3]
    if not valid_tenant_id(tenant_id):
        raise ValueError("invalid tenant id in key")
    request_id = str(item["request_id"])
    detail = {
        "event_id": f"{request_id}#{detail_type}",
        "tenant_id": tenant_id,
        "request_id": request_id,
        "employee_id": employee_id,
        "leave_type": str(item["leave_type"]),
        "start_date": str(item["start"]),
        "end_date": str(item["end"]),
        "hours": int(item["hours"]),
        "status": str(item["status"]),
        "occurred_at": str(item[stamp]),
    }
    return detail_type, detail


def is_stale(record: dict[str, Any], occurred_at: str) -> bool:
    """True when the transition stamp is over a day older than the stream record.

    If either time is missing or unreadable the record is not stale (publish as usual).
    """
    try:
        created = float(record["dynamodb"]["ApproximateCreationDateTime"])
        stamp = datetime.fromisoformat(occurred_at)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return created - stamp.timestamp() > STALE_AFTER_SECONDS
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _claim_key(detail_type: str, detail: dict[str, Any]) -> dict[str, str]:
    return {
        "PK": f"TENANT#{detail['tenant_id']}#EVENT",
        "SK": f"{detail['request_id']}#{detail_type}",
    }


def publish_record(
    table: Any, events: Any, bus_name: str, detail_type: str, detail: dict[str, Any], now: int
) -> bool:
    """Publish once per transition. True when published, False when already published.

    The claim is checked first and written only after the bus accepted the event, so a crash
    between the two can repeat the event on retry but never lose it. A shard's records are
    processed in order by one invocation, so two runs do not race on the same request.
    """
    key = _claim_key(detail_type, detail)
    if table.get_item(Key=key, ConsistentRead=True).get("Item"):
        return False
    result = events.put_events(
        Entries=[
            {
                "Source": SOURCE,
                "DetailType": detail_type,
                "Detail": json.dumps(detail),
                "EventBusName": bus_name,
            }
        ]
    )
    if result.get("FailedEntryCount", 0):
        raise RuntimeError("put_events rejected the entry")
    try:
        table.put_item(
            Item={**key, "expires_at": now + CLAIM_TTL_SECONDS},
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
    return True


def process(
    table: Any, events: Any, bus_name: str, records: list[dict[str, Any]], now: int
) -> dict[str, Any]:
    failures: list[dict[str, str]] = []
    for record in records:
        # A stream batch reports a failed record by its sequence number, not its event id.
        record_id = str((record.get("dynamodb") or {}).get("SequenceNumber", ""))
        try:
            found = event_for(record)
            if found is None:
                continue
            detail_type, detail = found
            if is_stale(record, detail["occurred_at"]):
                log_event("pto_event_stale", tenant_id=detail["tenant_id"], detail_type=detail_type)
                continue
            published = publish_record(table, events, bus_name, detail_type, detail, now)
            log_event(
                "pto_event_published" if published else "pto_event_duplicate",
                tenant_id=detail["tenant_id"],
                detail_type=detail_type,
            )
        except (KeyError, ValueError, TypeError) as exc:
            # A record that cannot be read will not improve on retry: skip and log.
            log_event("pto_event_skipped", record_id=record_id, reason=type(exc).__name__)
        except Exception as exc:
            log_event("pto_event_failed", record_id=record_id, reason=type(exc).__name__)
            failures.append({"itemIdentifier": record_id})
    return {"batchItemFailures": failures}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return process(
        table,
        boto3.client("events"),
        os.environ["EVENT_BUS_NAME"],
        event.get("Records", []),
        int(time.time()),
    )
