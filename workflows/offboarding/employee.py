"""Delete one employee's data and return a verification report (operator-started only).

Input {"tenant_id", "employee_id"}. The step assumes the data role for that tenant only
(tenant_table), so it can reach no other tenant's rows. There is no Scan: every read is a
Query of a known partition.

Refused, with no change, when the employee is anyone's manager, the tenant's top approver, or
the approver of PENDING requests.

Deleted: the employee's partition (requests, balances, tickets), the EMP item, the CONFIRM and
NUDGE items, and the Cognito user. Kept for other people's records, with the raw id replaced by
a pseudonym: other employees' requests (approver_id) and audit records since the start date.
Keys are never rewritten; an item whose key holds the id belongs to the employee and is deleted.

The report holds counts, check results and the pseudonym only, never the raw employee id.
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.shared.audit import audit_item
from tools.shared.logs import log_event
from tools.shared.requests import new_event_id
from tools.shared.tenant_data import tenant_table, valid_tenant_id

TOOL: Final = "offboard-employee"
OPERATOR_ROLE: Final = "system"
OPERATOR_ID: Final = "operator"
_EMPLOYEE_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_KINDS: Final = {"REQ": "requests", "BAL": "balances", "TICKET": "tickets"}
_RETRIES: Final = 3

REASON_MANAGER: Final = "employee is a manager of other employees"
REASON_TOP_APPROVER: Final = "employee is the tenant's top approver"
REASON_PENDING: Final = "employee has pending requests waiting for their decision"


def utc_now() -> datetime:
    return datetime.now(UTC)


def valid_employee_id(value: object) -> bool:
    return isinstance(value, str) and _EMPLOYEE_ID.fullmatch(value) is not None


def pseudonym(tenant_id: str, employee_id: str) -> str:
    digest = hashlib.sha256(f"{tenant_id}:{employee_id}".encode()).hexdigest()
    return f"deleted-{digest[:12]}"


def _query(table: Any, pk: str, prefix: str | None = None, index: str | None = None) -> list[Any]:
    pk_name = "GSI1PK" if index else "PK"
    condition = Key(pk_name).eq(pk)
    if prefix is not None:
        condition = condition & Key("GSI1SK" if index else "SK").begins_with(prefix)
    kwargs: dict[str, Any] = {"KeyConditionExpression": condition}
    if index:
        kwargs["IndexName"] = index
    else:
        kwargs["ConsistentRead"] = True
    items: list[Any] = []
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _delete(table: Any, items: list[Any]) -> None:
    with table.batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})


def _replace(value: Any, raw: str, alias: str) -> Any:
    """The value with every string exactly equal to raw replaced, at any depth."""
    if value == raw and isinstance(value, str):
        return alias
    if isinstance(value, dict):
        return {k: _replace(v, raw, alias) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace(v, raw, alias) for v in value]
    return value


def _rewrite(table: Any, item: dict[str, Any], raw: str, alias: str, queue: str) -> bool:
    """Replace the id in one item, conditional on each changed attribute being unchanged.

    Returns True if the item was changed. Keys PK and SK are never touched; GSI1PK is rewritten
    only when it is this employee's approver queue.
    """
    key = {"PK": item["PK"], "SK": item["SK"]}
    for _ in range(_RETRIES):
        changes: dict[str, tuple[Any, Any]] = {}
        for name, old in item.items():
            if name in ("PK", "SK"):
                continue
            if name == "GSI1PK" and old == queue:
                new: Any = queue.removesuffix(raw) + alias
            else:
                new = _replace(old, raw, alias)
            if new != old:
                changes[name] = (old, new)
        if not changes:
            return False
        names = {f"#a{i}": n for i, n in enumerate(changes)}
        values: dict[str, Any] = {}
        sets, conds = [], []
        for i, (old, new) in enumerate(changes.values()):
            values[f":n{i}"] = new
            values[f":o{i}"] = old
            sets.append(f"#a{i} = :n{i}")
            conds.append(f"#a{i} = :o{i}")
        try:
            table.update_item(
                Key=key,
                UpdateExpression="SET " + ", ".join(sets),
                ConditionExpression=" AND ".join(conds),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            current = table.get_item(Key=key, ConsistentRead=True).get("Item")
            if current is None:
                return False
            item = current
    raise RuntimeError("item kept changing; try again")


def _contains(value: Any, raw: str) -> bool:
    if isinstance(value, str):
        return value == raw
    if isinstance(value, dict):
        return any(_contains(v, raw) for v in value.values())
    if isinstance(value, list):
        return any(_contains(v, raw) for v in value)
    return False


def _group(tenant_id: str) -> str:
    return f"tenant-{tenant_id}"


def _employee_users(cognito: Any, pool_id: str, tenant_id: str, employee_id: str) -> list[str]:
    """Usernames in the tenant's group whose tenant and employee attributes both match."""
    usernames: list[str] = []
    kwargs: dict[str, Any] = {"UserPoolId": pool_id, "GroupName": _group(tenant_id)}
    while True:
        try:
            page = cognito.list_users_in_group(**kwargs)
        except cognito.exceptions.ResourceNotFoundException:
            return usernames
        for user in page["Users"]:
            attrs = {a["Name"]: a["Value"] for a in user.get("Attributes", [])}
            if (
                attrs.get("custom:tenant_id") == tenant_id
                and attrs.get("custom:employee_id") == employee_id
            ):
                usernames.append(user["Username"])
        token = page.get("NextToken")
        if not token:
            return usernames
        kwargs["NextToken"] = token


def _audit_days(start: str, today: date) -> list[str]:
    try:
        first = date.fromisoformat(start[:10])
    except ValueError:
        first = today
    first = min(first, today)
    return [(first + timedelta(days=n)).isoformat() for n in range((today - first).days + 1)]


def _refusal(
    table: Any, tenant_id: str, employee_id: str, employees: list[Any], meta: dict[str, Any]
) -> str | None:
    if any(e.get("manager_id") == employee_id for e in employees):
        return REASON_MANAGER
    if meta.get("top_approver_id") == employee_id:
        return REASON_TOP_APPROVER
    queue = f"TENANT#{tenant_id}#APPROVER#{employee_id}"
    if _query(table, queue, "STATUS#PENDING#", index="GSI1"):
        return REASON_PENDING
    return None


def delete_employee(
    table: Any, cognito: Any, pool_id: str, tenant_id: str, employee_id: str, now: datetime
) -> dict[str, Any]:
    if not valid_tenant_id(tenant_id):
        raise ValueError("tenant_id is not a valid tenant id")
    if not valid_employee_id(employee_id):
        raise ValueError("employee_id is not a valid employee id")

    alias = pseudonym(tenant_id, employee_id)
    tenant_pk = f"TENANT#{tenant_id}"
    emp_pk = f"{tenant_pk}#EMP#{employee_id}"
    nudge_pk = f"{tenant_pk}#NUDGE#{employee_id}"
    queue = f"{tenant_pk}#APPROVER#{employee_id}"
    report: dict[str, Any] = {
        "tenant_id": tenant_id,
        "pseudonym": alias,
        "deleted": {},
        "pseudonymized": {"requests": 0, "audit": 0},
        "checks": {},
        "verified": False,
    }

    meta = table.get_item(Key={"PK": tenant_pk, "SK": "META"}, ConsistentRead=True).get("Item", {})
    employees = _query(table, tenant_pk, "EMP#")
    reason = _refusal(table, tenant_id, employee_id, employees, meta)
    if reason is not None:
        report["status"] = "refused"
        report["reason"] = reason
        log_event("employee_deletion_refused", tenant_id=tenant_id, pseudonym=alias)
        return report

    own = next((e for e in employees if e["SK"] == f"EMP#{employee_id}"), None)
    start = str((own or {}).get("start_date") or meta.get("created_at") or now.date().isoformat())
    days = _audit_days(start, now.date())

    # 1. Delete the employee's own rows.
    partition = _query(table, emp_pk)
    deleted = {"requests": 0, "balances": 0, "tickets": 0, "other": 0}
    for item in partition:
        kind = _KINDS.get(str(item["SK"]).split("#")[0], "other")
        deleted[kind] += 1
    _delete(table, partition)
    employee_items = [e for e in employees if e["SK"] == f"EMP#{employee_id}"]
    _delete(table, employee_items)
    confirmations = _query(table, tenant_pk, f"CONFIRM#{employee_id}#")
    _delete(table, confirmations)
    nudges = _query(table, nudge_pk)
    _delete(table, nudges)
    users = _employee_users(cognito, pool_id, tenant_id, employee_id)
    for username in users:
        cognito.admin_delete_user(UserPoolId=pool_id, Username=username)
    report["deleted"] = {
        **deleted,
        "employee": len(employee_items),
        "confirmations": len(confirmations),
        "nudges": len(nudges),
        "cognito_users": len(users),
    }

    # 2. Pseudonymize what is kept for other people.
    candidates: dict[tuple[str, str], dict[str, Any]] = {}
    for other in employees:
        other_id = str(other["SK"]).removeprefix("EMP#")
        if other_id == employee_id:
            continue
        for item in _query(table, f"{tenant_pk}#EMP#{other_id}", "REQ#"):
            candidates[(item["PK"], item["SK"])] = item
    for item in _query(table, queue, index="GSI1"):
        candidates[(item["PK"], item["SK"])] = item
    requests_done = sum(_rewrite(table, i, employee_id, alias, queue) for i in candidates.values())
    audit_done = 0
    for day in days:
        for item in _query(table, f"{tenant_pk}#AUDIT#{day}"):
            audit_done += _rewrite(table, item, employee_id, alias, queue)
    report["pseudonymized"] = {"requests": requests_done, "audit": audit_done}

    # 3. One audit record for the deletion: pseudonym and counts only.
    operator = Identity(tenant_id, OPERATOR_ID, OPERATOR_ROLE)
    counts = {"deleted": report["deleted"], "pseudonymized": report["pseudonymized"]}
    table.put_item(
        Item=audit_item(
            operator, "delete_employee", {"pseudonym": alias}, counts, now, new_event_id()
        )
    )

    # 4. Verify by reading everything again.
    report["checks"] = _checks(table, cognito, pool_id, tenant_id, employee_id, days)
    report["status"] = "deleted"
    report["verified"] = all(report["checks"].values())
    log_event("employee_deleted", tenant_id=tenant_id, pseudonym=alias, verified=report["verified"])
    return report


def _checks(
    table: Any, cognito: Any, pool_id: str, tenant_id: str, employee_id: str, days: list[str]
) -> dict[str, bool]:
    tenant_pk = f"TENANT#{tenant_id}"
    queue = f"{tenant_pk}#APPROVER#{employee_id}"
    emp_item = table.get_item(
        Key={"PK": tenant_pk, "SK": f"EMP#{employee_id}"}, ConsistentRead=True
    ).get("Item")
    audit_clean = all(
        not _contains(item, employee_id)
        for day in days
        for item in _query(table, f"{tenant_pk}#AUDIT#{day}")
    )
    return {
        "partition_empty": not _query(table, f"{tenant_pk}#EMP#{employee_id}"),
        "employee_item_gone": emp_item is None,
        "no_confirmations": not _query(table, tenant_pk, f"CONFIRM#{employee_id}#"),
        "no_nudges": not _query(table, f"{tenant_pk}#NUDGE#{employee_id}"),
        "cognito_user_gone": not _employee_users(cognito, pool_id, tenant_id, employee_id),
        "approver_queue_clean": not _query(table, queue, index="GSI1"),
        "audit_clean": audit_clean,
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    tenant_id = event.get("tenant_id")
    employee_id = event.get("employee_id")
    if not isinstance(tenant_id, str) or not valid_tenant_id(tenant_id):
        raise ValueError("tenant_id is required and must be a valid tenant id")
    if not isinstance(employee_id, str) or not valid_employee_id(employee_id):
        raise ValueError("employee_id is required and must be a valid employee id")
    identity = Identity(tenant_id, OPERATOR_ID, OPERATOR_ROLE)
    table = tenant_table(identity, os.environ["TABLE_NAME"], tool=TOOL)
    cognito = boto3.client("cognito-idp")
    return delete_employee(
        table, cognito, os.environ["USER_POOL_ID"], tenant_id, employee_id, utc_now()
    )
