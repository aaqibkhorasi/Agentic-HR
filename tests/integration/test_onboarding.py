"""Globex after `make onboard TENANT=globex` on the deployed dev stack.

Checks the latest execution, the table records, the Cognito users and group, two tenants
answering the same question with their own numbers, and that a rerun changes nothing.
Read-only except the rerun, which writes nothing new (it leaves a new execution in history).
At most three model calls. Never prints passwords or tokens.

Seeded values: Kwame Asante (Globex) vacation 176 h, Globex carryover cap 3 days;
Sofia Marquez (Acme) carryover cap 5 days.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import boto3
import pytest
from boto3.dynamodb.conditions import Key

from agent.chat import ask, new_session_id, sign_in
from scripts.onboard import (
    OnboardError,
    refuse_if_running,
    start_execution,
    upload_bundle,
    wait_for,
)
from seed.model import TENANTS_DIR

pytestmark = pytest.mark.integration

USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
CLIENT_ID = os.environ.get("AGENTIC_HR_CLIENT_ID", "")
TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
API_URL = os.environ.get("AGENTIC_HR_API_URL", "")
MACHINE_ARN = os.environ.get("AGENTIC_HR_ONBOARDING_MACHINE_ARN", "")
BUNDLE_BUCKET = os.environ.get("AGENTIC_HR_ONBOARDING_BUCKET", "")
PASSWORD = os.environ.get("AGENTIC_HR_DEMO_PASSWORD", "")

KWAME = "kwame.asante@globex.example"
SOFIA = "sofia.marquez@acme.example"
CARRYOVER = "How many vacation days can I carry over into next year?"
EXECUTION_NAME = re.compile(r"globex-\d{14}")


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    needed = (USER_POOL_ID, CLIENT_ID, TABLE_NAME, API_URL, MACHINE_ARN, BUNDLE_BUCKET)
    if not all(needed):
        pytest.skip("needs the applied workflows and api modules (make test-integration)")


@pytest.fixture(scope="module")
def table() -> Any:
    return boto3.resource("dynamodb").Table(TABLE_NAME)


def _chat(token: str, prompt: str) -> str:
    __tracebackhide__ = True
    result = ask(API_URL, token, new_session_id(), prompt)
    assert "answer" in result, "the chat returned no answer"
    return str(result["answer"])


def _says_days(answer: str, days: int) -> bool:
    text = answer.lower()
    return bool(re.search(rf"\b{days}\s*(business\s+)?days?\b", text)) or (
        bool(re.search(rf"\b{days * 8}\s*hours?\b", text))
    )


def test_latest_globex_execution_succeeded() -> None:
    sfn = boto3.client("stepfunctions")
    names: list[tuple[Any, str, str]] = []
    for page in sfn.get_paginator("list_executions").paginate(stateMachineArn=MACHINE_ARN):
        for execution in page["executions"]:
            if EXECUTION_NAME.fullmatch(execution["name"]):
                names.append((execution["startDate"], execution["name"], execution["status"]))
    assert names, "no Globex onboarding execution found"
    assert max(names)[2] == "SUCCEEDED"


def test_tenant_budget_employees_and_handbook_records(table: Any) -> None:
    pk = "TENANT#globex"
    meta = table.get_item(Key={"PK": pk, "SK": "META"}, ConsistentRead=True)["Item"]
    assert meta["status"] == "ACTIVE"
    assert meta.get("onboarded_at")

    budget = table.get_item(Key={"PK": pk, "SK": "BUDGET"}, ConsistentRead=True)["Item"]
    assert int(budget["daily_tokens"]) > 0

    employees = table.query(
        KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with("EMP#"),
        ConsistentRead=True,
    )["Items"]
    assert len(employees) == 12

    doc = table.get_item(Key={"PK": pk, "SK": "DOC#handbook"}, ConsistentRead=True).get("Item")
    assert doc, "the handbook record is missing"


def test_globex_users_are_in_the_group_and_none_has_another_tenant() -> None:
    cognito = boto3.client("cognito-idp")
    members: list[dict[str, Any]] = []
    for page in cognito.get_paginator("list_users_in_group").paginate(
        UserPoolId=USER_POOL_ID, GroupName="tenant-globex"
    ):
        members.extend(page["Users"])
    assert len(members) == 12
    for user in members:
        attrs = {a["Name"]: a["Value"] for a in user["Attributes"]}
        assert attrs.get("custom:tenant_id") == "globex"

    everyone: list[dict[str, Any]] = []
    for page in cognito.get_paginator("list_users").paginate(UserPoolId=USER_POOL_ID):
        everyone.extend(page["Users"])
    globex_domain = [
        u
        for u in everyone
        if any(
            a["Name"] == "email" and a["Value"].endswith("@globex.example") for a in u["Attributes"]
        )
    ]
    assert len(globex_domain) == 12
    for user in globex_domain:
        attrs = {a["Name"]: a["Value"] for a in user["Attributes"]}
        assert attrs.get("custom:tenant_id") != "acme"
        assert attrs.get("custom:tenant_id") == "globex"


def test_each_tenant_answers_with_its_own_numbers() -> None:
    if not PASSWORD:
        pytest.skip("needs AGENTIC_HR_DEMO_PASSWORD")
    kwame = sign_in(USER_POOL_ID, CLIENT_ID, KWAME, PASSWORD)
    balance = _chat(kwame, "How many vacation hours do I have?")
    assert "176" in balance

    globex = _chat(kwame, CARRYOVER)
    assert _says_days(globex, 3), "Globex carryover should be 3 days (24 hours)"
    cited = {m.lower() for m in re.findall(r"\bsection\s+(\d+(?:\.\d+)?)", globex, re.IGNORECASE)}
    cited |= set(re.findall(r"(?<![\d.])(\d+\.\d+)(?![\d.])", globex))
    handbook = (TENANTS_DIR / "globex" / "handbook.md").read_text(encoding="utf-8")
    headings = {m.group(1) for m in re.finditer(r"^#+\s+(\d+(?:\.\d+)?)\b", handbook, re.MULTILINE)}
    assert cited & headings, "no section of the Globex handbook is cited"

    sofia = sign_in(USER_POOL_ID, CLIENT_ID, SOFIA, PASSWORD)
    acme = _chat(sofia, CARRYOVER)
    assert _says_days(acme, 5), "Acme carryover should be 5 days (40 hours)"


def test_rerunning_the_onboarding_changes_nothing() -> None:
    sfn = boto3.client("stepfunctions")
    try:
        refuse_if_running(sfn, MACHINE_ARN, "globex")  # before the upload overwrites the bundle
    except OnboardError as exc:
        pytest.skip(str(exc))
    upload_bundle(boto3.client("s3"), BUNDLE_BUCKET, "globex")
    output = wait_for(sfn, start_execution(sfn, MACHINE_ARN, "globex"))
    assert output["status"] == "SUCCEEDED"
    results = {step: r["Payload"] for step, r in json.loads(output["output"])["results"].items()}
    assert results["write_records"]["written"] == 0
    assert results["create_users"]["created"] == 0
    assert results["index_handbook"]["status"] == "unchanged"
    assert results["set_budget"]["written"] == 0
    assert results["activate"]["status"] == "ACTIVE"
    assert results["activate"]["changed"] is False
