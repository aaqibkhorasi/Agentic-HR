"""Admin API: the HR console's routes, behind the HTTP API's JWT authorizer.

Routes (dispatched on the event's routeKey, see ROUTES):

- GET  /admin/employees                          the tenant's employees with their balances
- POST /admin/balances/{employee_id}/adjust      change one balance, with a reason
- GET  /admin/tickets                            open HR tickets, newest first
- GET  /admin/sessions                           one day's agent sessions (?date=YYYY-MM-DD)
- GET  /admin/sessions/{session_id}              the tool calls of one session that day
- POST /admin/policy                             upload the handbook and start the re-index
- GET  /admin/policy                             the latest re-index run and the indexed documents

Every route refuses unless the verified role is hr (403 with a fixed body). Identity comes
only from the claims the authorizer verified, never from the body, the query or the path; the
path only names the employee being adjusted, who must belong to the caller's tenant (the
tenant data role cannot read another tenant's keys either). To add a route, write a function
`(identity, event, table, now) -> response` and add it to ROUTES.

Status codes: 200 with the JSON result, 400 for invalid input, 403 when the caller is not HR,
404 for an unknown route or employee, 409 when an adjustment would take a balance below zero.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from auth.pre_token import Identity, InvalidIdentityError
from rules.adjustments import (
    InvalidAdjustment,
    clean_reason,
    parse_delta,
    valid_employee_id,
    valid_idempotency_key,
    valid_leave_type,
)
from tools.shared.audit import AUDIT_RETENTION_DAYS, audit_item
from tools.shared.errors import ERROR_REPLY, error_code, guarded
from tools.shared.hours import hours
from tools.shared.identity import identity_from_claims, valid_session_id
from tools.shared.logs import elapsed_ms, log_event
from tools.shared.requests import (
    APPROVED,
    failed_conditions,
    idempotency_item,
    idempotency_key_item,
    new_event_id,
    retry_on_conflict,
    tenant_pk,
)
from tools.shared.tenant_data import tenant_table

TOOL: Final = "admin_api"
ADJUST_TOOL: Final = "adjust_balance"
MAX_TICKETS: Final = 50
MAX_SESSIONS: Final = 200
TRACE_NOTE: Final = "A trace lists tool calls; the conversation text is not stored."
ADJUST_ATTEMPTS: Final = 3
UPLOAD_TOOL: Final = "upload_policy"
MAX_POLICY_BYTES: Final = 200 * 1024
EXECUTION_PAGES: Final = 5

Response = dict[str, Any]
Route = Callable[[Identity, Mapping[str, Any], Any, datetime], Response]


def _number(value: Any) -> int:
    """DynamoDB returns numbers as Decimal; every stored number here is an integer."""
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    raise TypeError("value is not JSON serializable")


def _response(status: int, body: Mapping[str, Any]) -> Response:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, default=_number),
    }


NOT_HR: Final = {"status": "NOT_ALLOWED", "message": "This is for HR only."}


def _claims(event: Mapping[str, Any]) -> Mapping[str, Any]:
    authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
    claims = (authorizer.get("jwt") or {}).get("claims")
    return claims if isinstance(claims, Mapping) else {}


def _body(event: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = event.get("body")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _invalid(message: str) -> Response:
    return _response(400, {"status": "INVALID_INPUT", "message": message})


def _query_all(table: Any, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _balances(table: Any, identity: Identity, employee_id: str) -> list[dict[str, Any]]:
    items = _query_all(
        table,
        KeyConditionExpression=Key("PK").eq(f"{tenant_pk(identity)}#EMP#{employee_id}")
        & Key("SK").begins_with("BAL#"),
        ConsistentRead=True,
    )
    used: dict[str, int] = {}
    for request in _query_all(
        table,
        KeyConditionExpression=Key("PK").eq(f"{tenant_pk(identity)}#EMP#{employee_id}")
        & Key("SK").begins_with("REQ#"),
        ConsistentRead=True,
    ):
        if request.get("status") == APPROVED:
            leave = str(request["leave_type"])
            used[leave] = used.get(leave, 0) + int(request["hours"])
    return [
        {
            "leave_type": str(i["leave_type"]),
            "available": int(i["hours_available"]),
            "available_hours": hours(int(i["hours_available"])),
            "pending": int(i["hours_pending"]),
            "pending_hours": hours(int(i["hours_pending"])),
            "used": used.get(str(i["leave_type"]), 0),
            "used_hours": hours(used.get(str(i["leave_type"]), 0)),
        }
        for i in sorted(items, key=lambda i: str(i["leave_type"]))
    ]


def list_employees(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    items = _query_all(
        table,
        KeyConditionExpression=Key("PK").eq(tenant_pk(identity)) & Key("SK").begins_with("EMP#"),
        ConsistentRead=True,
    )
    employees = []
    for item in sorted(items, key=lambda i: str(i["SK"])):
        employee_id = str(item["SK"]).removeprefix("EMP#")
        employees.append(
            {
                "employee_id": employee_id,
                "name": str(item.get("name", "")),
                "department": str(item.get("department", "")),
                "role": str(item.get("role", "")),
                "manager_id": item.get("manager_id"),
                "balances": _balances(table, identity, employee_id),
            }
        )
    return _response(200, {"employees": employees})


def list_tickets(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    tickets: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {
        "IndexName": "GSI1",
        "KeyConditionExpression": Key("GSI1PK").eq(f"{tenant_pk(identity)}#HRQUEUE"),
        "ScanIndexForward": False,
    }
    while len(tickets) < MAX_TICKETS:
        page = table.query(**kwargs)
        for item in page["Items"]:
            if item.get("status") != "OPEN":
                continue
            tickets.append(
                {
                    "ticket_id": str(item["ticket_id"]),
                    "employee_id": str(item["PK"]).rsplit("#EMP#", 1)[-1],
                    "topic": str(item["topic"]),
                    "created_at": str(item["created_at"]),
                    "status": str(item["status"]),
                }
            )
            if len(tickets) == MAX_TICKETS:
                break
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return _response(200, {"tickets": tickets})


def _audit_date(event: Mapping[str, Any], now: datetime) -> date | str:
    """The day asked for (default today, UTC), or a message saying why it is refused."""
    query = event.get("queryStringParameters") or {}
    raw = query.get("date") if isinstance(query, Mapping) else None
    if raw is None:
        return now.date()
    if not isinstance(raw, str) or len(raw) != 10:
        return "date must be YYYY-MM-DD."
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return "date must be a real date in the form YYYY-MM-DD."
    if day.isoformat() != raw:
        return "date must be YYYY-MM-DD."
    if day > now.date():
        return "date must not be in the future."
    if day < now.date() - timedelta(days=AUDIT_RETENTION_DAYS):
        return f"date must be within the last {AUDIT_RETENTION_DAYS} days."
    return day


def _day_records(identity: Identity, table: Any, day: date) -> list[dict[str, Any]]:
    """The day's audit records in the caller's tenant partition, in time order."""
    return _query_all(
        table,
        KeyConditionExpression=Key("PK").eq(f"{tenant_pk(identity)}#AUDIT#{day.isoformat()}"),
        ConsistentRead=True,
    )


def list_sessions(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    day = _audit_date(event, now)
    if isinstance(day, str):
        return _invalid(day)
    sessions: dict[str, dict[str, Any]] = {}
    for item in _day_records(identity, table, day):
        session_id = item.get("session_id")
        if not session_id:
            continue
        created = str(item["created_at"])
        row = sessions.get(str(session_id))
        if row is None:
            sessions[str(session_id)] = {
                "session_id": str(session_id),
                "actor_id": str(item.get("actor_id", "")),
                "role": str(item.get("role", "")),
                "first_at": created,
                "last_at": created,
                "tool_count": 1,
            }
        else:
            row["first_at"] = min(row["first_at"], created)
            row["last_at"] = max(row["last_at"], created)
            row["tool_count"] += 1
    rows = sorted(sessions.values(), key=lambda r: r["first_at"], reverse=True)
    return _response(200, {"date": day.isoformat(), "sessions": rows[:MAX_SESSIONS]})


def session_trace(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    day = _audit_date(event, now)
    if isinstance(day, str):
        return _invalid(day)
    path = event.get("pathParameters") or {}
    session_id = valid_session_id(path.get("session_id"))
    if session_id is None:
        return _invalid("session_id is not valid.")
    records = sorted(
        (i for i in _day_records(identity, table, day) if i.get("session_id") == session_id),
        key=lambda i: (str(i["created_at"]), str(i["SK"])),
    )
    if not records:
        return _response(404, {"status": "NOT_FOUND", "message": "No such session on that day."})
    calls = []
    for item in records:
        result = item.get("result") or {}
        call: dict[str, Any] = {
            "tool": str(item["tool"]),
            "status": result.get("status") if isinstance(result, Mapping) else None,
            "inputs": item.get("inputs") or {},
            "result": result,
            "created_at": str(item["created_at"]),
        }
        if item["tool"] == "search_policy" and isinstance(result, Mapping):
            call["sections"] = result.get("sections") or []
        calls.append(call)
    return _response(
        200,
        {
            "session_id": session_id,
            "date": day.isoformat(),
            "actor_id": str(records[0].get("actor_id", "")),
            "role": str(records[0].get("role", "")),
            "note": TRACE_NOTE,
            "calls": calls,
        },
    )


def _stored(table: Any, identity: Identity, key: str, fingerprint: str) -> Response | None:
    """The reply of an earlier call with this key: its result if it was the same request."""
    item = table.get_item(Key=idempotency_key_item(identity, key), ConsistentRead=True).get("Item")
    if item is None:
        return None
    if item.get("fingerprint") != fingerprint:
        return _response(
            409,
            {
                "status": "IDEMPOTENCY_KEY_REUSED",
                "message": "This idempotency key was used for a different request.",
            },
        )
    return _response(200, item["result"])


def _adjust_result(
    employee_id: str, leave_type: str, delta: int, new_available: int
) -> dict[str, Any]:
    return {
        "status": "ADJUSTED",
        "employee_id": employee_id,
        "leave_type": leave_type,
        "delta": delta,
        "delta_hours": hours(delta),
        "available": new_available,
        "available_hours": hours(new_available),
    }


def adjust_balance(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    body = _body(event)
    if body is None:
        return _invalid("Send a JSON object.")
    path = event.get("pathParameters") or {}
    try:
        employee_id = valid_employee_id(path.get("employee_id"))
        leave_type = valid_leave_type(body.get("leave_type"))
        delta = parse_delta(body.get("hours"))
        reason = clean_reason(body.get("reason"))
        key = f"adjust-{identity.employee_id}-" + valid_idempotency_key(body.get("idempotency_key"))
    except InvalidAdjustment as exc:
        return _invalid(str(exc))
    if employee_id == identity.employee_id:
        return _response(
            403,
            {
                "status": "SELF_ADJUST",
                "message": "You cannot adjust your own balance. Ask another HR user.",
            },
        )

    fingerprint = hashlib.sha256(
        "|".join((employee_id, leave_type, str(delta), reason)).encode()
    ).hexdigest()
    previous = _stored(table, identity, key, fingerprint)
    if previous is not None:
        return previous

    employee = table.get_item(
        Key={"PK": tenant_pk(identity), "SK": f"EMP#{employee_id}"}, ConsistentRead=True
    ).get("Item")
    if employee is None:
        return _response(404, {"status": "NOT_FOUND", "message": "No such employee."})
    balance_key = {"PK": f"{tenant_pk(identity)}#EMP#{employee_id}", "SK": f"BAL#{leave_type}"}

    for _ in range(ADJUST_ATTEMPTS):
        balance = table.get_item(Key=balance_key, ConsistentRead=True).get("Item")
        if balance is None:
            return _response(404, {"status": "NOT_FOUND", "message": "No such balance."})
        current = int(balance["hours_available"])
        if current + delta < 0:
            return _response(
                409,
                {
                    "status": "BELOW_ZERO",
                    "message": "The balance would go below zero.",
                    "available_hours": hours(current),
                },
            )
        result = _adjust_result(employee_id, leave_type, delta, current + delta)
        try:
            retry_on_conflict(
                TOOL,
                identity.tenant_id,
                partial(_write, table, identity, balance, result, key, reason, fingerprint, now),
            )
        except ClientError as exc:
            failed = failed_conditions(exc)
            if len(failed) > 1 and failed[1]:
                won = _stored(table, identity, key, fingerprint)
                return won if won is not None else _response(200, result)
            if failed and failed[0]:
                continue  # the balance changed since it was read: look again
            raise
        return _response(200, result)
    return _response(
        409, {"status": "CONFLICT", "message": "The balance changed. Please try again."}
    )


def _write(
    table: Any,
    identity: Identity,
    balance: Mapping[str, Any],
    result: Mapping[str, Any],
    key: str,
    reason: str,
    fingerprint: str,
    now: datetime,
) -> None:
    name = table.name
    audit = audit_item(
        identity,
        ADJUST_TOOL,
        {
            "employee_id": result["employee_id"],
            "leave_type": result["leave_type"],
            "delta": result["delta"],
            "reason": reason,
        },
        {"status": "ADJUSTED", "available": result["available"]},
        now,
        new_event_id(),
    )
    table.meta.client.transact_write_items(
        TransactItems=[
            {
                "Update": {
                    "TableName": name,
                    "Key": {"PK": balance["PK"], "SK": balance["SK"]},
                    "UpdateExpression": "SET hours_available = :new, version = version + :one",
                    "ConditionExpression": (
                        "attribute_exists(PK) AND hours_available = :old AND version = :v"
                    ),
                    "ExpressionAttributeValues": {
                        ":new": result["available"],
                        ":old": int(balance["hours_available"]),
                        ":v": balance["version"],
                        ":one": 1,
                    },
                }
            },
            {
                "Put": {
                    "TableName": name,
                    "Item": {
                        **idempotency_item(identity, key, result, now),
                        "fingerprint": fingerprint,
                    },
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {"Put": {"TableName": name, "Item": audit}},
        ]
    )


def _s3_client() -> Any:
    return boto3.client("s3")


def _sfn_client() -> Any:
    return boto3.client("stepfunctions")


def _execution_prefix(tenant_id: str) -> str:
    # Tenant ids never contain "_", so one tenant's prefix cannot match another's names.
    return f"policy_{tenant_id}_"


def _execution_name(tenant_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{tenant_id}|{key}".encode()).hexdigest()[:32]
    return _execution_prefix(tenant_id) + digest


def _start_execution(sfn: Any, machine_arn: str, name: str, tenant_id: str, version_id: str) -> str:
    """Start the re-index; an execution of this name already running is the retry case."""
    try:
        return str(
            sfn.start_execution(
                stateMachineArn=machine_arn,
                name=name,
                input=json.dumps({"tenant_id": tenant_id, "version_id": version_id}),
            )["executionArn"]
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ExecutionAlreadyExists":
            raise
        return re.sub(r":stateMachine:", ":execution:", machine_arn) + ":" + name


def _audit_failed_upload(
    table: Any,
    identity: Identity,
    stage: str,
    size: int,
    digest: str,
    error: str,
    now: datetime,
) -> None:
    """Best effort: say which step failed, since the handbook may already be replaced."""
    try:
        table.put_item(
            Item=audit_item(
                identity,
                UPLOAD_TOOL,
                {"size": size, "sha256": digest},
                {"status": "ERROR", "stage": stage, "error": error},
                now,
                new_event_id(),
            )
        )
    except Exception:
        log_event("admin_error", tenant_id=identity.tenant_id, error="upload_audit_failed")


def upload_policy(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    body = _body(event)
    if body is None:
        return _invalid("Send a JSON object.")
    markdown = body.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return _invalid("markdown must be a non-empty string.")
    try:
        data = markdown.encode("utf-8")
    except UnicodeEncodeError:
        return _invalid("markdown must be valid UTF-8 text.")
    if len(data) > MAX_POLICY_BYTES:
        return _invalid(f"markdown must be at most {MAX_POLICY_BYTES // 1024} KB.")
    try:
        key = f"policy-{identity.employee_id}-" + valid_idempotency_key(body.get("idempotency_key"))
    except InvalidAdjustment as exc:
        return _invalid(str(exc))

    digest = hashlib.sha256(data).hexdigest()
    previous = _stored(table, identity, key, digest)
    if previous is not None:
        return previous

    if _find_execution(identity, running=True) is not None:
        return _response(
            409,
            {
                "status": "RUN_IN_PROGRESS",
                "message": "A re-index is still running. Wait for it to finish, then upload again.",
            },
        )

    name = _execution_name(identity.tenant_id, key)
    stage = "s3_put"
    try:
        version_id = _s3_client().put_object(
            Bucket=os.environ["BUNDLE_BUCKET"],
            Key=f"tenants/{identity.tenant_id}/handbook.md",
            Body=data,
            ContentType="text/markdown; charset=utf-8",
        )["VersionId"]
        stage = "start_execution"
        execution_arn = _start_execution(
            _sfn_client(), os.environ["REINDEX_MACHINE_ARN"], name, identity.tenant_id, version_id
        )
    except Exception as exc:
        _audit_failed_upload(table, identity, stage, len(data), digest, error_code(exc), now)
        raise
    result = {
        "status": "STARTED",
        "execution_name": name,
        "execution_arn": execution_arn,
        "size": len(data),
        "sha256": digest,
    }
    audit = audit_item(
        identity,
        UPLOAD_TOOL,
        {"size": len(data), "sha256": digest},
        {"status": "STARTED", "execution_name": name},
        now,
        new_event_id(),
    )
    try:
        retry_on_conflict(
            TOOL,
            identity.tenant_id,
            lambda: table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": table.name,
                            "Item": {
                                **idempotency_item(identity, key, result, now),
                                "fingerprint": digest,
                            },
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                    {"Put": {"TableName": table.name, "Item": audit}},
                ]
            ),
        )
    except ClientError as exc:
        failed = failed_conditions(exc)
        if failed and failed[0]:
            won = _stored(table, identity, key, digest)
            return won if won is not None else _response(200, result)
        raise
    return _response(200, result)


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _find_execution(
    identity: Identity, name: str | None = None, running: bool = False
) -> dict[str, Any] | None:
    """This tenant's newest execution, the one called name, or the newest RUNNING one."""
    sfn = _sfn_client()
    prefix = _execution_prefix(identity.tenant_id)
    kwargs: dict[str, Any] = {
        "stateMachineArn": os.environ["REINDEX_MACHINE_ARN"],
        "maxResults": 100,
    }
    if running:
        kwargs["statusFilter"] = "RUNNING"
    for _ in range(EXECUTION_PAGES):  # newest first, so the first match is the latest
        page = sfn.list_executions(**kwargs)
        for run in page.get("executions", []):
            found = str(run["name"])
            if found == name if name else found.startswith(prefix):
                return {
                    "name": found,
                    "status": str(run["status"]),
                    "started_at": _iso(run.get("startDate")),
                    "stopped_at": _iso(run.get("stopDate")),
                }
        token = page.get("nextToken")
        if not token:
            return None
        kwargs["nextToken"] = token
    return None


def policy_status(
    identity: Identity, event: Mapping[str, Any], table: Any, now: datetime
) -> Response:
    asked = (event.get("queryStringParameters") or {}).get("execution")
    if asked is not None and not (
        isinstance(asked, str)
        and re.fullmatch(re.escape(_execution_prefix(identity.tenant_id)) + "[0-9a-f]{32}", asked)
    ):
        return _invalid("execution is not one of this tenant's runs.")
    documents = [
        {
            "doc_id": str(i["doc_id"]),
            "name": str(i["SK"]).removeprefix("DOC#"),
            "chunk_count": int(i["chunk_count"]),
            "indexed_at": str(i["ingested_at"]),
        }
        for i in _query_all(
            table,
            KeyConditionExpression=Key("PK").eq(tenant_pk(identity))
            & Key("SK").begins_with("DOC#"),
            ConsistentRead=True,
        )
    ]
    return _response(
        200, {"execution": _find_execution(identity, name=asked), "documents": documents}
    )


# Add new admin routes here.
ROUTES: Final[dict[str, Route]] = {
    "GET /admin/employees": list_employees,
    "POST /admin/balances/{employee_id}/adjust": adjust_balance,
    "GET /admin/tickets": list_tickets,
    "GET /admin/sessions": list_sessions,
    "GET /admin/sessions/{session_id}": session_trace,
    "POST /admin/policy": upload_policy,
    "GET /admin/policy": policy_status,
}


def _route(identity: Identity, event: Mapping[str, Any], table: Any) -> Response:
    route = ROUTES.get(str(event.get("routeKey", "")))
    if route is None:
        return _response(404, {"status": "NOT_FOUND", "message": "Unknown route."})
    return route(identity, event, table, datetime.now(UTC))


def handler(event: dict[str, Any], context: Any) -> Response:
    started = time.monotonic()
    try:
        claims = _claims(event)
        # The authorizer also accepts ID tokens; only access tokens are API credentials.
        if claims.get("token_use") != "access":
            raise InvalidIdentityError("token is not an access token")
        identity = identity_from_claims(claims)
    except InvalidIdentityError:
        log_event("admin_call", status=403, reason="identity")
        return _response(403, {"status": "NOT_ALLOWED", "message": "Your sign-in is not valid."})
    if identity.role != "hr":
        log_event("admin_call", tenant_id=identity.tenant_id, status=403, reason="role")
        return _response(403, NOT_HR)
    try:
        response = guarded(
            identity,
            TOOL,
            None,
            started,
            lambda: tenant_table(identity, os.environ["TABLE_NAME"], tool=TOOL),
            lambda table: _route(identity, event, table),
        )
        if "statusCode" not in response:
            return _response(500, ERROR_REPLY)
    except Exception as exc:
        log_event(
            "admin_error",
            tenant_id=identity.tenant_id,
            error=error_code(exc),
            latency_ms=elapsed_ms(started),
        )
        return _response(500, {"status": "ERROR", "message": "Something went wrong."})
    log_event(
        "admin_call",
        tenant_id=identity.tenant_id,
        status=response["statusCode"],
        latency_ms=elapsed_ms(started),
    )
    return response
