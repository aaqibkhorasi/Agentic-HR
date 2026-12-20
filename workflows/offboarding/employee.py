"""Delete one employee's data and return a verification report (operator-started only).

Input {"tenant_id", "employee_id"}. The step assumes the data role for that tenant only
(tenant_table), so it can reach no other tenant's rows. There is no Scan: every read is a
Query of a known partition.

Refused, with no change, when the employee is anyone's manager, the tenant's top approver, or
the approver of PENDING requests.

Not found: when there is no EMP item, no partition items, no Cognito user and no onboarding
bundle entry, the status is "not_found" and the state machine fails. The sweeps still run, so a
rerun after a partial failure can finish cleaning up.

Deleted: the employee's partition (requests, balances, tickets), the EMP item, the CONFIRM and
NUDGE items, the Cognito user, and the person's entry in the onboarding bundle
(tenants/<t>/employees.json is rewritten without them and every older version of that one key is
deleted). Kept for other people's records, with the raw id replaced by a pseudonym: other
employees' requests (approver_id) and audit records from the tenant's creation (at most 731 days
back). Keys are never rewritten; an item whose key holds the id belongs to the employee and is
deleted.

Before any table change the Cognito user is disabled and signed out globally. Access tokens
already issued stay valid until they expire (up to one hour), so a signed-in session can still
call tools for that long.

Idempotency records whose key holds the id are deleted too; their keys are computed from the
employee's request ids (no Scan). The pseudonym is a random alias, one per run.

The report holds counts, check results and the pseudonym only, never the raw employee id.

Limits (data this step cannot reach): workflow execution input and history, log groups
(short retention), notifications already delivered, table backups, and free text inside
other people's records that is not an exact match of the id (for example a decision reason).
Attribute values of the string-set type are not rewritten; no writer uses them.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from auth.pre_token import Identity
from tools.escalate_to_hr.handler import escalation_key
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
_AUDIT_LOOKBACK_DAYS: Final = 731  # audit records expire after 730 days
_GSI_RETRY_SECONDS: Final = 2.0  # a GSI read can lag a write by a moment

REASON_MANAGER: Final = "employee is a manager of other employees"
REASON_TOP_APPROVER: Final = "employee is the tenant's top approver"
REASON_PENDING: Final = "employee has pending requests waiting for their decision"


def utc_now() -> datetime:
    return datetime.now(UTC)


def _sleep(seconds: float) -> None:
    """The wait before the second index read; tests replace it."""
    time.sleep(seconds)


def valid_employee_id(value: object) -> bool:
    return isinstance(value, str) and _EMPLOYEE_ID.fullmatch(value) is not None


def new_pseudonym() -> str:
    """A random alias, not derived from the id, so it cannot be reversed."""
    return f"deleted-{secrets.token_hex(6)}"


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


def _user_by_email(
    cognito: Any, pool_id: str, tenant_id: str, employee_id: str, email: str | None
) -> str | None:
    """The username (the email) when that user exists and both custom attributes match."""
    if not email:
        return None
    try:
        user = cognito.admin_get_user(UserPoolId=pool_id, Username=email)
    except cognito.exceptions.UserNotFoundException:
        return None
    attrs = {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}
    if (
        attrs.get("custom:tenant_id") == tenant_id
        and attrs.get("custom:employee_id") == employee_id
    ):
        return str(user["Username"])
    return None


def _group_users(cognito: Any, pool_id: str, tenant_id: str, employee_id: str) -> list[str]:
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


def _employee_users(
    cognito: Any, pool_id: str, tenant_id: str, employee_id: str, email: str | None
) -> list[str]:
    """The user by email (seeded users are in no group), plus any group member that matches."""
    found = _group_users(cognito, pool_id, tenant_id, employee_id)
    by_email = _user_by_email(cognito, pool_id, tenant_id, employee_id, email)
    if by_email is not None and by_email not in found:
        found.append(by_email)
    return found


def _revoke(cognito: Any, pool_id: str, usernames: list[str]) -> None:
    """Disable each user and end their sessions; a user who is already gone is skipped."""
    for username in usernames:
        try:
            cognito.admin_disable_user(UserPoolId=pool_id, Username=username)
            cognito.admin_user_global_sign_out(UserPoolId=pool_id, Username=username)
        except cognito.exceptions.UserNotFoundException:
            continue


def _delete_idempotency(table: Any, tenant_id: str, keys: set[str]) -> int:
    """Delete the idempotency records with these keys; return how many existed."""
    count = 0
    for key in sorted(keys):
        old = table.delete_item(
            Key={"PK": f"TENANT#{tenant_id}#IDEM#{key}", "SK": "IDEM"}, ReturnValues="ALL_OLD"
        )
        count += 1 if old.get("Attributes") else 0
    return count


def _audit_days(tenant_created: str | None, today: date) -> list[str]:
    """Each day from the tenant's creation, but not before the audit retention window.

    The employee's start date is not used: it is HR data that can change, and audit records can
    name the person before it.
    """
    floor = today - timedelta(days=_AUDIT_LOOKBACK_DAYS)
    try:
        first = max(date.fromisoformat((tenant_created or "")[:10]), floor)
    except ValueError:
        first = floor
    first = min(first, today)
    return [(first + timedelta(days=n)).isoformat() for n in range((today - first).days + 1)]


def _bundle_key(tenant_id: str) -> str:
    return f"tenants/{tenant_id}/employees.json"


def _key_versions(s3: Any, bucket: str, key: str) -> list[dict[str, Any]]:
    """Every version and delete marker of exactly this key (the prefix match is filtered)."""
    found: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": key}
    while True:
        page = s3.list_object_versions(**kwargs)
        for entry in page.get("Versions", []):
            if entry["Key"] == key:
                found.append(entry)
        for entry in page.get("DeleteMarkers", []):
            if entry["Key"] == key:
                found.append({**entry, "DeleteMarker": True})
        if not page.get("IsTruncated"):
            return found
        kwargs["KeyMarker"] = page["NextKeyMarker"]
        if page.get("NextVersionIdMarker"):
            kwargs["VersionIdMarker"] = page["NextVersionIdMarker"]
        else:
            kwargs.pop("VersionIdMarker", None)


def _bundle_entries(s3: Any, bucket: str, key: str) -> list[Any] | None:
    """The current employees.json as a list, or None when the key has no current version.

    The current version is found by listing versions, not by reading the key: the role has no
    s3:ListBucket, so S3 answers a read of a missing key with AccessDenied, not NoSuchKey.
    """
    current = next(
        (
            v
            for v in _key_versions(s3, bucket, key)
            if v.get("IsLatest") and not v.get("DeleteMarker")
        ),
        None,
    )
    if current is None:
        return None
    body = s3.get_object(Bucket=bucket, Key=key, VersionId=current["VersionId"])["Body"].read()
    entries = json.loads(body)
    if not isinstance(entries, list):
        raise RuntimeError("the bundle employees.json is not a list")
    return entries


def _is_person(entry: Any, employee_id: str) -> bool:
    return isinstance(entry, dict) and entry.get("employee_id") == employee_id


def _remove_from_bundle(s3: Any, bucket: str | None, tenant_id: str, employee_id: str) -> int:
    """Rewrite tenants/<t>/employees.json without the person, then delete the older versions.

    Returns the number of entries removed. No bucket or no file: 0. Older versions are deleted
    even when the current file has no entry (a rerun after a failure between the two steps).
    """
    if s3 is None or not bucket:
        return 0
    key = _bundle_key(tenant_id)
    entries = _bundle_entries(s3, bucket, key)
    removed = 0
    keep_version: str | None = None
    if entries is not None:
        kept = [e for e in entries if not _is_person(e, employee_id)]
        removed = len(entries) - len(kept)
        if removed:
            put = s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=(json.dumps(kept, indent=2) + "\n").encode(),
                ContentType="application/json",
            )
            keep_version = put.get("VersionId")
    old = [
        {"Key": v["Key"], "VersionId": v["VersionId"]}
        for v in _key_versions(s3, bucket, key)
        if (v["VersionId"] != keep_version if keep_version else not v.get("IsLatest"))
        or entries is None
    ]
    for chunk in (old[n : n + 1000] for n in range(0, len(old), 1000)):
        result = s3.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True})
        if result.get("Errors"):
            raise RuntimeError(f"{len(result['Errors'])} bundle versions could not be deleted")
    return removed


def _bundle_clean(s3: Any, bucket: str | None, tenant_id: str, employee_id: str) -> bool:
    """The current file has no entry for the person and no older version or marker remains."""
    if s3 is None or not bucket:
        return True
    key = _bundle_key(tenant_id)
    entries = _bundle_entries(s3, bucket, key)
    versions = _key_versions(s3, bucket, key)
    if entries is None:
        return not versions
    return not any(_is_person(e, employee_id) for e in entries) and len(versions) <= 1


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
    table: Any,
    cognito: Any,
    pool_id: str,
    tenant_id: str,
    employee_id: str,
    now: datetime,
    *,
    s3: Any = None,
    bundle_bucket: str | None = None,
) -> dict[str, Any]:
    if not valid_tenant_id(tenant_id):
        raise ValueError("tenant_id is not a valid tenant id")
    if not valid_employee_id(employee_id):
        raise ValueError("employee_id is not a valid employee id")

    alias = new_pseudonym()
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
    created = meta.get("created_at") or meta.get("onboarded_at")
    days = _audit_days(str(created) if created else None, now.date())
    email = (own or {}).get("email")

    # 1. Cut off access first, then delete the user. The EMP item (which holds the email a rerun
    #    needs to find an ungrouped user) is deleted last of all the table work.
    users = _employee_users(cognito, pool_id, tenant_id, employee_id, email)
    _revoke(cognito, pool_id, users)
    for username in users:
        try:
            cognito.admin_delete_user(UserPoolId=pool_id, Username=username)
        except cognito.exceptions.UserNotFoundException:
            continue

    # 1b. The onboarding bundle, so a rerun of onboarding cannot bring the person back. Before
    #     the EMP item is deleted: a rerun after a failure here still finds the person.
    bundle_removed = _remove_from_bundle(s3, bundle_bucket, tenant_id, employee_id)

    # 2. Collect what other records hold, then delete the employee's own rows.
    partition = _query(table, emp_pk)
    idem_keys = _own_idempotency_keys(partition, employee_id, tenant_id)
    candidates: dict[tuple[str, str], dict[str, Any]] = {}
    for other in employees:
        other_id = str(other["SK"]).removeprefix("EMP#")
        if other_id == employee_id:
            continue
        for item in _query(table, f"{tenant_pk}#EMP#{other_id}", "REQ#"):
            candidates[(item["PK"], item["SK"])] = item
    for item in _query(table, queue, index="GSI1"):
        candidates[(item["PK"], item["SK"])] = item
    # Decisions the employee made on other people's requests have a stored reply per approver.
    for item in candidates.values():
        if item.get("decided_by") == employee_id and item.get("request_id"):
            idem_keys.add(f"decide-{employee_id}-{item['request_id']}")
    idempotency = _delete_idempotency(table, tenant_id, idem_keys)
    deleted = {"requests": 0, "balances": 0, "tickets": 0, "other": 0}
    for item in partition:
        kind = _KINDS.get(str(item["SK"]).split("#")[0], "other")
        deleted[kind] += 1
    _delete(table, partition)
    confirmations = _query(table, tenant_pk, f"CONFIRM#{employee_id}#")
    _delete(table, confirmations)
    nudges = _query(table, nudge_pk)
    _delete(table, nudges)

    # Pseudonymize what is kept for other people.
    requests_done = sum(_rewrite(table, i, employee_id, alias, queue) for i in candidates.values())
    audit_done = _sweep_audit(table, tenant_pk, days, employee_id, alias, queue)
    report["pseudonymized"] = {"requests": requests_done, "audit": audit_done}
    employee_items = [e for e in employees if e["SK"] == f"EMP#{employee_id}"]
    report["deleted"] = {
        **deleted,
        "employee": len(employee_items),
        "confirmations": len(confirmations),
        "nudges": len(nudges),
        "cognito_users": len(users),
        "idempotency": idempotency,
        "bundle_entries_removed": bundle_removed,
    }
    found = bool(employee_items or partition or users or bundle_removed)

    # 3. One audit record for the deletion: pseudonym and counts only. None when nothing was
    #    found: there was no deletion to record.
    if found:
        operator = Identity(tenant_id, OPERATOR_ID, OPERATOR_ROLE)
        counts = {"deleted": report["deleted"], "pseudonymized": report["pseudonymized"]}
        table.put_item(
            Item=audit_item(
                operator, "delete_employee", {"pseudonym": alias}, counts, now, new_event_id()
            )
        )

    # 4. The EMP item goes last. A run that crossed midnight UTC also sweeps and checks the
    #    new day, then everything is read again.
    _delete(table, employee_items)
    late = _days_after(days, utc_now().date())
    if late:
        report["pseudonymized"]["audit"] += _sweep_audit(
            table, tenant_pk, late, employee_id, alias, queue
        )
        days = days + late
    report["checks"] = _checks(
        table, cognito, pool_id, tenant_id, employee_id, days, email, idem_keys, s3, bundle_bucket
    )
    report["status"] = "deleted" if found else "not_found"
    report["verified"] = all(report["checks"].values())
    log_event("employee_deleted", tenant_id=tenant_id, pseudonym=alias, verified=report["verified"])
    return report


def _sweep_audit(
    table: Any, tenant_pk: str, days: list[str], employee_id: str, alias: str, queue: str
) -> int:
    done = 0
    for day in days:
        for item in _query(table, f"{tenant_pk}#AUDIT#{day}"):
            done += _rewrite(table, item, employee_id, alias, queue)
    return done


def _days_after(days: list[str], today: date) -> list[str]:
    """The days after the last swept day, up to today (UTC); empty unless midnight passed."""
    last = date.fromisoformat(days[-1])
    return [(last + timedelta(days=n)).isoformat() for n in range(1, (today - last).days + 1)]


def _own_idempotency_keys(items: list[Any], employee_id: str, tenant_id: str) -> set[str]:
    """Idempotency keys that hold the id or belong to the employee's own requests and tickets."""
    keys: set[str] = set()
    who_am_i = Identity(tenant_id, employee_id, "employee")
    for item in items:
        if str(item["SK"]).startswith("TICKET#") and item.get("topic") and item.get("created_at"):
            try:
                day = datetime.fromisoformat(str(item["created_at"]))
            except ValueError:
                continue
            keys.add(escalation_key(who_am_i, str(item["topic"]), day))
        if not str(item["SK"]).startswith("REQ#"):
            continue
        request_id = str(item.get("request_id") or str(item["SK"]).rsplit("#", 1)[-1])
        keys.add(f"cancel-{employee_id}-{request_id}")
        if item.get("idempotency_key"):
            keys.add(str(item["idempotency_key"]))
        for who in (item.get("decided_by"), item.get("approver_id")):
            if isinstance(who, str) and who:
                keys.add(f"decide-{who}-{request_id}")
    return keys


def _checks(
    table: Any,
    cognito: Any,
    pool_id: str,
    tenant_id: str,
    employee_id: str,
    days: list[str],
    email: str | None,
    idem_keys: set[str],
    s3: Any = None,
    bundle_bucket: str | None = None,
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
    queue_left = _query(table, queue, index="GSI1")
    if queue_left:  # the index can lag the write that just rewrote its key; read once more
        _sleep(_GSI_RETRY_SECONDS)
        queue_left = _query(table, queue, index="GSI1")
    return {
        "partition_empty": not _query(table, f"{tenant_pk}#EMP#{employee_id}"),
        "employee_item_gone": emp_item is None,
        "no_confirmations": not _query(table, tenant_pk, f"CONFIRM#{employee_id}#"),
        "no_nudges": not _query(table, f"{tenant_pk}#NUDGE#{employee_id}"),
        "cognito_user_gone": not _employee_users(cognito, pool_id, tenant_id, employee_id, email),
        "approver_queue_clean": not queue_left,
        "audit_clean": audit_clean,
        "idempotency_clean": not any(
            table.get_item(
                Key={"PK": f"TENANT#{tenant_id}#IDEM#{key}", "SK": "IDEM"}, ConsistentRead=True
            ).get("Item")
            for key in sorted(idem_keys)
        ),
        "bundle_clean": _bundle_clean(s3, bundle_bucket, tenant_id, employee_id),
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
        table,
        cognito,
        os.environ["USER_POOL_ID"],
        tenant_id,
        employee_id,
        utc_now(),
        s3=boto3.client("s3"),
        bundle_bucket=os.environ["BUNDLE_BUCKET"],
    )
