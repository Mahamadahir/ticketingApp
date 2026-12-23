"""Link another account takes a message key from the URL, never text (#575). What a message names, the address typed or
the account refused, comes from the person's own session and the database."""

import ast
import html
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import select

from app import linked_identities as links
from app.models import LinkCode, LinkedIdentity, User, UserRole
from app.routers import link_account
from app.teams import Unsendable
from tests.conftest import login_as
from tests.test_linked_identities import OID_A, OID_B, captured, code_in, mk, sso_for_linking  # noqa: F401 (fixture)

APP = Path(__file__).resolve().parent.parent / "app"
PAGE = "/settings/link-account"
BOX = re.compile(r'<p class="error" role="alert">(.*?)</p>', re.S)

# Written out rather than read from the modules, so a changed or dropped sentence fails here.
BY_CODE = "That address cannot be linked with an emailed code. Try signing in with that account instead, or ask an administrator."
FIXED = {
    "sso-not-set-up": "Microsoft sign-in is not set up here, so use an emailed code instead.",
    "sso-cancelled": "Linking was cancelled.",
    "sso-not-finished": "Microsoft sign-in did not finish. Try again, or contact IT if it keeps happening.",
    "sso-someone-else": "That sign-in was started by someone else. Start again.",
    "sso-not-completed": "Microsoft sign-in did not complete. Try again.",
    "sso-no-identity": "Microsoft sign-in did not return an address and an object id. Ask an administrator.",
    "accounts-missing": "Both addresses must belong to existing accounts (an account exists once its person has signed in).",
    "same-account": "That is the same account.",
    "break-glass": "A break-glass account is never linked.",
    "already-waiting": "That identity is already linked, or a request for it is waiting.",
    "not-waiting": "That request is no longer waiting.",
    "main-cannot": "The main account can no longer take a link (it is inactive or itself linked).",
    "linked-elsewhere": "That identity is already linked elsewhere.",
    "not-in-force": "That link is not in force.",
    "super-admin-only": "Only a super admin can unlink this one.",
    "refused": "That link could not be changed.",
    "not-an-address": "That is not an email address.",
    "shared-mailbox": "That is the shared support mailbox, not a person.",
    "never-follow": "That address is on the never-follow list (a shared mailbox or distribution list), so it cannot be linked.",
    "placeholder-address": "That is not a real address.",
    "cannot-by-code": BY_CODE,
    "address-taken": "That address is already linked to an account, or a request to link it is waiting.",
    "no-linked-address": "This account cannot take a linked address.",
    "unknown-method": "Unknown way of proving the address.",
    "already-yours": "That is already one of your addresses.",
    "microsoft-linked": "That Microsoft account is already linked.",
    "own-account": "That is already your own account.",
    "account-linked": "That account is already linked into another account.",
    "other-directory-account": "The account with that address belongs to a different Microsoft account. Ask an administrator.",
    "no-account-for-main": "That address has no account of its own, so it cannot be the main account.",
    "too-many-codes": "Too many codes have been asked for lately. Try again in an hour.",
    "too-many-tries-lately": "Too many wrong tries for that address lately. Try again in an hour.",
    "not-sent": "The code could not be sent. Try again later.",
    "no-code": "There is no code waiting for that address. Ask for a new one.",
    "code-expired": "That code has expired. Ask for a new one.",
    "too-many-tries": "Too many wrong tries for that address. Try again in an hour.",
    "code-wrong-last": "That code is not right. Try again in an hour.",
}
# These name something the server keeps, so the key alone shows nothing.
FILLED = {
    "already-merged": "{email} is already linked into another account. Unlink it first.",
    "main-inactive": "{email} is inactive, so it cannot be the main account.",
    "not-sent-because": "The code could not be sent: {reason}.",
    "code-wrong": "That code is not right. You have {left} more {tries}.",
}


def boxes(client, **params) -> list[str]:
    response = client.get(PAGE, params=params)
    assert response.status_code == 200
    return [html.unescape(found).strip() for found in BOX.findall(response.text)]


@pytest.fixture
def me(client, db_session):
    user = mk(db_session, "ann@a.example")
    login_as(client, "ann@a.example")
    return user


def send(client, address, **data):
    return client.post(f"{PAGE}/code", data={"address": address, **data}, follow_redirects=False)


def verify(client, address, code):
    return client.post(f"{PAGE}/verify", data={"address": address, "code": code}, follow_redirects=False)


def shown(client, response, key) -> str:
    """The sentence on the page a refusal redirected to, after checking the URL carries only the key."""
    assert response.status_code == 303
    assert re.fullmatch(rf"{PAGE}\?error={key}(&sent=\d+)?", response.headers["location"])
    found = BOX.findall(client.get(response.headers["location"]).text)
    assert len(found) == 1
    return html.unescape(found[0]).strip()


def test_the_listed_keys_are_the_expected_ones():
    assert {**links.LINK_ERRORS, **link_account.PAGE_ERRORS} == {**FIXED, **FILLED}
    assert not set(links.LINK_ERRORS) & set(link_account.PAGE_ERRORS)


@pytest.mark.parametrize("key", FIXED)
def test_each_key_shows_its_sentence(client, me, key):
    assert boxes(client, error=key) == [FIXED[key]]


@pytest.mark.parametrize("key", FILLED)
def test_a_key_that_names_something_shows_nothing_on_its_own(client, db_session, me, key):
    other = mk(db_session, "bob@b.example")
    assert boxes(client, error=key, account=other.id, left=3, tries="tries", reason="Call 0123") == []
    assert "bob@b.example" not in client.get(PAGE, params={"error": key, "account": other.id}).text


@pytest.mark.parametrize("error", ["Call 0123 to unlock", "That is the same account.", "", "no-such-key"])
def test_free_text_and_unknown_keys_show_no_box(client, me, error):
    assert boxes(client, error=error) == []
    assert "Call 0123" not in client.get(PAGE, params={"error": error}).text


def test_an_address_in_the_url_is_never_shown(client, me):
    for params in ({"sent": 1, "address": "call-0123@x.example"}, {"error": "not-an-address", "address": "Call 0123"}):
        text = client.get(PAGE, params=params).text
        assert "0123" not in text and "6-digit code was emailed" not in text


def test_the_address_typed_comes_back_from_the_session(client, me, captured):
    response = send(client, "Not An Address 0123")
    assert shown(client, response, "not-an-address") == FIXED["not-an-address"]
    assert 'value="Not An Address 0123"' in client.get(response.headers["location"]).text
    assert "0123" not in client.get(PAGE).text  # a plain visit starts empty



def test_each_code_page_keeps_its_own_address_and_nobody_elses(client, db_session, me, captured):
    first = send(client, "Bob@B.example").headers["location"]
    second = send(client, "carol@b.example").headers["location"]
    send(client, "not an address")  # a refusal in another tab
    assert "A 6-digit code was emailed to bob@b.example." in client.get(first).text
    assert "A 6-digit code was emailed to carol@b.example." in client.get(second).text

    mk(db_session, "dave@a.example")
    login_as(client, "dave@a.example")
    for url in (first, f"{PAGE}?sent=999999", f"{PAGE}?sent=99999999999"):
        text = client.get(url).text
        assert "bob@b.example" not in text and "6-digit code was emailed" not in text


def test_success_drops_what_was_kept_for_an_earlier_refusal(client, me, captured):
    send(client, "bob@b.example")
    code = code_in(captured)
    old = verify(client, "bob@b.example", "000000" if code != "000000" else "111111").headers["location"]
    assert BOX.findall(client.get(old).text)
    assert verify(client, "bob@b.example", code).headers["location"] == f"{PAGE}?done=applied"
    assert BOX.findall(client.get(old).text) == []


def test_the_address_typed_does_not_come_back_beside_another_message(client, me):
    send(client, "not an address 0123")
    for params in ({"error": "sso-cancelled"}, {"error": "not-in-force"}, {"error": "no-such-key"}):
        assert "0123" not in client.get(PAGE, params=params).text


def test_the_helper_refuses_a_key_the_page_does_not_know():
    with pytest.raises(KeyError):
        link_account.link_account_url("nope")


def test_every_refusal_is_raised_with_a_listed_key():
    """`refused("key")` everywhere, each key listed and each listed key in use; the page's own keys likewise."""
    raised, page = set(), set()
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            strings = [n.value for arg in node.args for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            if name == "refused" and path.name in ("linked_identities.py", "admin.py"):
                assert strings, f"{path.name}:{node.lineno}: the key must be written out"
                raised.update(strings)
            if name == "LinkError" and path.name in ("linked_identities.py", "link_account.py"):
                assert node.lineno in _lines_of(tree, "refused"), f"{path.name}:{node.lineno}: raise it with `refused`"
            if path.name == "link_account.py" and name == "_back":
                for keyword in node.keywords:
                    if keyword.arg == "error":
                        assert isinstance(keyword.value, (ast.Constant, ast.Attribute)), node.lineno
                        if isinstance(keyword.value, ast.Constant):
                            page.add(keyword.value.value)
            if path.name == "auth.py" and name == "link_account_url":
                page.update(s for s in strings if s.startswith("sso-"))
    assert raised == set(links.LINK_ERRORS) - {"refused"}
    assert page == set(link_account.PAGE_ERRORS)


def _lines_of(tree, function: str) -> range:
    node = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function), None)
    return range(node.lineno, node.end_lineno + 1) if node else range(0)


@pytest.mark.parametrize("address, key", [
    ("ann@a.example", "already-yours"),
    ("support@shared.example", "shared-mailbox"),
    ("bg@local.invalid", "placeholder-address"),
    ("agent@b.example", "cannot-by-code"),
])
def test_address_refusals_on_the_code_route(client, db_session, me, captured, monkeypatch, address, key):
    from app.config import settings

    monkeypatch.setattr(settings, "graph_shared_mailbox", "support@shared.example")
    mk(db_session, "agent@b.example", UserRole.AGENT)
    assert shown(client, send(client, address), key) == FIXED[key]
    assert captured == []


def test_the_main_account_needs_an_account(client, me, captured):
    assert shown(client, send(client, "new@b.example", other_is_main="true"), "no-account-for-main") == FIXED["no-account-for-main"]


def test_the_hourly_limit_and_a_missing_or_expired_code(client, db_session, me, captured):
    assert shown(client, verify(client, "bob@b.example", "000000"), "no-code") == FIXED["no-code"]
    for _ in range(3):
        send(client, "bob@b.example")
    row = db_session.exec(select(LinkCode).order_by(LinkCode.id.desc())).first()
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.add(row)
    db_session.commit()
    assert shown(client, verify(client, "bob@b.example", code_in(captured)), "code-expired") == FIXED["code-expired"]
    for _ in range(20):
        response = send(client, "bob@b.example")
        if "error=" in response.headers["location"]:
            break
    assert shown(client, response, "too-many-codes") == FIXED["too-many-codes"]


def test_wrong_codes_say_how_many_tries_are_left(client, me, captured):
    send(client, "bob@b.example")
    wrong = "000000" if code_in(captured) != "000000" else "111111"
    sentences = []
    for _ in range(4):
        sentences.append(shown(client, verify(client, "bob@b.example", wrong), "code-wrong"))
    assert sentences == [f"That code is not right. You have {n} more {word}." for n, word in ((4, "tries"), (3, "tries"), (2, "tries"), (1, "try"))]
    assert shown(client, verify(client, "bob@b.example", wrong), "code-wrong-last") == FIXED["code-wrong-last"]
    assert shown(client, verify(client, "bob@b.example", wrong), "too-many-tries") == FIXED["too-many-tries"]
    assert shown(client, send(client, "bob@b.example"), "too-many-tries-lately") == FIXED["too-many-tries-lately"]


@pytest.mark.parametrize("failure, key, sentence", [
    (Unsendable("Email sending is switched off"), "not-sent-because", "The code could not be sent: Email sending is switched off."),
    (RuntimeError("boom"), "not-sent", "The code could not be sent. Try again later."),
])
def test_a_failed_send(client, me, monkeypatch, failure, key, sentence):
    import app.mail as mail

    def broken(m, send=None):
        raise failure

    monkeypatch.setattr(mail, "send_now", broken)
    assert shown(client, send(client, "bob@b.example"), key) == sentence


def test_a_refusal_that_names_an_account_takes_it_from_the_database_not_the_url(client, db_session, me, captured):
    other = mk(db_session, "bob@b.example")
    third = mk(db_session, "carol@b.example")
    other.is_active = False
    db_session.add(other)
    db_session.commit()
    send(client, "bob@b.example", other_is_main="true")
    response = verify(client, "bob@b.example", code_in(captured))
    assert shown(client, response, "main-inactive") == "bob@b.example is inactive, so it cannot be the main account."
    # An account id added to the URL changes nothing, and another key does not borrow the kept account.
    assert boxes(client, error="main-inactive", account=third.id) == ["bob@b.example is inactive, so it cannot be the main account."]
    assert boxes(client, error="already-merged", account=third.id) == []


def test_every_refusal_of_the_microsoft_route(client, db_session, monkeypatch):
    from app.config import settings

    user = mk(db_session, "ann@a.example", oid=OID_A)
    login_as(client, "ann@a.example")
    monkeypatch.setattr(settings, "sso_client_id", "")
    assert shown(client, client.post(f"{PAGE}/sign-in", follow_redirects=False), "sso-not-set-up") == FIXED["sso-not-set-up"]

    seen = sso_for_linking(monkeypatch)

    def come_back():
        client.post(f"{PAGE}/sign-in", follow_redirects=False)
        return client.get(f"/auth/callback?code=c&state={seen['state']}", follow_redirects=False)

    seen["claims"] = {"preferred_username": "bob@b.example"}
    assert shown(client, come_back(), "sso-no-identity") == FIXED["sso-no-identity"]
    seen["claims"] = {"preferred_username": "ann@a.example", "oid": OID_A}
    assert shown(client, come_back(), "already-yours") == FIXED["already-yours"]
    seen["claims"] = {"preferred_username": "not an address", "oid": OID_B}
    assert shown(client, come_back(), "not-an-address") == FIXED["not-an-address"]

    def no_exchange(code):
        raise RuntimeError("no")

    monkeypatch.setattr(link_account, "acquire_token_by_auth_code", no_exchange)
    assert shown(client, come_back(), "sso-not-completed") == FIXED["sso-not-completed"]

    client.post(f"{PAGE}/sign-in", follow_redirects=False)
    response = client.get(f"/auth/callback?error=consent_required&state={seen['state']}", follow_redirects=False)
    assert shown(client, response, "sso-not-finished") == FIXED["sso-not-finished"]

    # A sign-in state kept for someone else.
    monkeypatch.setattr(link_account, "get_current_user", lambda request, session: User(id=user.id + 1000, email="x@x.example"))
    client.post(f"{PAGE}/sign-in", follow_redirects=False)
    assert shown(client, client.get(f"/auth/callback?code=c&state={seen['state']}", follow_redirects=False), "sso-someone-else") == FIXED["sso-someone-else"]


def test_unlink_and_withdraw_refusals_carry_their_keys(client, db_session, me):
    link = LinkedIdentity(main_user_id=me.id, email="old@b.example", method="email_code", status="unlinked")
    db_session.add(link)
    db_session.commit()
    for action, key in (("unlink", "not-in-force"), ("cancel", "not-waiting")):
        response = client.post(f"{PAGE}/{link.id}/{action}", follow_redirects=False)
        assert shown(client, response, key) == FIXED[key]
