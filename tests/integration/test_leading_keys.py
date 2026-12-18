"""Proves the tenant session policy with the real IAM policy evaluator.

Run with `make test-integration`. Nothing is written: the tests only call the IAM
policy simulator with the policy that `tools.shared.tenant_data.session_policy`
builds, and with the deployed tool roles.
"""

import json
import os
from typing import Any

import boto3
import pytest

from tools.shared.tenant_data import session_policy

pytestmark = pytest.mark.integration

TABLE_ARN = os.environ.get("AGENTIC_HR_TABLE_ARN", "")
NAME_PREFIX = os.environ.get("AGENTIC_HR_NAME_PREFIX", "")
TOOLS = (
    "search-policy",
    "get-pto-balance",
    "submit-pto-request",
    "cancel-pto-request",
    "get-my-requests",
    "list-pending-approvals",
    "decide-request",
    "get-team-calendar",
    "inbox-api",
)


@pytest.fixture(scope="module", autouse=True)
def _require_dev_stack() -> None:
    if not TABLE_ARN or not NAME_PREFIX:
        pytest.skip("set AGENTIC_HR_TABLE_ARN and AGENTIC_HR_NAME_PREFIX (make test-integration)")


@pytest.fixture(scope="module")
def iam() -> Any:
    return boto3.client("iam")


@pytest.fixture(scope="module")
def account() -> str:
    return str(boto3.client("sts").get_caller_identity()["Account"])


def _decision(
    iam: Any, action: str, resource: str, keys: list[str] | None, tenant: str = "acme"
) -> str:
    context = (
        [
            {
                "ContextKeyName": "dynamodb:LeadingKeys",
                "ContextKeyValues": keys,
                "ContextKeyType": "stringList",
            }
        ]
        if keys is not None
        else []
    )
    result = iam.simulate_custom_policy(
        PolicyInputList=[json.dumps(session_policy(tenant, TABLE_ARN))],
        ActionNames=[action],
        ResourceArns=[resource],
        ContextEntries=context,
    )
    return str(result["EvaluationResults"][0]["EvalDecision"])


@pytest.mark.parametrize(
    ("action", "index", "keys"),
    [
        ("dynamodb:GetItem", False, ["TENANT#acme#EMP#e005"]),
        ("dynamodb:Query", True, ["TENANT#acme#APPROVER#e004"]),
        ("dynamodb:PutItem", False, ["TENANT#acme"]),
    ],
)
def test_own_tenant_keys_are_allowed(iam: Any, action: str, index: bool, keys: list[str]) -> None:
    resource = f"{TABLE_ARN}/index/GSI1" if index else TABLE_ARN
    assert _decision(iam, action, resource, keys) == "allowed"


@pytest.mark.parametrize(
    ("action", "keys"),
    [
        ("dynamodb:GetItem", ["TENANT#globex#EMP#e005"]),
        ("dynamodb:GetItem", ["TENANT#acme-eu#EMP#e001"]),
        ("dynamodb:GetItem", ["TENANT#acmex"]),
        ("dynamodb:BatchGetItem", ["TENANT#acme#EMP#e005", "TENANT#globex#EMP#e005"]),
    ],
)
def test_other_tenant_keys_are_denied(iam: Any, action: str, keys: list[str]) -> None:
    assert _decision(iam, action, TABLE_ARN, keys) == "implicitDeny"


@pytest.mark.parametrize("action", ["dynamodb:Scan", "dynamodb:DescribeTable"])
def test_calls_without_a_leading_key_are_denied(iam: Any, action: str) -> None:
    assert _decision(iam, action, TABLE_ARN, None) == "implicitDeny"


@pytest.mark.parametrize("tool", TOOLS)
def test_execution_roles_cannot_read_the_table(iam: Any, account: str, tool: str) -> None:
    arn = f"arn:aws:iam::{account}:role/{NAME_PREFIX}-{tool}"
    result = iam.simulate_principal_policy(
        PolicySourceArn=arn, ActionNames=["dynamodb:GetItem"], ResourceArns=[TABLE_ARN]
    )
    assert result["EvaluationResults"][0]["EvalDecision"] == "implicitDeny"


def _data_role_decision(
    iam: Any, account: str, tool: str, action: str, keys: list[str] | None, tag: str | None
) -> str:
    context: list[dict[str, Any]] = []
    if tag is not None:
        context.append(
            {
                "ContextKeyName": "aws:PrincipalTag/tenant_id",
                "ContextKeyValues": [tag],
                "ContextKeyType": "string",
            }
        )
    if keys is not None:
        context.append(
            {
                "ContextKeyName": "dynamodb:LeadingKeys",
                "ContextKeyValues": keys,
                "ContextKeyType": "stringList",
            }
        )
    result = iam.simulate_principal_policy(
        PolicySourceArn=f"arn:aws:iam::{account}:role/{NAME_PREFIX}-data-{tool}",
        ActionNames=[action],
        ResourceArns=[TABLE_ARN],
        ContextEntries=context,
    )
    return str(result["EvaluationResults"][0]["EvalDecision"])


@pytest.mark.parametrize(
    ("tool", "action"),
    [("submit-pto-request", "dynamodb:GetItem"), ("get-pto-balance", "dynamodb:Query")],
)
def test_data_role_allows_its_own_actions_for_the_tagged_tenant(
    iam: Any, account: str, tool: str, action: str
) -> None:
    keys = ["TENANT#acme#EMP#e005"]
    assert _data_role_decision(iam, account, tool, action, keys, "acme") == "allowed"


@pytest.mark.parametrize(
    "keys",
    [
        ["TENANT#globex#EMP#e005"],
        ["TENANT#acme-eu#EMP#e001"],
        ["TENANT#acme#EMP#e1", "TENANT#globex"],
    ],
)
def test_data_role_denies_other_tenants_keys_without_a_session_policy(
    iam: Any, account: str, keys: list[str]
) -> None:
    decision = _data_role_decision(
        iam, account, "submit-pto-request", "dynamodb:GetItem", keys, "acme"
    )
    assert decision == "implicitDeny"


def test_data_role_denies_a_call_with_no_tenant_tag(iam: Any, account: str) -> None:
    decision = _data_role_decision(
        iam, account, "submit-pto-request", "dynamodb:GetItem", ["TENANT#acme#EMP#e005"], None
    )
    assert decision == "implicitDeny"


def test_data_role_denies_a_call_with_no_leading_key(iam: Any, account: str) -> None:
    assert _data_role_decision(iam, account, "get-pto-balance", "dynamodb:Scan", None, "acme") == (
        "implicitDeny"
    )
