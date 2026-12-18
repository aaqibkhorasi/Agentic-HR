"""Dashboard, alarms, metric filters and per-tenant usage on the deployed dev stack.

Run with `make test-integration` after applying the observability module and
`make seed TENANT=acme`. One chat turn (a model call) per run; the Usage counter it
bumps is left in place, nothing else is written.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest

from agent.chat import ask, new_session_id, runtime_url, sign_in

pytestmark = pytest.mark.integration

PREFIX = os.environ.get("AGENTIC_HR_NAME_PREFIX", "")
DASHBOARD = os.environ.get("AGENTIC_HR_DASHBOARD_NAME", "")
ALARM_TOPIC = os.environ.get("AGENTIC_HR_ALARM_TOPIC_ARN", "")
AGENT_LOG_GROUP = os.environ.get("AGENTIC_HR_AGENT_LOG_GROUP", "")
TABLE_NAME = os.environ.get("AGENTIC_HR_TABLE_NAME", "")
USER_POOL_ID = os.environ.get("AGENTIC_HR_USER_POOL_ID", "")
CLIENT_ID = os.environ.get("AGENTIC_HR_CLIENT_ID", "")
RUNTIME_ARN = os.environ.get("AGENTIC_HR_RUNTIME_ARN", "")
PASSWORD = os.environ.get("AGENTIC_HR_DEMO_PASSWORD", "")

SOFIA = "sofia.marquez@acme.example"
NAMESPACE = f"{PREFIX}/HrAgent"


@pytest.fixture(scope="module", autouse=True)
def _require_stack() -> None:
    if not (PREFIX and DASHBOARD and ALARM_TOPIC and AGENT_LOG_GROUP and TABLE_NAME):
        pytest.skip("needs the applied observability module (make test-integration)")


def test_dashboard_names_its_widgets() -> None:
    body = boto3.client("cloudwatch").get_dashboard(DashboardName=DASHBOARD)["DashboardBody"]
    titles = [w["properties"]["title"] for w in json.loads(body)["widgets"]]

    assert f"{PREFIX}-hr-agent" == DASHBOARD
    for expected in (
        "Turn latency (p50, p95)",
        "Tool error rate (%, 5 min)",
        "Approvals started minus finished",
        "Escalation calls",
        "Tokens and estimated cost per tenant per day",
    ):
        assert any(t.startswith(expected) for t in titles), (expected, titles)
    assert "est_cost_usd" in body


def alarms() -> dict[str, dict[str, Any]]:
    found = boto3.client("cloudwatch").describe_alarms(AlarmNamePrefix=f"{PREFIX}-")
    return {a["AlarmName"]: a for a in found["MetricAlarms"]}


def test_alarms_exist_with_the_expected_metrics_and_actions() -> None:
    by_name = alarms()

    for name in ("approval-executions-failed", "onboarding-executions-failed"):
        alarm = by_name[f"{PREFIX}-{name}"]
        assert alarm["Namespace"] == "AWS/States"
        assert alarm["MetricName"] == "ExecutionsFailed"
        assert alarm["Threshold"] == 0
    approval = by_name[f"{PREFIX}-approval-executions-failed"]
    assert approval["Dimensions"][0]["Value"].endswith(f"{PREFIX}-approval")

    budget = by_name[f"{PREFIX}-budget-exceeded"]
    assert (budget["Namespace"], budget["MetricName"]) == (NAMESPACE, "BudgetExceeded")
    assert budget["Threshold"] == 1

    rate = by_name[f"{PREFIX}-tool-error-rate"]
    used = {q["MetricStat"]["Metric"]["MetricName"] for q in rate["Metrics"] if "MetricStat" in q}
    assert used == {"ToolCalls", "ToolErrors"}

    for name in (
        "approval-executions-failed",
        "onboarding-executions-failed",
        "budget-exceeded",
        "tool-error-rate",
    ):
        alarm = by_name[f"{PREFIX}-{name}"]
        assert alarm["AlarmActions"] == [ALARM_TOPIC], name
        assert alarm["TreatMissingData"] == "notBreaching", name


def test_lambda_error_alarms_cover_every_function() -> None:
    by_name = alarms()
    paginator = boto3.client("lambda").get_paginator("list_functions")
    names = [
        f["FunctionName"]
        for page in paginator.paginate()
        for f in page["Functions"]
        if f["FunctionName"].startswith(f"{PREFIX}-")
    ]
    # tools (9), interceptor, inbox API, pre token, hold, onboarding steps
    assert len(names) >= 14, names
    for fn in names:
        alarm = by_name[f"{PREFIX}-lambda-errors-{fn}"]
        assert (alarm["Namespace"], alarm["MetricName"]) == ("AWS/Lambda", "Errors"), fn
        assert alarm["AlarmActions"] == [ALARM_TOPIC], fn


def test_alarm_topic_is_encrypted() -> None:
    attrs = boto3.client("sns").get_topic_attributes(TopicArn=ALARM_TOPIC)["Attributes"]

    assert attrs["TopicArn"].endswith(f"{PREFIX}-alarms")
    assert attrs["KmsMasterKeyId"]


def test_metric_filters_exist_and_match_log_lines() -> None:
    logs = boto3.client("logs")
    agent_filters = logs.describe_metric_filters(logGroupName=AGENT_LOG_GROUP)["metricFilters"]
    names = {t["metricName"] for f in agent_filters for t in f["metricTransformations"]}
    assert {"TurnLatencyMs", "Turns", "BudgetExceeded"} <= names

    tools = [
        "search-policy",
        "get-pto-balance",
        "submit-pto-request",
        "cancel-pto-request",
        "escalate-to-hr",
        "get-my-requests",
        "list-pending-approvals",
        "decide-request",
        "get-team-calendar",
    ]
    for tool in tools:
        group = f"/aws/lambda/{PREFIX}-{tool}"
        found = logs.describe_metric_filters(logGroupName=group)["metricFilters"]
        assert {'"tool_call"', '"tool_error"'} <= {f["filterPattern"] for f in found}, group

    # The deployed patterns must match what the code logs, in each log group's format.
    latency = next(
        f for f in agent_filters if f["metricTransformations"][0]["metricName"] == "TurnLatencyMs"
    )
    turn = json.dumps({"event": "agent_turn", "tenant_id": "acme", "latency_ms": 1234})
    other = json.dumps({"event": "budget_exceeded", "tenant_id": "acme"})
    matched = logs.test_metric_filter(
        filterPattern=latency["filterPattern"], logEventMessages=[turn, other]
    )["matches"]
    assert [m["eventNumber"] for m in matched] == [1]

    call = '[INFO]\t2026-01-01T00:00:00Z\treq\t{"event": "tool_call", "tool": "x"}'
    error = '[INFO]\t2026-01-01T00:00:00Z\treq\t{"event": "tool_error", "tool": "x"}'
    for pattern, expected in (('"tool_call"', [1]), ('"tool_error"', [2])):
        hits = logs.test_metric_filter(filterPattern=pattern, logEventMessages=[call, error])
        assert [m["eventNumber"] for m in hits["matches"]] == expected


def usage_requests(tenant_id: str) -> int:
    now = datetime.now(UTC)
    key = {"PK": f"TENANT#{tenant_id}#USAGE#{now:%Y-%m}", "SK": f"DAY#{now:%d}"}
    item = boto3.resource("dynamodb").Table(TABLE_NAME).get_item(Key=key, ConsistentRead=True)
    return int(item.get("Item", {}).get("requests", 0))


def test_a_chat_turn_adds_to_todays_usage() -> None:
    if not (USER_POOL_ID and CLIENT_ID and RUNTIME_ARN and PASSWORD):
        pytest.skip("needs AGENTIC_HR_DEMO_PASSWORD")
    token = sign_in(USER_POOL_ID, CLIENT_ID, SOFIA, PASSWORD)
    before = usage_requests("acme")

    result = ask(
        runtime_url(RUNTIME_ARN), token, new_session_id(), "What is my vacation balance in hours?"
    )
    assert "answer" in result

    after = before
    for _ in range(10):
        after = usage_requests("acme")
        if after > before:
            break
        time.sleep(1)
    assert after > before


def test_usage_widget_query_returns_token_sums() -> None:
    body = json.loads(
        boto3.client("cloudwatch").get_dashboard(DashboardName=DASHBOARD)["DashboardBody"]
    )
    widget = next(w for w in body["widgets"] if w["type"] == "log")
    logs = boto3.client("logs")
    now = int(time.time())
    started = logs.start_query(
        logGroupName=AGENT_LOG_GROUP,
        startTime=now - 7 * 86400,
        endTime=now,
        queryString=widget["properties"]["query"].split("\n", 1)[1].lstrip("| "),
    )["queryId"]
    for _ in range(60):
        result = logs.get_query_results(queryId=started)
        if result["status"] in ("Complete", "Failed", "Cancelled"):
            break
        time.sleep(1)
    assert result["status"] == "Complete", result["status"]
    rows = [{c["field"]: c["value"] for c in row} for row in result["results"]]
    acme = [r for r in rows if r.get("tenant_id") == "acme"]
    assert acme, rows
    assert all(int(r["input_tokens"]) > 0 and int(r["output_tokens"]) > 0 for r in acme), acme
    assert all(float(r["est_cost_usd"]) > 0 for r in acme), acme
