"""Employee deletion: refusals, exact removal, pseudonyms, Cognito and the report."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from auth.pre_token import Identity
from seed.load import seed_table
from seed.model import load_seed
from tests.unit.request_helpers import table
from tools.escalate_to_hr.handler import escalation_key
from tools.shared.audit import audit_item
from workflows.offboarding import employee as emp

__all__ = ["table"]

NOW = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)
POOL = "pool"
# acme: e005 (Liam) reports to e004, manages nobody, is not the top approver (e002).
TARGET = "e005"
EMAIL = {(t, e.employee_id): e.email for t in ("acme", "globex") for e in load_seed(t).employees}
TARGET_EMAIL = EMAIL[("acme", TARGET)]


def all_items(table: Any) -> dict[tuple[str, str], dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        page = table.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return {(i["PK"], i["SK"]): i for i in items}


@pytest.fixture
def cognito() -> Iterator[Any]:
    with mock_aws():
        client = boto3.client("cognito-idp")
        pool = client.create_user_pool(
            PoolName="p",
            Schema=[
                {"Name": "tenant_id", "AttributeDataType": "String", "Mutable": True},
                {"Name": "employee_id", "AttributeDataType": "String", "Mutable": True},
            ],
        )["UserPool"]["Id"]
        global POOL
        POOL = pool
        # Seeded users (make seed) are in no group; onboarded users are. acme e005 is ungrouped.
        for tenant, ids in (("acme", ["e005", "e006"]), ("globex", ["e005"])):
            client.create_group(UserPoolId=pool, GroupName=f"tenant-{tenant}")
            for emp_id in ids:
                name = EMAIL[(tenant, emp_id)]
                client.admin_create_user(
                    UserPoolId=pool,
                    Username=name,
                    UserAttributes=[
                        {"Name": "custom:tenant_id", "Value": tenant},
                        {"Name": "custom:employee_id", "Value": emp_id},
                    ],
                )
                if (tenant, emp_id) != ("acme", TARGET):
                    client.admin_add_user_to_group(
                        UserPoolId=pool, Username=name, GroupName=f"tenant-{tenant}"
                    )
        yield client


def usernames(client: Any) -> set[str]:
    return {u["Username"] for u in client.list_users(UserPoolId=POOL)["Users"]}


def add_noise(table: Any) -> None:
    """Rows for the target, for another employee and for another tenant."""
    for item in (
        {"PK": "TENANT#acme", "SK": f"CONFIRM#{TARGET}#abc", "status": "PROPOSED"},
        {"PK": "TENANT#acme", "SK": "CONFIRM#e006#abc", "status": "PROPOSED"},
        {"PK": f"TENANT#acme#NUDGE#{TARGET}", "SK": "TOPIC#t#WEEK#2027-W09"},
        {"PK": "TENANT#acme#NUDGE#e006", "SK": "TOPIC#t#WEEK#2027-W09"},
        {
            "PK": f"TENANT#acme#EMP#{TARGET}",
            "SK": "TICKET#2027-02-01#t1",
            "GSI1PK": "TENANT#acme#HRQUEUE",
            "GSI1SK": "2027-02-01#t1",
            "topic": "x",
        },
        {
            "PK": f"TENANT#acme#EMP#{TARGET}",
            "SK": "REQ#2027-04-05#r1",
            "status": "APPROVED",
            "approver_id": "e004",
            "request_id": "r1",
            "idempotency_key": "submit-abc",
        },
        # Idempotency records: four hold the id or belong to its requests, one is someone else's.
        {"PK": "TENANT#acme#IDEM#submit-abc", "SK": "IDEM"},
        {"PK": f"TENANT#acme#IDEM#cancel-{TARGET}-r1", "SK": "IDEM"},
        {"PK": "TENANT#acme#IDEM#decide-e004-r1", "SK": "IDEM"},
        {"PK": f"TENANT#acme#IDEM#decide-{TARGET}-r4", "SK": "IDEM"},
        {"PK": "TENANT#acme#IDEM#cancel-e006-r3", "SK": "IDEM"},
        # A request of another employee that the target decided.
        {
            "PK": "TENANT#acme#EMP#e006",
            "SK": "REQ#2027-02-04#r4",
            "request_id": "r4",
            "status": "APPROVED",
            "decided_by": TARGET,
            "approver_id": "e004",
        },
        # Rows of e0050, whose id starts with the target's.
        {"PK": "TENANT#acme", "SK": f"CONFIRM#{TARGET}0#abc"},
        {"PK": f"TENANT#acme#NUDGE#{TARGET}0", "SK": "TOPIC#t#WEEK#2027-W09"},
        {
            "PK": f"TENANT#acme#EMP#{TARGET}0",
            "SK": "REQ#2027-02-02#r9",
            "approver_id": f"{TARGET}0",
        },
        {"PK": f"TENANT#acme#IDEM#cancel-{TARGET}0-r9", "SK": "IDEM"},
        # Another employee's decided request that names the target as approver.
        {
            "PK": "TENANT#acme#EMP#e006",
            "SK": "REQ#2027-02-02#r2",
            "status": "APPROVED",
            "approver_id": TARGET,
            "decided_by": {"id": TARGET, "list": [TARGET, "e004"]},
            "note": f"{TARGET} approved",
        },
        # A request that names someone else; must stay as is.
        {"PK": "TENANT#acme#EMP#e006", "SK": "REQ#2027-02-03#r3", "approver_id": "e004"},
    ):
        table.put_item(Item=item)
    identity = Identity("acme", TARGET, "employee")
    other = Identity("acme", "e006", "employee")
    early = datetime(2027, 2, 10, 8, 0, tzinfo=UTC)
    table.put_item(
        Item=audit_item(identity, "get_pto_balance", {"employee": TARGET}, {}, early, "a1")
    )
    table.put_item(
        Item=audit_item(
            other,
            "decide",
            {"target": {"who": TARGET, "n": 3}, "ids": [TARGET, "e004"]},
            {"r": {"approver": TARGET}, "keep": "e004"},
            NOW,
            "a2",
        )
    )
    # Another tenant with the same employee id.
    seed_table(table, load_seed("globex"))
    table.put_item(Item={"PK": "TENANT#globex#NUDGE#e005", "SK": "TOPIC#t#WEEK#2027-W09"})


def test_bad_ids_rejected(table: Any, cognito: Any) -> None:
    before = all_items(table)
    for bad in ("", "a b", "e005#x", "x" * 65, "é"):
        with pytest.raises(ValueError):
            emp.delete_employee(table, cognito, POOL, "acme", bad, NOW)
    with pytest.raises(ValueError):
        emp.delete_employee(table, cognito, POOL, "Bad_Tenant", TARGET, NOW)
    assert all_items(table) == before


def test_handler_validates_event(table: Any) -> None:
    with pytest.raises(ValueError):
        emp.handler({"tenant_id": "acme", "employee_id": "a#b"}, None)
    with pytest.raises(ValueError):
        emp.handler({"employee_id": TARGET}, None)


@pytest.mark.parametrize(
    ("employee", "reason"),
    [("e004", emp.REASON_MANAGER), ("e006", emp.REASON_TOP_APPROVER)],
)
def test_refusals_change_nothing(table: Any, cognito: Any, employee: str, reason: str) -> None:
    add_noise(table)
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": "META"},
        UpdateExpression="SET top_approver_id = :e",
        ExpressionAttributeValues={":e": "e006"},
    )
    before = all_items(table)
    users = usernames(cognito)
    report = emp.delete_employee(table, cognito, POOL, "acme", employee, NOW)
    assert report["status"] == "refused"
    assert report["reason"] == reason
    assert report["verified"] is False
    assert employee not in json.dumps(report)
    assert all_items(table) == before
    assert usernames(cognito) == users


def test_pending_approvals_refuse(table: Any, cognito: Any) -> None:
    table.put_item(
        Item={
            "PK": "TENANT#acme#EMP#e006",
            "SK": "REQ#2027-04-05#rp",
            "status": "PENDING",
            "approver_id": TARGET,
            "GSI1PK": f"TENANT#acme#APPROVER#{TARGET}",
            "GSI1SK": "STATUS#PENDING#2027-02-26T09:00:00.000+00:00",
        }
    )
    before = all_items(table)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert (report["status"], report["reason"]) == ("refused", emp.REASON_PENDING)
    assert all_items(table) == before
    assert TARGET_EMAIL in usernames(cognito)


def test_full_deletion(table: Any, cognito: Any) -> None:
    add_noise(table)
    before = all_items(table)
    users = usernames(cognito)

    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    after = all_items(table)

    assert report["status"] == "deleted"
    assert report["verified"] is True
    assert all(report["checks"].values()) and len(report["checks"]) == 9
    PSEUDO = report["pseudonym"]
    assert re.fullmatch(r"deleted-[0-9a-f]{12}", PSEUDO)
    assert report["deleted"] == {
        "requests": 1,
        "balances": 3,
        "tickets": 1,
        "other": 0,
        "employee": 1,
        "confirmations": 1,
        "nudges": 1,
        "cognito_users": 1,
        "idempotency": 4,
        "bundle_entries_removed": 0,
    }
    assert report["pseudonymized"] == {"requests": 2, "audit": 2}
    assert TARGET not in json.dumps(report)

    gone = {k for k in before if k not in after}
    assert gone == {
        k
        for k in before
        if k[0] == f"TENANT#acme#EMP#{TARGET}"
        or k == ("TENANT#acme", f"EMP#{TARGET}")
        or k == ("TENANT#acme", f"CONFIRM#{TARGET}#abc")
        or k[0] == f"TENANT#acme#NUDGE#{TARGET}"
        or k[0]
        in {
            "TENANT#acme#IDEM#submit-abc",
            f"TENANT#acme#IDEM#cancel-{TARGET}-r1",
            "TENANT#acme#IDEM#decide-e004-r1",
            f"TENANT#acme#IDEM#decide-{TARGET}-r4",
        }
    }
    assert len(gone) == 1 + 3 + 2 + 1 + 1 + 4

    # Everything else is untouched, except the pseudonymized and the new audit records.
    changed = {k for k in after if k in before and after[k] != before[k]}
    new = set(after) - set(before)
    assert len(new) == 1 and next(iter(new))[0] == "TENANT#acme#AUDIT#2027-03-01"
    assert {k for k in changed if "AUDIT" not in k[0]} == {
        ("TENANT#acme#EMP#e006", "REQ#2027-02-02#r2"),
        ("TENANT#acme#EMP#e006", "REQ#2027-02-04#r4"),
    }
    assert after[("TENANT#acme#EMP#e006", "REQ#2027-02-04#r4")]["decided_by"] == PSEUDO
    # Second employee, other request and the other tenant: item for item.
    for k in before:
        if (
            k[0].startswith("TENANT#globex")
            or "e006" in k[0]
            and k not in changed
            or k[0] == "TENANT#acme#NUDGE#e006"
        ):
            assert after[k] == before[k]

    decided = after[("TENANT#acme#EMP#e006", "REQ#2027-02-02#r2")]
    assert decided["approver_id"] == PSEUDO
    assert decided["decided_by"] == {"id": PSEUDO, "list": [PSEUDO, "e004"]}
    assert decided["note"] == f"{TARGET} approved"  # only exact matches are replaced
    assert after[("TENANT#acme#EMP#e006", "REQ#2027-02-03#r3")]["approver_id"] == "e004"

    audits = [v for k, v in after.items() if k[0].startswith("TENANT#acme#AUDIT#")]
    by_tool = {a["tool"]: a for a in audits}
    assert by_tool["get_pto_balance"]["actor_id"] == PSEUDO
    assert by_tool["get_pto_balance"]["inputs"] == {"employee": PSEUDO}
    assert by_tool["decide"]["inputs"] == {
        "target": {"who": PSEUDO, "n": 3},
        "ids": [PSEUDO, "e004"],
    }
    assert by_tool["decide"]["result"] == {"r": {"approver": PSEUDO}, "keep": "e004"}
    assert by_tool["decide"]["actor_id"] == "e006"
    last = by_tool["delete_employee"]
    assert (last["actor_id"], last["role"]) == ("operator", "system")
    assert last["inputs"] == {"pseudonym": PSEUDO}
    assert TARGET not in json.dumps(last, default=str)
    # Keys never rewritten.
    assert all(TARGET not in k[0] and TARGET not in k[1] for k in after if "e006" in k[0])

    names = usernames(cognito)
    assert names == users - {TARGET_EMAIL}
    assert EMAIL[("globex", TARGET)] in names and EMAIL[("acme", "e006")] in names


def test_rerun_is_harmless(table: Any, cognito: Any) -> None:
    emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    again = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert again["status"] == "not_found"  # nothing is left, so the machine fails
    assert again["verified"] is True
    assert sum(again["deleted"].values()) == 0
    assert again["pseudonymized"] == {"requests": 0, "audit": 0}


def test_verified_false_when_a_leftover_remains(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_noise(table)
    real = emp._checks

    def leftover(*args: Any) -> dict[str, bool]:
        table.put_item(Item={"PK": f"TENANT#acme#EMP#{TARGET}", "SK": "BAL#VACATION"})
        return real(*args)

    monkeypatch.setattr(emp, "_checks", leftover)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["status"] == "deleted"
    assert report["checks"]["partition_empty"] is False
    assert report["verified"] is False


def test_concurrent_change_is_not_lost(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    table.put_item(
        Item={
            "PK": "TENANT#acme#EMP#e006",
            "SK": "REQ#2027-02-02#r2",
            "approver_id": TARGET,
            "n": 1,
        }
    )
    real = table.update_item
    calls = {"n": 0}

    def racing(**kw: Any) -> Any:
        if calls["n"] == 0:
            calls["n"] += 1
            table.put_item(
                Item={
                    "PK": "TENANT#acme#EMP#e006",
                    "SK": "REQ#2027-02-02#r2",
                    "approver_id": TARGET,
                    "n": 2,
                    "extra": "x",
                }
            )
        return real(**kw)

    monkeypatch.setattr(table, "update_item", racing, raising=False)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    item = table.get_item(Key={"PK": "TENANT#acme#EMP#e006", "SK": "REQ#2027-02-02#r2"})["Item"]
    assert (item["approver_id"], item["n"], item["extra"]) == (report["pseudonym"], 2, "x")
    assert report["pseudonymized"]["requests"] == 1


class Spy:
    """A Cognito client that records calls, and the table state when each one happened."""

    def __init__(self, inner: Any, table: Any) -> None:
        self.inner = inner
        self.table = table
        self.calls: list[str] = []
        self.snapshots: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.inner, name)
        if name not in ("admin_disable_user", "admin_user_global_sign_out", "admin_delete_user"):
            return target

        def call(**kw: Any) -> Any:
            self.calls.append(name)
            self.snapshots[name] = all_items(self.table)
            return target(**kw)

        return call


def test_access_is_cut_before_any_table_change(table: Any, cognito: Any) -> None:
    add_noise(table)
    before = all_items(table)
    spy = Spy(cognito, table)
    emp.delete_employee(table, spy, POOL, "acme", TARGET, NOW)
    assert spy.calls == ["admin_disable_user", "admin_user_global_sign_out", "admin_delete_user"]
    assert spy.snapshots["admin_disable_user"] == before
    assert spy.snapshots["admin_user_global_sign_out"] == before
    assert spy.snapshots["admin_delete_user"] == before
    assert all_items(table) != before


def test_refusal_does_not_disable_the_user(table: Any, cognito: Any) -> None:
    spy = Spy(cognito, table)
    report = emp.delete_employee(table, spy, POOL, "acme", "e004", NOW)
    assert report["status"] == "refused"
    assert spy.calls == []


def test_missing_user_is_skipped(table: Any, cognito: Any) -> None:
    cognito.admin_delete_user(UserPoolId=POOL, Username=TARGET_EMAIL)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["verified"] is True
    assert report["deleted"]["cognito_users"] == 0


def test_user_with_other_attributes_is_kept(table: Any, cognito: Any) -> None:
    cognito.admin_update_user_attributes(
        UserPoolId=POOL,
        Username=TARGET_EMAIL,
        UserAttributes=[{"Name": "custom:employee_id", "Value": "e777"}],
    )
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["deleted"]["cognito_users"] == 0
    assert TARGET_EMAIL in usernames(cognito)


def test_prefix_ids_are_untouched(table: Any, cognito: Any) -> None:
    add_noise(table)
    before = all_items(table)
    emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    after = all_items(table)
    prefixed = [k for k in before if f"{TARGET}0" in k[0] or f"{TARGET}0" in k[1]]
    assert len(prefixed) == 4
    for k in prefixed:
        assert after[k] == before[k]


def test_audit_sweep_is_limited_to_the_retention_window() -> None:
    days = emp._audit_days("2014-01-01", NOW.date())
    assert len(days) == 732
    assert days[-1] == "2027-03-01"
    assert emp._audit_days("2027-02-27", NOW.date()) == ["2027-02-27", "2027-02-28", "2027-03-01"]


def test_pseudonym_is_random() -> None:
    assert emp.new_pseudonym() != emp.new_pseudonym()


@pytest.mark.parametrize(
    "check",
    [
        "audit_clean",
        "approver_queue_clean",
        "cognito_user_gone",
        "no_confirmations",
        "idempotency_clean",
    ],
)
def test_each_check_can_fail(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    add_noise(table)
    monkeypatch.setattr(emp, "_sleep", lambda _s: None)
    real = emp._checks

    def leftover(*args: Any) -> dict[str, bool]:
        if check == "audit_clean":
            item = audit_item(Identity("acme", TARGET, "employee"), "t", {}, {}, NOW, "late")
            table.put_item(Item=item)
        elif check == "approver_queue_clean":
            table.put_item(
                Item={
                    "PK": "TENANT#acme#EMP#e006",
                    "SK": "REQ#x",
                    "GSI1PK": f"TENANT#acme#APPROVER#{TARGET}",
                    "GSI1SK": "STATUS#APPROVED#1",
                }
            )
        elif check == "cognito_user_gone":
            cognito.admin_create_user(
                UserPoolId=POOL,
                Username=TARGET_EMAIL,
                UserAttributes=[
                    {"Name": "custom:tenant_id", "Value": "acme"},
                    {"Name": "custom:employee_id", "Value": TARGET},
                ],
            )
        elif check == "idempotency_clean":
            table.put_item(Item={"PK": f"TENANT#acme#IDEM#cancel-{TARGET}-r1", "SK": "IDEM"})
        else:
            table.put_item(Item={"PK": "TENANT#acme", "SK": f"CONFIRM#{TARGET}#late"})
        return real(*args)

    monkeypatch.setattr(emp, "_checks", leftover)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["checks"][check] is False
    assert report["verified"] is False


def _fail_once(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    real = getattr(emp, name)
    state = {"failed": False}

    def flaky(*args: Any, **kw: Any) -> Any:
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("simulated failure")
        return real(*args, **kw)

    monkeypatch.setattr(emp, name, flaky)


def test_rerun_after_failure_following_the_cognito_delete(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_noise(table)
    _fail_once(monkeypatch, "_delete_idempotency")  # the first step after the user is deleted
    with pytest.raises(RuntimeError):
        emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert TARGET_EMAIL not in usernames(cognito)
    assert table.get_item(Key={"PK": "TENANT#acme", "SK": f"EMP#{TARGET}"}).get("Item")
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["verified"] is True
    assert TARGET_EMAIL not in usernames(cognito)


def test_rerun_after_failure_before_the_cognito_delete(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_noise(table)
    _fail_once(monkeypatch, "_revoke")
    with pytest.raises(RuntimeError):
        emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert TARGET_EMAIL in usernames(cognito)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["verified"] is True
    assert TARGET_EMAIL not in usernames(cognito)
    assert report["deleted"]["cognito_users"] == 1


# --- the onboarding bundle -------------------------------------------------------------------

BUCKET = "bundles"
BUNDLE_KEY = "tenants/acme/employees.json"


def _people(*ids: str) -> bytes:
    return json.dumps([{"employee_id": i, "name": f"Person {i}"} for i in ids]).encode()


@pytest.fixture
def s3(cognito: Any) -> Any:
    client = boto3.client("s3")
    client.create_bucket(Bucket=BUCKET)
    client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    return client


def _versions(s3: Any, key: str = BUNDLE_KEY) -> list[Any]:
    page = s3.list_object_versions(Bucket=BUCKET, Prefix=key)
    return [
        v for v in (*page.get("Versions", []), *page.get("DeleteMarkers", [])) if v["Key"] == key
    ]


def _current_ids(s3: Any) -> list[str]:
    body = json.loads(s3.get_object(Bucket=BUCKET, Key=BUNDLE_KEY)["Body"].read())
    return [e["employee_id"] for e in body]


def _delete(table: Any, cognito: Any, s3: Any) -> dict[str, Any]:
    return emp.delete_employee(
        table, cognito, POOL, "acme", TARGET, NOW, s3=s3, bundle_bucket=BUCKET
    )


def test_bundle_entry_and_older_versions_are_removed(table: Any, cognito: Any, s3: Any) -> None:
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006"))
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006", "e007"))
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY + ".bak", Body=_people(TARGET))
    s3.put_object(Bucket=BUCKET, Key="tenants/globex/employees.json", Body=_people(TARGET))
    s3.delete_object(Bucket=BUCKET, Key=BUNDLE_KEY)  # a delete marker on top ...
    s3.put_object(
        Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006", "e007")
    )  # ... then back

    report = _delete(table, cognito, s3)

    assert report["verified"] is True and report["checks"]["bundle_clean"] is True
    assert report["deleted"]["bundle_entries_removed"] == 1
    assert _current_ids(s3) == ["e006", "e007"]
    assert len(_versions(s3)) == 1  # older versions and the delete marker are gone
    assert len(_versions(s3, BUNDLE_KEY + ".bak")) == 1
    assert len(_versions(s3, "tenants/globex/employees.json")) == 1
    assert TARGET not in json.dumps(report)


def test_bundle_missing_or_not_configured_counts_zero(table: Any, cognito: Any, s3: Any) -> None:
    missing = _delete(table, cognito, s3)
    assert missing["deleted"]["bundle_entries_removed"] == 0
    assert missing["checks"]["bundle_clean"] is True
    none = emp.delete_employee(table, cognito, POOL, "acme", "e006", NOW, s3=s3, bundle_bucket=None)
    assert none["deleted"]["bundle_entries_removed"] == 0
    assert none["checks"]["bundle_clean"] is True


def test_missing_bundle_is_never_read(
    table: Any, cognito: Any, s3: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without s3:ListBucket, real S3 answers a read of a missing key with AccessDenied.
    def denied(*_: Any, **__: Any) -> Any:
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    monkeypatch.setattr(s3, "get_object", denied)
    report = _delete(table, cognito, s3)
    assert report["verified"] is True and report["checks"]["bundle_clean"] is True
    assert report["deleted"]["bundle_entries_removed"] == 0


def test_bundle_is_cleaned_before_the_emp_item_goes(
    table: Any, cognito: Any, s3: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006"))
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006"))

    def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("s3 down")

    monkeypatch.setattr(s3, "delete_objects", boom)
    with pytest.raises(RuntimeError):
        _delete(table, cognito, s3)
    assert table.get_item(Key={"PK": "TENANT#acme", "SK": f"EMP#{TARGET}"}).get("Item")
    monkeypatch.undo()
    # The current file is already rewritten; the rerun still finds the person and finishes.
    report = _delete(table, cognito, s3)
    assert report["status"] == "deleted" and report["verified"] is True
    assert report["deleted"]["bundle_entries_removed"] == 0
    assert len(_versions(s3)) == 1 and _current_ids(s3) == ["e006"]


def test_bundle_with_only_a_delete_marker_current_loses_every_version(
    table: Any, cognito: Any, s3: Any
) -> None:
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET))
    s3.delete_object(Bucket=BUCKET, Key=BUNDLE_KEY)
    report = _delete(table, cognito, s3)
    assert report["checks"]["bundle_clean"] is True
    assert _versions(s3) == []


def test_bundle_clean_check_fails_on_a_leftover(
    table: Any, cognito: Any, s3: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006"))
    real = emp._checks

    def leftover(*args: Any) -> dict[str, bool]:
        s3.put_object(Bucket=BUCKET, Key=BUNDLE_KEY, Body=_people(TARGET, "e006"))
        return real(*args)

    monkeypatch.setattr(emp, "_checks", leftover)
    report = _delete(table, cognito, s3)
    assert report["checks"]["bundle_clean"] is False
    assert report["verified"] is False


# --- not found, audit window, midnight, index lag, escalation keys -----------------------------


def test_unknown_employee_is_not_found(table: Any, cognito: Any) -> None:
    before = all_items(table)
    users = usernames(cognito)
    report = emp.delete_employee(table, cognito, POOL, "acme", "e0070", NOW)
    assert report["status"] == "not_found"
    assert report["verified"] is True
    assert all_items(table) == before  # not even an audit record
    assert usernames(cognito) == users


def test_audit_before_the_start_date_is_pseudonymized(table: Any, cognito: Any) -> None:
    add_noise(table)  # holds an audit record of the target dated 2027-02-10
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": f"EMP#{TARGET}"},
        UpdateExpression="SET start_date = :d",
        ExpressionAttributeValues={":d": "2027-02-25"},
    )
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["checks"]["audit_clean"] is True and report["pseudonymized"]["audit"] == 2
    early = table.query(
        KeyConditionExpression="PK = :p",
        ExpressionAttributeValues={":p": "TENANT#acme#AUDIT#2027-02-10"},
    )["Items"]
    assert [i["actor_id"] for i in early] == [report["pseudonym"]]


def test_audit_window_starts_at_the_tenant_not_the_employee() -> None:
    today = NOW.date()
    assert len(emp._audit_days(None, today)) == 732
    assert len(emp._audit_days("not a date", today)) == 732
    assert emp._audit_days("2027-02-27T10:00:00+00:00", today) == [
        "2027-02-27",
        "2027-02-28",
        "2027-03-01",
    ]
    assert emp._audit_days("2030-01-01", today) == ["2027-03-01"]


def test_tenant_created_at_sets_the_window(table: Any, cognito: Any) -> None:
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": "META"},
        UpdateExpression="SET created_at = :d",
        ExpressionAttributeValues={":d": "2027-03-01T00:00:00+00:00"},
    )
    table.put_item(
        Item=audit_item(
            Identity("acme", TARGET, "employee"),
            "t",
            {},
            {},
            datetime(2027, 2, 20, tzinfo=UTC),
            "x",
        )
    )
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    # Records older than the tenant cannot exist, so the sweep starts at its creation.
    assert report["pseudonymized"]["audit"] == 0


def test_a_run_that_crosses_midnight_sweeps_the_new_day(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tomorrow = datetime(2027, 3, 2, 0, 0, 5, tzinfo=UTC)
    table.put_item(
        Item=audit_item(Identity("acme", TARGET, "employee"), "late", {}, {}, tomorrow, "late")
    )
    monkeypatch.setattr(emp, "utc_now", lambda: tomorrow)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["pseudonymized"]["audit"] == 1
    assert report["checks"]["audit_clean"] is True


def test_approver_queue_check_reads_the_index_again_after_a_wait(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(emp, "_sleep", waits.append)
    real = emp._query
    calls = {"gsi": 0}

    def lagging(tbl: Any, pk: str, prefix: str | None = None, index: str | None = None) -> Any:
        if index and pk.endswith(f"#APPROVER#{TARGET}"):
            calls["gsi"] += 1
            if calls["gsi"] == 3:  # refusal, candidates, then the first read in the checks lags
                return [{"PK": "x", "SK": "y"}]
        return real(tbl, pk, prefix, index)

    monkeypatch.setattr(emp, "_query", lagging)
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert waits == [2.0]
    assert report["checks"]["approver_queue_clean"] is True


def test_escalation_idempotency_key_is_deleted(table: Any, cognito: Any) -> None:
    created = "2027-02-01T10:00:00.123+00:00"
    table.put_item(
        Item={
            "PK": f"TENANT#acme#EMP#{TARGET}",
            "SK": f"TICKET#{created}#t1",
            "topic": "  Parental   Leave ",
            "created_at": created,
        }
    )
    key = escalation_key(
        Identity("acme", TARGET, "employee"), "parental leave", datetime.fromisoformat(created)
    )
    table.put_item(Item={"PK": f"TENANT#acme#IDEM#{key}", "SK": "IDEM"})
    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert report["deleted"]["idempotency"] == 1
    assert report["checks"]["idempotency_clean"] is True
    assert "Item" not in table.get_item(Key={"PK": f"TENANT#acme#IDEM#{key}", "SK": "IDEM"})
