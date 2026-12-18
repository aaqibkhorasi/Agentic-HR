"""The hosted sign-in path, driven like a browser against the deployed dev stack.

Sofia signs in on the Cognito hosted page (authorization code with PKCE S256, a cookie
jar and the login form's CSRF field), the code is exchanged at /oauth2/token with the
site's Origin (Cognito must answer with CORS for it), and the access token must carry
the identity claims and work on GET /inbox and POST /chat. It creates no requests and
leaves only the audit records every call writes. Needs the applied web and api modules
and AGENTIC_HR_DEMO_PASSWORD.
Never prints or asserts on token or password values.
"""

from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import pytest

pytestmark = pytest.mark.integration

SITE_URL = os.environ.get("AGENTIC_HR_SITE_URL", "").rstrip("/")
PASSWORD = os.environ.get("AGENTIC_HR_DEMO_PASSWORD", "")
EMAIL = "sofia.marquez@acme.example"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        return None


def _claims(access_token: str) -> dict[str, Any]:
    payload = access_token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))  # type: ignore[no-any-return]


def _hosted_sign_in(config: dict[str, str]) -> str:
    """Returns the access token. Failures raise without including any secret."""
    __tracebackhide__ = True
    domain, client_id = config["cognito_domain"], config["client_id"]
    redirect_uri = config["redirect_uri"]

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "openid email profile",
            "state": secrets.token_urlsafe(16),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    login_url = f"https://{domain}/login?{query}"
    with opener.open(login_url, timeout=30) as page:  # noqa: S310
        match = re.search(r'name="_csrf" value="([^"]+)"', page.read().decode())
    assert match, "the hosted login form has no _csrf field"

    form = urllib.parse.urlencode(
        {
            "_csrf": match.group(1),
            "username": EMAIL,
            "password": PASSWORD,
            "signInSubmitButton": "Sign in",
        }
    ).encode()
    try:
        opener.open(urllib.request.Request(login_url, data=form), timeout=30)  # noqa: S310
    except urllib.error.HTTPError as err:
        assert err.code == 302, f"login answered {err.code}"
        location = err.headers.get("Location", "")
    else:
        pytest.fail("login did not redirect")
    redirected_to_site = location.startswith(redirect_uri)  # boolean: keep the URL out of output
    assert redirected_to_site, "login must redirect back to the site"
    code = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)["code"][0]

    request = urllib.request.Request(  # noqa: S310
        f"https://{domain}/oauth2/token",
        data=urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            }
        ).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": SITE_URL},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        assert response.status == 200
        assert response.headers.get("Access-Control-Allow-Origin") == SITE_URL
        return str(json.load(response)["access_token"])


def _call(
    url: str, access_token: str, *, body: dict[str, str] | None = None, timeout: int = 30
) -> tuple[int, dict[str, Any]]:
    __tracebackhide__ = True
    headers = {"Authorization": f"Bearer {access_token}", "Origin": SITE_URL}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
        headers[SESSION_HEADER] = "web-check-" + secrets.token_hex(16)
    request = urllib.request.Request(url, data=data, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, json.load(response)
    except urllib.error.HTTPError as err:
        return err.code, {}


def test_hosted_sign_in_token_has_identity_claims_and_works_on_the_api() -> None:
    if not (SITE_URL and PASSWORD):
        pytest.skip("needs AGENTIC_HR_SITE_URL and AGENTIC_HR_DEMO_PASSWORD")
    with urllib.request.urlopen(f"{SITE_URL}/config.json", timeout=30) as response:  # noqa: S310
        config = json.load(response)
    api = config["api_url"].rstrip("/")

    access_token = _hosted_sign_in(config)

    claims = _claims(access_token)
    assert claims.get("token_use") == "access"
    assert claims.get("tenant_id") == "acme"
    assert claims.get("employee_id") == "e004"
    assert claims.get("role") == "manager"

    status, inbox = _call(f"{api}/inbox", access_token)
    assert status == 200, status
    assert isinstance(inbox.get("requests", []), list)

    status, chat = _call(
        f"{api}/chat",
        access_token,
        body={"prompt": "How many vacation hours do I have?"},
        timeout=90,
    )
    assert status == 200, status
    assert chat.get("answer"), "the chat route returned no answer"
