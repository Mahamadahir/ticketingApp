"""The sign-in and break-glass pages take a message key from the URL, never text (#569, app/signin_messages.py)."""

import ast
import html
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app import sessions, signin_messages as messages
from app.auth import hash_password
from app.models import User, UserRole

APP = Path(__file__).resolve().parent.parent / "app"
PAGES = (messages.LOGIN_PATH, messages.BREAK_GLASS_PATH)

# Written out rather than read from the module, so a changed or dropped sentence fails here.
LOGIN_SENTENCES = {
    "invalid": "Invalid email or password",
    "failed": "Sign-in failed",
    "deactivated": "This account has been deactivated. Ask an administrator if you think that is a mistake.",
    "signed-out": "You have been signed out. Please sign in again.",
    "cancelled": "Sign-in was cancelled.",
    "not-finished": "Microsoft sign-in did not finish. Try again, or contact IT if it keeps happening.",
    "no-oid-claim": "Sign-in did not return an object id. Ask an administrator.",
    "oid-mismatch": "This email address belongs to a different account. Ask an administrator to sort it out.",
    "linked-oid-mismatch": "This email address is linked to another account. Ask an administrator to sort it out.",
    "email-conflict": "Your email address changed, and the new address belongs to another account. Ask an administrator.",
    "oid-in-use": "This directory account is already linked to another user. Ask an administrator.",
}
LINKED = "Your accounts are linked. Sign in again; you now use the main account."
NOTICE = re.compile(r'<p class="(?:signin-notice signin-error|notice-bar notice-ok)"[^>]*>(.*?)</p>', re.S)


def notices(client, path, **params) -> list[str]:
    """The text of every error box and success notice on the page."""
    response = client.get(path, params=params)
    assert response.status_code == 200
    return [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", found)).split()) for found in NOTICE.findall(response.text)]


def test_the_listed_keys_are_the_expected_ones():
    assert messages.LOGIN_ERRORS == LOGIN_SENTENCES
    assert messages.BREAK_GLASS_ERRORS == {"failed": "Sign-in failed"}
    assert messages.LOGIN_NOTICES == {"linked": LINKED}


@pytest.mark.parametrize("key", LOGIN_SENTENCES)
def test_each_key_shows_its_sentence_on_the_sign_in_page(client, key):
    assert notices(client, "/auth/login", error=key) == [f"Could not sign in. {LOGIN_SENTENCES[key]}"]


def test_the_break_glass_key_shows_its_sentence(client):
    assert notices(client, "/auth/break-glass", error="failed") == ["Could not sign in. Sign-in failed"]


def test_the_linked_key_is_a_success_notice_not_an_error(client):
    response = client.get("/auth/login", params={"done": "linked"})
    assert re.search(r'<p class="notice-bar notice-ok" role="status">', response.text)
    assert "Could not sign in" not in response.text and "signin-error" not in response.text
    assert notices(client, "/auth/login", done="linked") == [LINKED]


@pytest.mark.parametrize("path, params", [
    ("/auth/login", {"error": "Call 0123 to unlock your account"}),
    ("/auth/login", {"error": "Invalid email or password"}),  # a listed sentence is still not a key
    ("/auth/login", {"error": "linked"}),  # a success key is not an error key
    ("/auth/login", {"error": ""}),
    ("/auth/login", {"done": "invalid"}),
    ("/auth/login", {"done": "Your accounts are linked."}),
    ("/auth/break-glass", {"error": "Call 0123"}),
    ("/auth/break-glass", {"error": "invalid"}),  # a sign-in page key is not a break-glass key
    ("/auth/break-glass", {"done": "linked"}),
])
def test_free_text_and_unknown_keys_show_no_box(client, path, params):
    assert notices(client, path, **params) == []
    text = client.get(path, params=params).text
    assert "Could not sign in" not in text and "Call 0123" not in text


def test_the_helpers_refuse_a_key_the_page_does_not_know():
    for build in (lambda: messages.login_url("nope"), lambda: messages.login_url(done="nope"), lambda: messages.break_glass_url("invalid")):
        with pytest.raises(KeyError):
            build()


def test_a_sentence_or_reason_that_is_not_listed():
    assert messages.login_error_key(None) == "" and messages.login_error_key("Something else") == ""
    assert messages.login_url(messages.login_error_key(None)) == "/auth/login"
    assert messages.login_error_key(sessions.SIGNED_OUT_MESSAGE) == "signed-out"
    assert messages.sso_refusal_key("something_new") == "not-finished"


def test_a_wrong_password_and_an_unknown_address_get_the_same_answer(client, db_session):
    db_session.add(User(email="local@example.com", display_name="L", role=UserRole.AGENT, password_hash=hash_password("pw-long-enough-1")))
    db_session.commit()
    answers = [
        client.post("/auth/local-login", data={"email": email, "password": "wrong"}, follow_redirects=False)
        for email in ("local@example.com", "nobody@example.com")
    ]
    assert {(a.status_code, a.headers["location"]) for a in answers} == {(303, "/auth/login?error=invalid")}
    assert answers[0].content == answers[1].content


def test_a_failed_emergency_sign_in_gives_the_failed_key(client):
    response = client.post("/auth/emergency-login", data={"upn": "nobody@example.com", "password": "x"}, follow_redirects=False)
    assert response.headers["location"] == "/auth/login?error=failed"


def test_a_failed_break_glass_sign_in_gives_the_failed_key(client):
    response = client.post("/auth/break-glass", data={"username": "nobody", "password": "x", "code": "000000"}, follow_redirects=False)
    assert response.headers["location"] == "/auth/break-glass?error=failed"


def _page_strings(tree):
    """Every string in the module that names one of the two pages, with whether it is being joined to something."""
    joined = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr) or (isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod))):
            joined.update(id(child) for child in ast.walk(node))
        if isinstance(node, ast.Attribute) and node.attr == "format":
            joined.update(id(child) for child in ast.walk(node.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(PAGES):
            yield node.value, id(node) in joined


def test_no_redirect_to_these_pages_is_built_outside_the_helpers():
    """Guard: the only way to add a query to either page is `login_url` / `break_glass_url`, which take listed keys."""
    found = []
    for path in APP.rglob("*.py"):
        if path.name == "signin_messages.py":
            continue
        source = path.read_text(encoding="utf-8")
        assert "LOGIN_PATH" not in source and "BREAK_GLASS_PATH" not in source, path
        for value, joined in _page_strings(ast.parse(source)):
            if value not in PAGES or joined:
                found.append(f"{path.name}: {value}")
    assert found == []
    for path in [*APP.rglob("*.html"), *(APP / "static").glob("*.js")]:
        assert not re.search(r"/auth/(login|break-glass)\?", path.read_text(encoding="utf-8")), path


def test_every_refusal_at_sign_in_has_a_key():
    """The literal reasons app/identity.py refuses with, so a new one cannot quietly fall back to "did not finish"."""
    reasons = set()
    for node in ast.walk(ast.parse((APP / "identity.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("SsoRefused", "_flush_or_refuse"):
            argument = node.args[0 if node.func.id == "SsoRefused" else 1]
            if isinstance(argument, ast.Constant):
                reasons.add(argument.value)
    assert {messages.sso_refusal_key(r) for r in reasons} == set(messages.SSO_REFUSALS)


def test_helper_urls_carry_only_the_key():
    for key in LOGIN_SENTENCES:
        assert parse_qs(urlsplit(messages.login_url(key)).query) == {"error": [key]}


def test_every_message_for_a_refused_session_has_a_key():
    """`NotAuthenticated(...)` carries a sentence; one that is not listed would be dropped from the sign-in page unnoticed."""
    names = set()
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "NotAuthenticated":
                for argument in node.args:
                    names.update(n.attr for n in ast.walk(argument) if isinstance(n, ast.Attribute))
                    assert not any(isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value != "missing" for n in ast.walk(argument)), path
    assert names == {"INACTIVE_MESSAGE", "SIGNED_OUT_MESSAGE"}
    assert all(messages.login_error_key(getattr(sessions, name)) for name in names)
