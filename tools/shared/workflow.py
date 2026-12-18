"""Resume the approval workflow that waits on a request.

The workflow holds a task token on the request item. A tool that settles the
request (cancel, approve, reject) commits first, then calls resume_workflow.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

import boto3
from botocore.exceptions import ClientError

from tools.shared.logs import log_event


def sfn_client() -> Any:
    return boto3.client("stepfunctions")


def resume_workflow(
    table: Any,
    item: Mapping[str, Any],
    outcome: Mapping[str, Any],
    tool: str,
    client: Callable[[], Any] = sfn_client,
) -> None:
    """Tell the waiting approval workflow how the request ended.

    The token is taken off the item only now, after the change committed, so a
    hold that stored its token after this call's read is not lost; a hold that
    runs later fails its status = PENDING condition and closes the task itself.
    The change is already committed, so nothing here may change the reply. The
    token is a credential for the execution and is never logged.
    """
    try:
        old = table.update_item(
            Key={"PK": item["PK"], "SK": item["SK"]},
            UpdateExpression="REMOVE task_token",
            ConditionExpression="attribute_exists(PK)",
            ReturnValues="UPDATED_OLD",
        ).get("Attributes", {})
        token = old.get("task_token")
        if isinstance(token, str) and token:
            client().send_task_success(taskToken=token, output=json.dumps(dict(outcome)))
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        log_event("workflow_resume_failed", tool=tool, error_code=code)
    except Exception as exc:  # the committed change stands whatever happens here
        log_event("workflow_resume_failed", tool=tool, error_code=type(exc).__name__)
