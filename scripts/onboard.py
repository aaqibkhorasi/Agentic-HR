"""Operator entry point for tenant onboarding (dev).

    python -m scripts.onboard run globex --bucket B --state-machine ARN
    python -m scripts.onboard demo-passwords globex --user-pool-id P

`run` uploads seed/tenants/<tenant>/ to the bundle bucket, starts the onboarding
state machine and waits for it. It prints the status and the per-step counts,
never names, emails or passwords. The exit code is 0 only when it succeeded.

`demo-passwords` sets AGENTIC_HR_DEMO_PASSWORD as a permanent password for the
tenant's users (dev only). It refuses any user that belongs to another tenant
and never prints the password.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Final

import boto3

from seed.load import MIN_PASSWORD_LENGTH, PASSWORD_ENV
from seed.model import TENANTS_DIR, SeedError, load_seed

TENANT_ID_PATTERN: Final = re.compile(r"[a-z][a-z0-9-]{1,30}")
BUNDLE_FILES: Final = ("tenant.json", "employees.json", "handbook.md")
STEP_ORDER: Final = (
    "validate",
    "write_records",
    "create_users",
    "index_handbook",
    "set_budget",
    "activate",
)
POLL_SECONDS: Final = 5.0
TIMEOUT_SECONDS: Final = 900.0


class OnboardError(Exception):
    """A problem the operator can fix; the message is safe to print."""


def check_tenant_id(tenant_id: str) -> str:
    if not TENANT_ID_PATTERN.fullmatch(tenant_id):
        raise OnboardError("tenant id must match [a-z][a-z0-9-]{1,30}")
    return tenant_id


def upload_bundle(s3: Any, bucket: str, tenant_id: str) -> list[str]:
    """Upload the three bundle files with SSE-KMS; returns the keys."""
    folder = TENANTS_DIR / tenant_id
    keys: list[str] = []
    for name in BUNDLE_FILES:
        path = folder / name
        if not path.is_file():
            raise OnboardError(f"missing bundle file: seed/tenants/{tenant_id}/{name}")
        key = f"tenants/{tenant_id}/{name}"
        s3.put_object(
            Bucket=bucket, Key=key, Body=path.read_bytes(), ServerSideEncryption="aws:kms"
        )
        keys.append(key)
    return keys


def running_executions(sfn: Any, state_machine_arn: str, tenant_id: str) -> list[str]:
    """Names of RUNNING executions of this tenant's onboarding."""
    names: list[str] = []
    pattern = re.compile(rf"{re.escape(tenant_id)}-\d{{14}}")
    paginator = sfn.get_paginator("list_executions")
    for page in paginator.paginate(stateMachineArn=state_machine_arn, statusFilter="RUNNING"):
        for execution in page["executions"]:
            if pattern.fullmatch(execution["name"]):
                names.append(execution["name"])
    return names


def execution_name(tenant_id: str, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d%H%M%S")
    return f"{tenant_id}-{stamp}"


def refuse_if_running(sfn: Any, state_machine_arn: str, tenant_id: str) -> None:
    running = running_executions(sfn, state_machine_arn, tenant_id)
    if running:
        raise OnboardError(f"an onboarding for {tenant_id} is already running: {running[0]}")


def start_execution(sfn: Any, state_machine_arn: str, tenant_id: str) -> str:
    # Check-then-start is not atomic; one operator runs this, and every step is idempotent.
    refuse_if_running(sfn, state_machine_arn, tenant_id)
    response = sfn.start_execution(
        stateMachineArn=state_machine_arn,
        name=execution_name(tenant_id),
        input=json.dumps({"tenant_id": tenant_id}),
    )
    return str(response["executionArn"])


def wait_for(
    sfn: Any,
    execution_arn: str,
    poll_seconds: float = POLL_SECONDS,
    timeout_seconds: float = TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    waited = 0.0
    while True:
        described: dict[str, Any] = sfn.describe_execution(executionArn=execution_arn)
        if described["status"] != "RUNNING":
            return described
        if waited >= timeout_seconds:
            raise OnboardError("timed out waiting for the onboarding; it may still be running")
        sleep(poll_seconds)
        waited += poll_seconds


def summarize(described: dict[str, Any]) -> list[str]:
    """Status line plus one line of counts per step. No personal data."""
    lines = [f"status: {described['status']}"]
    output = described.get("output")
    if output:
        results = json.loads(output).get("results", {})
        for step in STEP_ORDER:
            payload = results.get(step, {}).get("Payload")
            if isinstance(payload, dict):
                counts = ", ".join(f"{k}={v}" for k, v in payload.items() if _is_safe(k, v))
                lines.append(f"  {step}: {counts}")
    if described["status"] != "SUCCEEDED":
        # The Fail state carries the error name and a fixed cause, no raw detail.
        if described.get("error"):
            lines.append(f"error: {described['error']}")
        if described.get("cause"):
            lines.append(f"cause: {described['cause']}")
    return lines


def _is_safe(key: str, value: Any) -> bool:
    """Counts and the status word only; anything else could carry data."""
    return (isinstance(value, int) and not isinstance(value, bool)) or key == "status"


def run_onboarding(
    tenant_id: str,
    bucket: str,
    state_machine_arn: str,
    s3: Any,
    sfn: Any,
    poll_seconds: float = POLL_SECONDS,
    timeout_seconds: float = TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    check_tenant_id(tenant_id)
    load_seed(tenant_id)  # fail early on a bad local bundle
    # Check first: a refused run must not overwrite a bundle a running execution reads.
    refuse_if_running(sfn, state_machine_arn, tenant_id)
    keys = upload_bundle(s3, bucket, tenant_id)
    print(f"{tenant_id}: uploaded {len(keys)} files")
    arn = start_execution(sfn, state_machine_arn, tenant_id)
    print(f"{tenant_id}: started {arn.rsplit(':', 1)[-1]}")
    described = wait_for(sfn, arn, poll_seconds, timeout_seconds, sleep)
    for line in summarize(described):
        print(line)
    return 0 if described["status"] == "SUCCEEDED" else 1


def set_demo_passwords(cognito: Any, pool_id: str, tenant_id: str, password: str) -> int:
    """Set the demo password for the tenant's users; refuse users of other tenants.

    Every user is checked before any password changes, so a refusal changes nothing.
    """
    check_tenant_id(tenant_id)
    if len(password) < MIN_PASSWORD_LENGTH:
        raise OnboardError(f"{PASSWORD_ENV} must be at least {MIN_PASSWORD_LENGTH} characters")
    seed = load_seed(tenant_id)
    emails: list[str] = []
    for employee in seed.employees:
        try:
            user = cognito.admin_get_user(UserPoolId=pool_id, Username=employee.email)
        except cognito.exceptions.UserNotFoundException:
            raise OnboardError(
                f"{employee.employee_id}: no such user; run the onboarding first"
            ) from None
        attrs = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
        if attrs.get("custom:tenant_id") != tenant_id:
            raise OnboardError(f"{employee.employee_id}: user belongs to another tenant; refusing")
        emails.append(employee.email)
    for email in emails:
        cognito.admin_set_user_password(
            UserPoolId=pool_id, Username=email, Password=password, Permanent=True
        )
    print(f"{tenant_id}: demo password set for {len(emails)} users")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts.onboard", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="upload a bundle and run the onboarding workflow")
    run.add_argument("tenant")
    run.add_argument("--bucket", required=True)
    run.add_argument("--state-machine", required=True)
    pw = commands.add_parser("demo-passwords", help="set the demo password for a tenant")
    pw.add_argument("tenant")
    pw.add_argument("--user-pool-id", required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "run":
            return run_onboarding(
                args.tenant,
                args.bucket,
                args.state_machine,
                boto3.client("s3"),
                boto3.client("stepfunctions"),
            )
        password = os.environ.get(PASSWORD_ENV, "")
        if not password:
            raise OnboardError(f"set {PASSWORD_ENV} (for example in .env.demo)")
        return set_demo_passwords(
            boto3.client("cognito-idp"), args.user_pool_id, args.tenant, password
        )
    except (OnboardError, SeedError) as exc:
        print(f"onboard: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
