"""The static web app: strict-CSP friendly files and the PKCE helpers."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web"
PAGES = sorted(WEB.glob("*.html"))
SCRIPTS = sorted(WEB.glob("*.js"))


def test_pages_exist() -> None:
    assert {p.name for p in PAGES} == {"index.html", "inbox.html", "admin.html"}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_is_csp_clean(page: Path) -> None:
    html = page.read_text()
    for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html, re.S):
        attrs = match.group(1)
        src = re.search(r'src="([^"]+)"', attrs)
        assert src and not re.match(r"[a-z]+:|//", src.group(1)), "same-origin src only"
        assert not match.group(2).strip(), "no inline script body"
    assert not re.search(r"\son[a-z]+\s*=", html, re.I), "no event handler attributes"
    assert not re.search(r"\sstyle\s*=", html, re.I), "no inline style"
    assert "<style" not in html
    assert not re.search(r'(?:href|src)="(?:https?:)?//', html), "no external resources"


def test_config_example_has_the_expected_keys() -> None:
    config = json.loads((WEB / "config.example.json").read_text())
    assert set(config) == {"api_url", "cognito_domain", "client_id", "redirect_uri", "logout_uri"}
    assert all("example" in v for v in config.values())


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_scripts_hardcode_no_hosts_and_use_session_storage(script: Path) -> None:
    code = script.read_text()
    assert "localStorage" not in code
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert banned not in code, banned
    assert "new Function" not in code
    for url in re.findall(r"https?://[^\s\"'`]+", code):
        assert url.startswith("https://${config.cognito_domain}"), url
    assert not re.search(r"amazonaws|cloudfront|amazoncognito", code)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_pkce_helpers_with_node() -> None:
    result = subprocess.run(
        ["node", "--test", str(ROOT / "tests" / "web" / "pkce.test.mjs")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_inbox_renders_hours_without_dividing() -> None:
    code = (WEB / "inbox.js").read_text() + (WEB / "format.js").read_text()
    assert "/ 100" not in code and "/100" not in code
    assert "req.hours" in code


def test_tokens_use_session_storage() -> None:
    assert "sessionStorage" in (WEB / "app.js").read_text()


def test_sign_in_error_text_comes_from_fixed_messages_only() -> None:
    code = (WEB / "app.js").read_text()
    assert "error_description" not in code
    assert "SIGN_IN_ERRORS[params.get" in code


def test_inbox_keeps_the_decision_text_and_shows_the_server_message() -> None:
    code = (WEB / "inbox.js").read_text()
    assert "load(config, MESSAGES[result.status] ?? result.message)" in code
    assert "body.message" in code and "note" in code


def test_chat_confirms_through_the_api_and_shows_hours() -> None:
    code = (WEB / "chat.js").read_text()
    assert "pending_action" in code
    assert "/actions/${encodeURIComponent(pending.action_id)}/confirm" in code
    assert "button.disabled = true" in code  # one click, one use
    assert "value / 100" in code  # stored hundredths are shown as hours
    assert '"Confirmed."' in code


def test_chat_reports_a_failed_reply_after_a_good_confirm() -> None:
    code = (WEB / "chat.js").read_text()
    assert "Confirmed, but the reply failed" in code


def test_admin_page_files_exist_and_use_text_content_only() -> None:
    assert (WEB / "admin.html").is_file() and (WEB / "admin.js").is_file()
    code = (WEB / "admin.js").read_text()
    assert "textContent" in code
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function"):
        assert banned not in code, banned
    assert '<script type="module" src="admin.js"></script>' in (WEB / "admin.html").read_text()


def test_admin_page_calls_the_admin_api_and_keeps_its_key_across_retries() -> None:
    code = (WEB / "admin.js").read_text()
    for route in ("/admin/employees", "/admin/tickets", "/admin/sessions", "/admin/policy"):
        assert route in code, route
    assert "/adjust" in code
    # One key per unchanged request: made when the values change, dropped after a success,
    # never made inline in the request body.
    assert code.count("crypto.randomUUID()") == 1
    assert "idempotency_key: crypto.randomUUID()" not in code
    assert "idempotency_key: retry.forValues(values)" in code
    assert "idempotency_key: retry.forValues(text.value)" in code
    assert code.count("retry.done()") == 2
    assert "?execution=" in code and "watching = body.execution_name" in code
    assert "This page is for HR." in code


def test_admin_employees_tab_is_a_searchable_table_with_expandable_rows() -> None:
    code = (WEB / "admin.js").read_text()
    # One row per employee, leave types as columns, search by name, id or department.
    assert 'el("table", null, "employees")' in code
    assert "...leaveHeads" in code and "LEAVE_TYPES.map" in code
    assert 'addEventListener("input", draw)' in code
    assert "emp.name" in code and "emp.employee_id" in code and "emp.department" in code
    # Clicking a row opens a detail row with the full balances and the adjust form.
    assert 'el("tr", null, "detail")' in code and "td.colSpan = columns" in code
    assert "aria-expanded" in code
    assert code.count("adjustForm(config") == 2  # the definition call site and the detail row
    # The adjust behaviour is kept.
    for kept in ("submit.disabled = true", "retry.forValues(values)", "must be 10 to 300"):
        assert kept in code, kept
    assert "body.message" in code  # the server's SELF_ADJUST message is shown as sent
    css = (WEB / "style.css").read_text()
    assert ".employees" in css and "tr.detail" in css


def test_admin_link_is_shown_to_hr_only_in_the_inbox_header() -> None:
    assert 'id="nav-admin"' in (WEB / "inbox.html").read_text()
    assert 'role !== "hr"' in (WEB / "app.js").read_text()


def test_every_page_links_the_stylesheet_and_has_the_shared_header() -> None:
    headers = []
    for page in PAGES:
        html = page.read_text()
        assert '<link rel="stylesheet" href="style.css">' in html, page.name
        match = re.search(r'<header class="site-header">.*?</header>', html, re.S)
        assert match, page.name
        header = match.group(0)
        needles = ('class="brand">HR agent<', 'id="nav-inbox"', 'id="nav-admin"')
        for needle in (*needles, 'id="whoami"', 'id="sign-out"'):
            assert needle in header, (page.name, needle)
        assert header.count('aria-current="page"') == 1, page.name
        # Same header apart from which link is the current page.
        headers.append(re.sub(r' aria-current="page"', "", header))
    assert len(set(headers)) == 1


def test_header_shows_the_signed_in_user_and_role_links_from_app_js() -> None:
    code = (WEB / "app.js").read_text()
    assert 'getElementById("whoami")' in code and "whoami.textContent" in code
    assert 'role === "manager" || role === "hr"' in code


def test_chat_shows_progress_and_replaces_it_with_the_answer_or_an_error() -> None:
    code = (WEB / "chat.js").read_text()
    assert "HR agent is working" in code
    assert "Still working" in code and "SLOW_AFTER_S = 30" in code
    assert "setInterval" in code and "clearInterval" in code
    assert "input.disabled" in code and "send.disabled" in code
    assert "Sorry, the request failed" in code  # network error shown in the chat
    assert "response.ok" in code  # non-2xx shown in the chat
    assert 'event.key === "Enter" && !event.shiftKey' in code
    html = (WEB / "index.html").read_text()
    assert "<textarea" in html
    assert html.count('class="example"') == 3


def test_chat_tries_a_502_again_up_to_three_times_and_keeps_the_working_bubble() -> None:
    code = (WEB / "chat.js").read_text()
    assert "BAD_GATEWAY_TRIES = 3" in code and "BAD_GATEWAY_WAIT_MS = 3000" in code
    assert "response.status !== 502" in code  # only 502: 503 and 504 may have run the turn
    assert "status >= 5" not in code and "response.status === 50" not in code
    start = code.index("async function ask(")
    loop = code[start : code.index("wait.stop();", start)]
    assert "for (let attempt = 1; attempt <= BAD_GATEWAY_TRIES" in loop
    assert "setTimeout(resolve, BAD_GATEWAY_WAIT_MS)" in loop
    assert loop.index("working()") < loop.index("setTimeout")  # the bubble stays while waiting
    assert "wait.stop()" not in loop  # stopped only after the last try


def test_chat_renders_sources_as_chips_and_markers_with_text_only() -> None:
    code = (WEB / "chat.js").read_text()
    assert "body.sources" in code and "validSources" in code
    assert '"Sources"' in code and "aria-expanded" in code
    assert "\\u00a7" in code  # the section sign in the citation pattern
    assert "createTextNode" in code and "textContent" in code
    assert "innerHTML" not in code


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_no_html_is_built_from_strings(script: Path) -> None:
    code = script.read_text()
    assert not re.search(r"\.(?:inner|outer)HTML\s*[+]?=", code)
    assert "DOMParser" not in code and "createContextualFragment" not in code


def test_stylesheet_has_focus_loading_responsive_and_dark_rules() -> None:
    css = (WEB / "style.css").read_text()
    assert ":focus-visible" in css and "button.loading" in css and "button:disabled" in css
    assert "@media (max-width" in css and "prefers-color-scheme: dark" in css


def test_inbox_and_admin_buttons_show_a_loading_state() -> None:
    assert '"loading"' in (WEB / "inbox.js").read_text()
    assert 'classList.add("loading")' in (WEB / "admin.js").read_text()


def test_only_known_file_types_are_published() -> None:
    kinds = {p.suffix for p in WEB.iterdir() if p.is_file() and not p.name.startswith(".")}
    assert kinds <= {".html", ".js", ".css", ".json"}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_page_has_an_inline_icon(page: Path) -> None:
    # Without one the browser asks for /favicon.ico, which the bucket does not hold (403).
    assert '<link rel="icon" href="data:image/svg+xml,' in page.read_text()


def test_header_shows_the_email_from_the_id_token_only() -> None:
    app = (WEB / "app.js").read_text()
    assert "decodePayload(tokens.id_token).email" in app
    assert "sessionStorage.setItem(KEYS.email, email)" in app
    # The id token itself is never stored.
    assert "tokens.id_token)" in app and "setItem(KEYS.access, tokens.id_token" not in app
    assert 'payload["cognito:username"]' not in app


def test_a_self_adjust_refusal_is_shown_next_to_the_form_not_as_not_hr() -> None:
    admin = (WEB / "admin.js").read_text()
    # The server answers 403 SELF_ADJUST when HR adjusts their own balance; that is not "not HR".
    assert 'response.status === 403 && body.status !== "SELF_ADJUST"' in admin
    assert "note.textContent = body.message" in admin
