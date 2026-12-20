"""Employee deletion and tenant offboarding on the deployed dev stack.

Employee deletion runs on two made-up acme employees whose ids start with p6test-. The first
is deleted through the state machine; the second only holds a request the first one decided,
and is removed directly at the end. Tenant offboarding runs on a throwaway tenant
(offtest-<random>) that is onboarded first. Acme and globex are never offboarded: the only
call that names them is the refusal check, which must change nothing.

Run with `make test-integration`. Reports are read for counts only; nothing personal is printed.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key

from scripts.onboard import BUNDLE_FILES, start_execution, wait_for
from seed.model import TENANTS_DIR, parse_seed, validate

pytestmark = pytest.mark.integration

USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
ONBOARDING_ARN = os.environ.get("AGENTIC_HR_ONBOARDING_MACHINE_ARN", "")
BUCKET = os.environ.get("AGENTIC_HR_ONBOARDING_BUCKET", "")
EMPLOYEE_ARN = os.environ.get("AGENTIC_HR_OFFBOARD_EMPLOYEE_MACHINE_ARN", "")
TENANT_ARN = os.environ.get("AGENTIC_HR_OFFBOARD_TENANT_MACHINE_ARN", "")

ACME = "acme"
GLOBEX = "globex"
DECIDER = "p6test-a"  # deleted by the test
SUBJECT = "p6test-b"  # keeps its request; removed directly at the end
DECIDER_EMAIL = "p6test-a@acme.example"
REQUEST_ID = "p6test-req"
OWN_REQUEST_ID = "p6test-own"
THROWAWAY_ID = re.compile(r"offtest-[0-9a-f]{8}")


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    needed = (USER_POOL_ID, TABLE_NAME, ONBOARDING_ARN, BUCKET, EMPLOYEE_ARN, TENANT_ARN)
    if not all(needed):
        pytest.skip("needs the applied workflows module (make test-integration)")


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb").Table(TABLE_NAME)


@pytest.fixture(scope="module")
def sfn() -> Any:
    return boto3.client("stepfunctions")


def _tenant_item_count(table: Any, tenant_id: str) -> int:
    """Every item of the tenant (PK is TENANT#t or starts with TENANT#t#), by a consistent Scan."""
    kwargs: dict[str, Any] = {
        "FilterExpression": "PK = :p OR begins_with(PK, :q)",
        "ExpressionAttributeValues": {":p": f"TENANT#{tenant_id}", ":q": f"TENANT#{tenant_id}#"},
        "ProjectionExpression": "PK",
        "ConsistentRead": True,
    }
    count = 0
    while True:
        page = table.scan(**kwargs)
        count += len(page["Items"])
        if "LastEvaluatedKey" not in page:
            return count
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _run(sfn: Any, machine_arn: str, payload: dict[str, str]) -> dict[str, Any]:
    arn = sfn.start_execution(
        stateMachineArn=machine_arn,
        name=f"p6test-{secrets.token_hex(6)}",
        input=json.dumps(payload),
    )["executionArn"]
    described: dict[str, Any] = wait_for(sfn, arn, poll_seconds=2.0, timeout_seconds=600.0)
    return described


def _partition(table: Any, pk: str, prefix: str | None = None) -> list[dict[str, Any]]:
    condition = Key("PK").eq(pk)
    if prefix:
        condition = condition & Key("SK").begins_with(prefix)
    return list(table.query(KeyConditionExpression=condition, ConsistentRead=True)["Items"])


# --- employee deletion -----------------------------------------------------------------------


def _cognito_user_exists(cognito: Any, email: str) -> bool:
    try:
        cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=email)
    except cognito.exceptions.UserNotFoundException:
        return False
    return True


@pytest.fixture
def fixtures(table: Any) -> Iterator[dict[str, Any]]:
    """Two made-up acme employees, their records and one Cognito user. Always cleaned up."""
    cognito = boto3.client("cognito-idp")
    meta = table.get_item(Key={"PK": f"TENANT#{ACME}", "SK": "META"}, ConsistentRead=True)["Item"]
    boss = str(meta["top_approver_id"])  # a real manager, so neither fixture manages anyone
    now = datetime.now(UTC)
    today = date.today().isoformat()
    pk = f"TENANT#{ACME}"
    decider_pk = f"{pk}#EMP#{DECIDER}"
    subject_pk = f"{pk}#EMP#{SUBJECT}"
    audit_pk = f"{pk}#AUDIT#{now.date().isoformat()}"
    start = "2027-03-01"
    keys: list[dict[str, str]] = []

    def put(item: dict[str, Any]) -> None:
        table.put_item(Item=item)
        keys.append({"PK": item["PK"], "SK": item["SK"]})

    for emp_id, name in ((DECIDER, "Pat Sixtest"), (SUBJECT, "Quinn Sixtest")):
        put(
            {
                "PK": pk,
                "SK": f"EMP#{emp_id}",
                "name": name,
                "email": f"{emp_id}@acme.example",
                "role": "employee",
                "department": "Engineering",
                "title": "Fixture",
                "start_date": today,
                "manager_id": boss,
            }
        )
        put(
            {
                "PK": f"{pk}#EMP#{emp_id}",
                "SK": "BAL#VACATION",
                "leave_type": "VACATION",
                "hours_available": 8000,
                "hours_pending": 0,
                "accrual_rate": 12000,
                "version": 1,
            }
        )
    # The decider's own request, and a request of the subject that the decider approved.
    put(
        {
            "PK": decider_pk,
            "SK": f"REQ#{start}#{OWN_REQUEST_ID}",
            "request_id": OWN_REQUEST_ID,
            "leave_type": "VACATION",
            "start": start,
            "end": start,
            "hours": 800,
            "status": "APPROVED",
            "approver_id": boss,
            "decided_by": boss,
            "created_at": now.isoformat(),
        }
    )
    put(
        {
            "PK": subject_pk,
            "SK": f"REQ#{start}#{REQUEST_ID}",
            "request_id": REQUEST_ID,
            "leave_type": "VACATION",
            "start": start,
            "end": start,
            "hours": 800,
            "status": "APPROVED",
            "approver_id": DECIDER,
            "decided_by": DECIDER,
            "created_at": now.isoformat(),
            "GSI1PK": f"{pk}#APPROVER#{DECIDER}",
            "GSI1SK": f"STATUS#APPROVED#{now.isoformat()}",
        }
    )
    put({"PK": f"{pk}#IDEM#decide-{DECIDER}-{REQUEST_ID}", "SK": "IDEM", "status": "APPROVED"})
    put({"PK": pk, "SK": f"CONFIRM#{DECIDER}#p6test-action", "expires_at": 1})
    put({"PK": f"{pk}#NUDGE#{DECIDER}", "SK": "TOPIC#p6test#WEEK#2027-W01", "sent": True})
    for n in (1, 2):
        put(
            {
                "PK": audit_pk,
                "SK": f"TS#{now.isoformat(timespec='milliseconds')}#p6test-{n}",
                "actor_id": DECIDER if n == 1 else boss,
                "role": "employee",
                "tool": "decide_request",
                "inputs": {"request_id": REQUEST_ID, "employee_id": DECIDER},
                "result": {"status": "APPROVED"},
                "expires_at": int(now.timestamp()) + 86400,
            }
        )
    cognito.admin_create_user(
        UserPoolId=USER_POOL_ID,
        Username=DECIDER_EMAIL,
        MessageAction="SUPPRESS",
        UserAttributes=[
            {"Name": "email", "Value": DECIDER_EMAIL},
            {"Name": "email_verified", "Value": "true"},
            {"Name": "custom:tenant_id", "Value": ACME},
            {"Name": "custom:employee_id", "Value": DECIDER},
            {"Name": "custom:role", "Value": "employee"},
        ],
    )
    try:
        yield {"audit_pk": audit_pk, "boss": boss, "cognito": cognito}
    finally:
        # The second fixture, and anything of the first that the deletion did not remove.
        for key in keys:
            table.delete_item(Key=key)
        with contextlib.suppress(cognito.exceptions.UserNotFoundException):
            cognito.admin_delete_user(UserPoolId=USER_POOL_ID, Username=DECIDER_EMAIL)


def test_employee_deletion_removes_data_and_pseudonymizes_the_rest(
    table: Any, sfn: Any, fixtures: dict[str, Any]
) -> None:
    cognito = fixtures["cognito"]
    pk = f"TENANT#{ACME}"
    assert _cognito_user_exists(cognito, DECIDER_EMAIL)
    others_before = _tenant_item_count(table, ACME)

    described = _run(sfn, EMPLOYEE_ARN, {"tenant_id": ACME, "employee_id": DECIDER})
    assert described["status"] == "SUCCEEDED", described.get("error")
    report = json.loads(described["output"])

    assert report["status"] == "deleted"
    assert report["verified"] is True
    assert all(report["checks"].values())
    alias = report["pseudonym"]
    assert re.fullmatch(r"deleted-[0-9a-f]{12}", alias)
    assert DECIDER not in json.dumps(report), "the report must not hold the raw id"
    deleted = report["deleted"]
    assert deleted["requests"] == 1
    assert deleted["balances"] == 1
    assert deleted["employee"] == 1
    assert deleted["confirmations"] == 1
    assert deleted["nudges"] == 1
    assert deleted["cognito_users"] == 1
    assert deleted["idempotency"] >= 1
    assert report["pseudonymized"]["requests"] == 1
    assert report["pseudonymized"]["audit"] >= 1

    # The table: nothing of the employee is left.
    assert _partition(table, f"{pk}#EMP#{DECIDER}") == []
    assert "Item" not in table.get_item(Key={"PK": pk, "SK": f"EMP#{DECIDER}"}, ConsistentRead=True)
    assert _partition(table, pk, f"CONFIRM#{DECIDER}#") == []
    assert _partition(table, f"{pk}#NUDGE#{DECIDER}") == []
    assert not _cognito_user_exists(cognito, DECIDER_EMAIL)

    # Someone else's request keeps its history, with the alias in place of the id.
    decided = table.get_item(
        Key={"PK": f"{pk}#EMP#{SUBJECT}", "SK": f"REQ#2027-03-01#{REQUEST_ID}"},
        ConsistentRead=True,
    )["Item"]
    assert decided["approver_id"] == alias
    assert decided["decided_by"] == alias
    assert decided["status"] == "APPROVED"

    # Audit records: none holds the raw id; one new record names the alias and counts.
    audit = _partition(table, fixtures["audit_pk"])
    assert audit and not any(DECIDER in json.dumps(item, default=str) for item in audit)
    deletions = [i for i in audit if i.get("tool") == "delete_employee"]
    assert any(i["inputs"] == {"pseudonym": alias} for i in deletions)

    # Only the fixture's own rows went (the deletion audit record is the one addition).
    assert _tenant_item_count(table, ACME) <= others_before + 1


# --- tenant offboarding ----------------------------------------------------------------------


def _write_bundle(s3: Any, tenant_id: str) -> None:
    """A small made-up bundle: four people and the handbook of the sample tenant, renamed."""
    source = TENANTS_DIR / GLOBEX
    tenant = json.loads((source / "tenant.json").read_text(encoding="utf-8"))
    tenant.update(tenant_id=tenant_id, name="Offtest Co", email_domain=f"{tenant_id}.example")
    employees = json.loads((source / "employees.json").read_text(encoding="utf-8"))[:4]
    for employee in employees:
        employee["email"] = employee["email"].replace("@globex.example", f"@{tenant_id}.example")
    handbook = (source / "handbook.md").read_text(encoding="utf-8").replace("Globex", "Offtest")
    validate(parse_seed(json.dumps(tenant), json.dumps(employees)))  # fail before any upload
    bodies = {
        "tenant.json": json.dumps(tenant, indent=2),
        "employees.json": json.dumps(employees, indent=2),
        "handbook.md": handbook,
    }
    assert set(bodies) == set(BUNDLE_FILES)
    for name, body in bodies.items():
        s3.put_object(
            Bucket=BUCKET,
            Key=f"tenants/{tenant_id}/{name}",
            Body=body.encode(),
            ServerSideEncryption="aws:kms",
        )


def _versions(s3: Any, prefix: str) -> list[Any]:
    found: list[Any] = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=BUCKET, Prefix=prefix):
        found.extend(page.get("Versions", []))
        found.extend(page.get("DeleteMarkers", []))
    return found


def _group_exists(cognito: Any, tenant_id: str) -> bool:
    try:
        cognito.get_group(UserPoolId=USER_POOL_ID, GroupName=f"tenant-{tenant_id}")
    except cognito.exceptions.ResourceNotFoundException:
        return False
    return True


@pytest.fixture
def throwaway(sfn: Any) -> Iterator[str]:
    """An onboarded throwaway tenant; offboarded again at the end if the test did not."""
    tenant_id = f"offtest-{secrets.token_hex(4)}"
    assert THROWAWAY_ID.fullmatch(tenant_id)
    s3 = boto3.client("s3")
    _write_bundle(s3, tenant_id)
    onboarded = wait_for(
        sfn,
        start_execution(sfn, ONBOARDING_ARN, tenant_id),
        poll_seconds=3.0,
        timeout_seconds=600.0,
    )
    try:
        assert onboarded["status"] == "SUCCEEDED", onboarded.get("error")
        yield tenant_id
    finally:
        assert THROWAWAY_ID.fullmatch(tenant_id)  # never clean up anything else
        _run(sfn, TENANT_ARN, {"tenant_id": tenant_id, "confirm_tenant_id": tenant_id})


def test_offboarding_a_throwaway_tenant_removes_everything_and_touches_no_other(
    table: Any, sfn: Any, throwaway: str
) -> None:
    s3 = boto3.client("s3")
    cognito = boto3.client("cognito-idp")
    assert _tenant_item_count(table, throwaway) > 0
    assert _versions(s3, f"tenants/{throwaway}/")

    acme_before = _tenant_item_count(table, ACME)
    globex_before = _tenant_item_count(table, GLOBEX)

    described = _run(sfn, TENANT_ARN, {"tenant_id": throwaway, "confirm_tenant_id": throwaway})
    assert described["status"] == "SUCCEEDED", described.get("error")
    report = json.loads(described["output"])
    assert report["status"] == "offboarded"
    assert report["verified"] is True
    assert all(report["checks"].values())
    deleted = report["deleted"]
    assert deleted["cognito_users"] == 4
    assert deleted["vectors"] > 0
    assert deleted["s3_objects"] >= 3
    assert deleted["table_items"] > 0
    assert report["skipped_foreign_users"] == 0

    # Every store is empty, and the report sits outside the deleted prefix.
    assert _tenant_item_count(table, throwaway) == 0
    assert not _group_exists(cognito, throwaway)
    assert _versions(s3, f"tenants/{throwaway}/") == []
    stored = json.loads(
        s3.get_object(Bucket=BUCKET, Key=report["report_key"])["Body"].read().decode()
    )
    assert report["report_key"].startswith(f"offboarding-reports/{throwaway}/")
    assert stored["verified"] is True
    assert stored["deleted"] == deleted
    assert "@" not in json.dumps(stored), "the stored report holds counts only"

    # The other tenants did not change.
    assert _tenant_item_count(table, ACME) == acme_before
    assert _tenant_item_count(table, GLOBEX) == globex_before


def test_a_protected_tenant_and_a_wrong_confirmation_are_refused(table: Any, sfn: Any) -> None:
    acme_before = _tenant_item_count(table, ACME)
    globex_before = _tenant_item_count(table, GLOBEX)

    protected = _run(sfn, TENANT_ARN, {"tenant_id": ACME, "confirm_tenant_id": ACME})
    assert protected["status"] == "FAILED"
    assert protected["error"] == "OffboardingRefused"

    wrong = _run(sfn, TENANT_ARN, {"tenant_id": GLOBEX, "confirm_tenant_id": ACME})
    assert wrong["status"] == "FAILED"
    assert wrong["error"] == "OffboardingRefused"

    time.sleep(1)
    assert _tenant_item_count(table, ACME) == acme_before
    assert _tenant_item_count(table, GLOBEX) == globex_before
