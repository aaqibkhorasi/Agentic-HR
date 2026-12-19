"""send_nudge: the one write of the nightly nudges.

One nudge per person per topic per ISO week. The rate limit and the idempotency are one
conditional put of a claim item:

    PK TENANT#<t>#NUDGE#<recipient>, SK TOPIC#<topic>#WEEK#<ISO year>-W<week>

with expires_at (epoch seconds, 21 days later) so the table's TTL removes it. If the put
fails its condition the nudge is skipped ("rate_limited"). Otherwise the notice is
published, then one audit record is written. If the publish fails the claim is deleted and
the error is raised, so a later run can try again. The audit record holds the topic and
the recipient only, never the nudge text.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from botocore.exceptions import ClientError

from auth.pre_token import Identity
from rules.nudges import Nudge
from tools.shared.audit import audit_item
from tools.shared.logs import log_event
from tools.shared.requests import new_event_id

CLAIM_TTL: Final = timedelta(days=21)
SENT: Final = "sent"
RATE_LIMITED: Final = "rate_limited"
Outcome = Literal["sent", "rate_limited"]


def iso_week(now: datetime) -> str:
    year, week, _ = now.isocalendar()
    return f"{year}-W{week:02d}"


def claim_key(tenant_id: str, nudge: Nudge, now: datetime) -> dict[str, str]:
    return {
        "PK": f"TENANT#{tenant_id}#NUDGE#{nudge.recipient_id}",
        "SK": f"TOPIC#{nudge.topic}#WEEK#{iso_week(now)}",
    }


def _text(value: str) -> dict[str, str]:
    return {"DataType": "String", "StringValue": value}


def send_nudge(
    table: Any, sns: Any, topic_arn: str, tenant_id: str, nudge: Nudge, now: datetime
) -> Outcome:
    key = claim_key(tenant_id, nudge, now)
    expires_at = int((now + CLAIM_TTL).timestamp())
    try:
        table.put_item(
            Item={**key, "expires_at": expires_at},
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        log_event("nudge_skipped", tenant_id=tenant_id, topic=nudge.topic, reason=RATE_LIMITED)
        return RATE_LIMITED

    try:
        sns.publish(
            TopicArn=topic_arn,
            Message=json.dumps({"text": nudge.text, "facts": dict(nudge.facts)}),
            MessageAttributes={
                "kind": _text("NUDGE"),
                "tenant_id": _text(tenant_id),
                "recipient_id": _text(nudge.recipient_id),
                "topic": _text(nudge.topic),
            },
        )
    except Exception:
        # Free the claim so tomorrow's run can try again, then let the failure show.
        table.delete_item(Key=key)
        raise

    try:
        table.put_item(
            Item=audit_item(
                Identity(tenant_id, "workflow", "system"),
                "nudge",
                {"topic": nudge.topic, "recipient_id": nudge.recipient_id},
                {"status": SENT, "week": iso_week(now)},
                now.astimezone(UTC),
                new_event_id(),
            )
        )
    except Exception:
        # The nudge went out; keep the claim so it is not sent twice, and leave a trace.
        log_event(
            "nudge_audit_failed",
            tenant_id=tenant_id,
            topic=nudge.topic,
            recipient_id=nudge.recipient_id,
        )
        raise
    log_event("nudge_sent", tenant_id=tenant_id, topic=nudge.topic)
    return SENT
