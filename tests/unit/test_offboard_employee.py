"""Employee deletion: refusals, exact removal, pseudonyms, Cognito and the report."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from moto import mock_aws

from auth.pre_token import Identity
from seed.load import seed_table
from seed.model import load_seed
from tests.unit.request_helpers import table
from tools.shared.audit import audit_item
from workflows.offboarding import employee as emp

__all__ = ["table"]

NOW = datetime(2027, 3, 1, 9, 30, tzinfo=UTC)
POOL = "pool"
# acme: e005 (Liam) reports to e004, manages nobody, is not the top approver (e002).
TARGET = "e005"
PSEUDO = emp.pseudonym("acme", TARGET)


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
        for tenant, ids in (("acme", ["e005", "e006"]), ("globex", ["e005"])):
            client.create_group(UserPoolId=pool, GroupName=f"tenant-{tenant}")
            for emp_id in ids:
                name = f"{tenant}-{emp_id}@x.example"
                client.admin_create_user(
                    UserPoolId=pool,
                    Username=name,
                    UserAttributes=[
                        {"Name": "custom:tenant_id", "Value": tenant},
                        {"Name": "custom:employee_id", "Value": emp_id},
                    ],
                )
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
        },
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
    assert any("acme-e005" in u for u in usernames(cognito))


def test_full_deletion(table: Any, cognito: Any) -> None:
    add_noise(table)
    before = all_items(table)
    users = usernames(cognito)

    report = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    after = all_items(table)

    assert report["status"] == "deleted"
    assert report["verified"] is True
    assert all(report["checks"].values()) and len(report["checks"]) == 7
    assert report["pseudonym"] == PSEUDO
    assert report["deleted"] == {
        "requests": 1,
        "balances": 3,
        "tickets": 1,
        "other": 0,
        "employee": 1,
        "confirmations": 1,
        "nudges": 1,
        "cognito_users": 1,
    }
    assert report["pseudonymized"] == {"requests": 1, "audit": 2}
    assert TARGET not in json.dumps(report)

    gone = {k for k in before if k not in after}
    assert gone == {
        k
        for k in before
        if k[0] == f"TENANT#acme#EMP#{TARGET}"
        or k == ("TENANT#acme", f"EMP#{TARGET}")
        or k == ("TENANT#acme", f"CONFIRM#{TARGET}#abc")
        or k[0] == f"TENANT#acme#NUDGE#{TARGET}"
    }
    assert len(gone) == 1 + 3 + 2 + 1 + 1

    # Everything else is untouched, except the pseudonymized and the new audit records.
    changed = {k for k in after if k in before and after[k] != before[k]}
    new = set(after) - set(before)
    assert len(new) == 1 and next(iter(new))[0] == "TENANT#acme#AUDIT#2027-03-01"
    assert {k for k in changed if "AUDIT" not in k[0]} == {
        ("TENANT#acme#EMP#e006", "REQ#2027-02-02#r2")
    }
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
    assert names == users - {"acme-e005@x.example"}
    assert "globex-e005@x.example" in names and "acme-e006@x.example" in names


def test_rerun_is_harmless(table: Any, cognito: Any) -> None:
    emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    again = emp.delete_employee(table, cognito, POOL, "acme", TARGET, NOW)
    assert again["verified"] is True
    assert sum(again["deleted"].values()) == 0
    assert again["pseudonymized"] == {"requests": 0, "audit": 0}


def test_verified_false_when_a_leftover_remains(
    table: Any, cognito: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    assert (item["approver_id"], item["n"], item["extra"]) == (PSEUDO, 2, "x")
    assert report["pseudonymized"]["requests"] == 1
