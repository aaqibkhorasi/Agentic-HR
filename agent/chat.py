"""Ask the deployed agent a question as a seeded demo user.

    python -m agent.chat sofia.marquez@acme.example "How much vacation can I carry over?"

Signs in with Cognito (password from AGENTIC_HR_DEMO_PASSWORD) and posts the
question with the access token to the chat API (--api-url), or straight to the
AgentCore Runtime (--runtime-arn) when no API URL is given. Both take the same
request: the runtime's session header passes through API Gateway unchanged.
Pass --session to continue a conversation. When the agent has prepared an
action (a booking, a cancellation, a decision or an HR ticket) the action is
printed and you are asked to confirm it; --yes confirms without asking. A yes
calls the API's confirm route with the same token, then sends "Confirmed." in
the same session. Never prints the token or the password.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from typing import Any

MAX_AUTO_CONFIRMS = 2  # with --yes: confirm at most twice, then stop
MAX_ROUNDS = 5  # interactive: a new action id each time, never more than this
BAD_GATEWAY_TRIES = 3  # a 502 is the runtime endpoint refusing the call before any code ran
BAD_GATEWAY_WAIT = 3  # seconds between those tries
PASSWORD_ENV = "AGENTIC_HR_DEMO_PASSWORD"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"


def runtime_url(runtime_arn: str) -> str:
    region = runtime_arn.split(":")[3]
    escaped = urllib.parse.quote(runtime_arn, safe="")
    return (
        f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{escaped}"
        "/invocations?qualifier=DEFAULT"
    )


def endpoint(api_url: str | None, runtime_arn: str | None) -> str:
    """The chat API when there is one, else the runtime directly."""
    if api_url:
        return api_url
    if runtime_arn:
        return runtime_url(runtime_arn)
    raise ValueError("need an api url or runtime arn")


def new_session_id() -> str:
    return f"chat-{uuid.uuid4().hex}"  # the runtime needs at least 33 characters


def sign_in(pool_id: str, client_id: str, email: str, password: str) -> str:
    from pycognito import Cognito

    region = pool_id.split("_", 1)[0]
    session = Cognito(pool_id, client_id, username=email, user_pool_region=region)
    session.authenticate(password=password)
    token: str = session.access_token
    return token


def ask(url: str, token: str, session_id: str, prompt: str) -> dict[str, Any]:
    """Posts one prompt. A 502 (seen right after a runtime update) is tried again, up to 3 times."""
    for attempt in range(1, BAD_GATEWAY_TRIES + 1):
        request = urllib.request.Request(
            url,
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
            if exc.code != 502 or attempt == BAD_GATEWAY_TRIES:
                return {"error": f"HTTP {exc.code}"}
            time.sleep(BAD_GATEWAY_WAIT)
    return {"error": "HTTP 502"}  # not reached


def confirm_action(api_url: str, token: str, action_id: str) -> int:
    """Press Confirm: POST the action id to the API's confirm route; return the HTTP status."""
    base = api_url.rstrip("/").removesuffix("/chat")
    request = urllib.request.Request(
        f"{base}/actions/{urllib.parse.quote(action_id, safe='')}/confirm",
        data=b"{}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status: int = response.status
            return status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0  # no response at all; reported by the caller without a traceback


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def plain(value: Any) -> str:
    """Text for the terminal: control characters (including ESC) are replaced by a space."""
    return CONTROL.sub(" ", str(value))


def describe_action(pending: dict[str, Any]) -> str:
    """The prepared action as lines for a person: hours shown as hours (stored x 100)."""
    lines = [f"Action: {plain(pending.get('tool', 'action')).replace('_', ' ')}"]
    action = pending.get("action")
    for key, value in (action if isinstance(action, dict) else {}).items():
        if key == "hours" and isinstance(value, int) and not isinstance(value, bool):
            value = f"{value / 100:g}"
        lines.append(f"  {plain(key).replace('_', ' ')}: {plain(value)}")
    return "\n".join(lines)


def _ask_yes(input_fn: Callable[[str], str]) -> bool:
    """True only for an explicit yes; no input (for example no terminal) counts as no."""
    try:
        answer = input_fn("Confirm? [y/N] ")
    except EOFError:
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def confirm_pending(
    result: dict[str, Any],
    *,
    api_url: str | None,
    token: str,
    session_id: str,
    auto_yes: bool,
    ask_fn: Callable[[str, str, str, str], dict[str, Any]],
    ask_url: str,
    confirm_fn: Callable[[str, str, str], int],
    input_fn: Callable[[str], str],
) -> dict[str, Any] | None:
    """Show a pending action, confirm it on a yes, and return the reply to "Confirmed."

    Prints each reply. Returns the last reply to "Confirmed.", or None if nothing was confirmed.
    A reply that carries a new pending action is shown and asked about again.
    """
    last: dict[str, Any] | None = None
    seen: set[str] = set()
    limit = MAX_AUTO_CONFIRMS if auto_yes else MAX_ROUNDS
    while isinstance(pending := result.get("pending_action"), dict):
        action_id = str(pending.get("action_id"))
        print(describe_action(pending))
        if not api_url:
            print("Cannot confirm without --api-url; the action was not carried out.")
            return last
        if action_id in seen or len(seen) >= limit:
            print("The action still needs confirmation; stopping. Ask again to start over.")
            return last
        seen.add(action_id)
        if not auto_yes and _ask_yes(input_fn) is False:
            print("Not confirmed; nothing was done.")
            return last
        status = confirm_fn(api_url, token, action_id)
        if status == 404:
            print("That action expired or was already used. Ask again to start over.")
            return last
        if status != 200:
            detail = f"HTTP {status}" if status else "no response"
            print(f"Could not confirm ({detail}).")
            return last
        result = last = ask_fn(ask_url, token, session_id, "Confirmed.")
        print(result.get("answer") or f"error: {result.get('error', 'no answer')}")
    return last


def print_sources(result: dict[str, Any]) -> None:
    """Print the cited policy sections the reply carries, one per line."""
    sources = result.get("sources") or []
    for number, source in enumerate(sources, start=1):
        print(f"  [{number}] §{source.get('section', '')} {source.get('title', '')}")


def main(
    argv: Sequence[str] | None = None,
    *,
    sign_in_fn: Callable[[str, str, str, str], str] = sign_in,
    ask_fn: Callable[[str, str, str, str], dict[str, Any]] = ask,
    confirm_fn: Callable[[str, str, str], int] = confirm_action,
    input_fn: Callable[[str], str] = input,
) -> int:
    parser = argparse.ArgumentParser(prog="agent.chat", description="Ask the HR agent.")
    parser.add_argument("email")
    parser.add_argument("prompt", nargs="?", default="")
    parser.add_argument(
        "--warm",
        action="store_true",
        help="send an empty prompt (no model call) to check the endpoint serves after a deploy",
    )
    parser.add_argument("--session", help="continue a conversation (session id)")
    parser.add_argument(
        "--yes", action="store_true", help="confirm prepared actions without asking"
    )
    parser.add_argument("--api-url", default=os.environ.get("AGENTIC_HR_API_URL"))
    parser.add_argument("--runtime-arn", default=os.environ.get("AGENTIC_HR_RUNTIME_ARN"))
    parser.add_argument("--user-pool-id", default=os.environ.get("AGENTIC_HR_USER_POOL_ID"))
    parser.add_argument("--client-id", default=os.environ.get("AGENTIC_HR_CLIENT_ID"))
    args = parser.parse_args(argv)
    for name in ("user_pool_id", "client_id"):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required")
    if not (args.api_url or args.runtime_arn):
        parser.error("--api-url or --runtime-arn is required")
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        print(f"chat: set {PASSWORD_ENV}", file=sys.stderr)
        return 2

    if not args.warm and not args.prompt:
        parser.error("a prompt is required")
    token = sign_in_fn(args.user_pool_id, args.client_id, args.email, password)
    session_id = args.session or new_session_id()
    url = endpoint(args.api_url, args.runtime_arn)
    if args.warm:
        # The agent rejects an empty prompt before it reads anything else, so this costs no tokens.
        reply = ask_fn(url, token, session_id, "")
        ready = not str(reply.get("error", "")).startswith("HTTP ")
        print("ready" if ready else f"not ready: {reply.get('error')}")
        return 0 if ready else 1
    result = ask_fn(url, token, session_id, args.prompt)
    print(result.get("answer") or f"error: {result.get('error', 'no answer')}")
    print_sources(result)
    if "answer" in result:
        followup = confirm_pending(
            result,
            api_url=args.api_url,
            token=token,
            session_id=session_id,
            auto_yes=args.yes,
            ask_fn=ask_fn,
            ask_url=url,
            confirm_fn=confirm_fn,
            input_fn=input_fn,
        )
        if followup is not None and "answer" not in followup:
            return 1
    print(f"(session {session_id})", file=sys.stderr)
    return 0 if "answer" in result else 1


if __name__ == "__main__":
    sys.exit(main())
