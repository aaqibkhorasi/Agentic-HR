"""Ask the deployed agent a question as a seeded demo user.

    python -m agent.chat sofia.marquez@acme.example "How much vacation can I carry over?"

Signs in with Cognito (password from AGENTIC_HR_DEMO_PASSWORD) and calls the
AgentCore Runtime endpoint with the access token. Pass --session to continue
a conversation. Never prints the token or the password.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from typing import Any

PASSWORD_ENV = "AGENTIC_HR_DEMO_PASSWORD"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"


def runtime_url(runtime_arn: str) -> str:
    region = runtime_arn.split(":")[3]
    escaped = urllib.parse.quote(runtime_arn, safe="")
    return (
        f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{escaped}"
        "/invocations?qualifier=DEFAULT"
    )


def new_session_id() -> str:
    return f"chat-{uuid.uuid4().hex}"  # the runtime needs at least 33 characters


def sign_in(pool_id: str, client_id: str, email: str, password: str) -> str:
    from pycognito import Cognito

    region = pool_id.split("_", 1)[0]
    session = Cognito(pool_id, client_id, username=email, user_pool_region=region)
    session.authenticate(password=password)
    token: str = session.access_token
    return token


def ask(runtime_arn: str, token: str, session_id: str, prompt: str) -> dict[str, Any]:
    request = urllib.request.Request(
        runtime_url(runtime_arn),
        data=json.dumps({"prompt": prompt}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            SESSION_HEADER: session_id,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            body: dict[str, Any] = json.loads(response.read())
            return body
    except urllib.error.HTTPError as exc:
        return {"error": f"HTTP {exc.code}"}


def main(
    argv: Sequence[str] | None = None,
    *,
    sign_in_fn: Callable[[str, str, str, str], str] = sign_in,
    ask_fn: Callable[[str, str, str, str], dict[str, Any]] = ask,
) -> int:
    parser = argparse.ArgumentParser(prog="agent.chat", description="Ask the HR agent.")
    parser.add_argument("email")
    parser.add_argument("prompt")
    parser.add_argument("--session", help="continue a conversation (session id)")
    parser.add_argument("--runtime-arn", default=os.environ.get("AGENTIC_HR_RUNTIME_ARN"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--client-id", default=os.environ.get("AGENTIC_HR_CLIENT_ID"))
    args = parser.parse_args(argv)
    for name in ("runtime_arn", "user_pool_id", "client_id"):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required")
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        print(f"chat: set {PASSWORD_ENV}", file=sys.stderr)
        return 2

    token = sign_in_fn(args.user_pool_id, args.client_id, args.email, password)
    session_id = args.session or new_session_id()
    result = ask_fn(args.runtime_arn, token, session_id, args.prompt)
    print(result.get("answer") or f"error: {result.get('error', 'no answer')}")
    print(f"(session {session_id})", file=sys.stderr)
    return 0 if "answer" in result else 1


if __name__ == "__main__":
    sys.exit(main())
