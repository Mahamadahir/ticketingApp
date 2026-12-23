"""The messages of the sign-in and break-glass pages (#569), the pattern of app/job_errors.py: a redirect carries a short
key (`?error=` or `?done=`), never text, and the page picks the sentence here. A key a page does not know shows nothing.

Build a redirect to either page only with `login_url` or `break_glass_url`; tests/test_signin_messages.py keeps it so.
"""

from urllib.parse import urlencode

from app.sessions import INACTIVE_MESSAGE, SIGNED_OUT_MESSAGE

LOGIN_PATH = "/auth/login"
BREAK_GLASS_PATH = "/auth/break-glass"

SSO_NOT_FINISHED = "Microsoft sign-in did not finish. Try again, or contact IT if it keeps happening."

# A Microsoft sign-in refused by app/identity.py: the key is `SsoRefused.reason` with hyphens.
SSO_REFUSALS = {
    "no-oid-claim": "Sign-in did not return an object id. Ask an administrator.",
    "oid-mismatch": "This email address belongs to a different account. Ask an administrator to sort it out.",
    "linked-oid-mismatch": "This email address is linked to another account. Ask an administrator to sort it out.",
    "email-conflict": "Your email address changed, and the new address belongs to another account. Ask an administrator.",
    "oid-in-use": "This directory account is already linked to another user. Ask an administrator.",
}

LOGIN_ERRORS = {
    "invalid": "Invalid email or password",
    "failed": "Sign-in failed",
    "deactivated": INACTIVE_MESSAGE,
    "signed-out": SIGNED_OUT_MESSAGE,
    "cancelled": "Sign-in was cancelled.",
    "not-finished": SSO_NOT_FINISHED,
    **SSO_REFUSALS,
}

# Successes on the sign-in page: shown as a notice, not as "Could not sign in."
LOGIN_NOTICES = {"linked": "Your accounts are linked. Sign in again; you now use the main account."}

BREAK_GLASS_ERRORS = {"failed": "Sign-in failed"}


def login_url(error: str = "", done: str = "") -> str:
    """The sign-in page with a message key. A key that is not listed is a mistake in the caller, so it raises KeyError."""
    query = {}
    if error:
        LOGIN_ERRORS[error]
        query["error"] = error
    if done:
        LOGIN_NOTICES[done]
        query["done"] = done
    return f"{LOGIN_PATH}?{urlencode(query)}" if query else LOGIN_PATH


def break_glass_url(error: str) -> str:
    BREAK_GLASS_ERRORS[error]
    return f"{BREAK_GLASS_PATH}?{urlencode({'error': error})}"


def login_error_key(sentence: str | None) -> str:
    """The key whose sentence this is (for `NotAuthenticated.message`), or "" for no sentence or one we do not list."""
    return next((key for key, listed in LOGIN_ERRORS.items() if listed == sentence), "")


def sso_refusal_key(reason: str) -> str:
    key = reason.replace("_", "-")
    return key if key in SSO_REFUSALS else "not-finished"
