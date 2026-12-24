"""Guard for the whole app (#575): no page shows text taken from a query parameter as a message of its own.

Two checks. Every GET route's text query parameters are listed below, so a new one is looked at. And every GET route is
opened with a sentence in them, and in the usual message names, which must not appear in the text of the page. A redirect
carries a key and the page picks the sentence (app/signin_messages.py, app/routers/link_account.py).

Not covered: the answer to a POST, anything a page only draws when other data or a valid companion value is present, and
text a script reads from the address."""

import html
import re
from pathlib import Path

from fastapi.routing import APIRoute, iter_route_contexts

from app.main import app
from app.models import UserRole
from app.reports import REPORTS
from tests.conftest import login_as
from tests.test_linked_identities import mk, ticket_for

APP = Path(__file__).resolve().parent.parent / "app"
MARKER = "Zqx call 0123"  # short enough for every length limit
MESSAGE_NAMES = ("error", "message", "msg", "notice", "warning", "done", "saved", "info", "success", "flash")
ALWAYS = {"sent": "1", "number": "1"}  # companions that open more of a page

# Every text query parameter of a GET route. Before adding one here: it must be a key, a filter or an id, never words
# the page prints as a message.
TEXT_PARAMETERS = {
    "/auth/login": {"done", "error"},
    "/auth/callback": {"code", "error", "error_subcode", "state"},
    "/auth/break-glass": {"error"},
    "/tickets": {"assignee", "dir", "q", "requester", "sort", "sorted_by", "source", "status", "team_id", "view"},
    "/tickets/activity": {"before", "kind", "person", "tab", "team_id"},
    "/tickets/activity/latest": {"kind", "tab"},
    "/tickets/triage-subrequests": {"request_type_id", "ticket_type"},
    "/tickets/triage-dates": {"category_id", "due_on", "due_reason", "request_type_id", "required_by", "ticket_type"},
    "/tickets/{number}/mentions": {"q"},
    "/tickets/{number}/people": {"q"},
    "/tickets/{number}": {"action", "edit", "merged"},
    "/tickets/{number}/canned": {"body", "canned_id"},
    "/portal": {"tab"},
    "/portal/new": {"again", "request_type_id"},
    "/portal/questions": {"request_type_id"},
    "/portal/people": {"q"},
    "/portal/approvals": {"decision", "done"},
    "/settings/link-account": {"done", "error"},
    "/admin/users": {"account", "dir", "inactive", "link_error", "new", "q", "role", "sort", "status", "tab", "team", "user"},
    "/admin/users/{user_id}": {"done"},
    "/admin/links/preview": {"main_email", "other_email"},
    "/admin/teams": {"new", "team"},
    "/admin/feedback": {"agent", "dir", "rating", "sort"},
    "/admin/audit-log": {"actor", "dir", "entity_type", "sort", "subject_user_id"},
    "/admin/categories": {"category", "new"},
    "/admin/canned": {"new", "response"},
    "/admin/approval-groups": {"group", "new"},
    "/admin/request-types": {"icon", "icon_error", "new", "type"},
    "/admin/settings": {"group", "q", "saved"},
    "/admin/settings/reset": {"group"},
    "/admin/activity-log": {"actor", "date_from", "date_to", "dir", "event_type", "sort"},
    "/admin/scheduled-jobs": {"done", "job"},
    "/admin/job-runs": {"date_from", "date_to", "job", "outcome"},
    "/admin/outage": {"done", "passwords", "sessions"},
    "/my-feedback": {"rating"},
    "/merge": {"add_followers", "followers_set", "into"},
    "/tickets/{number}/merge-into": {"into"},
    "/people/search": {"mode", "q"},
}

# Pages that quote what the person typed into their own search or number box, inside a sentence of their own.
ECHOES = {
    ("/tickets", "q"),  # "... tickets you can open match "<q>""
    ("/admin/settings", "q"),  # "Settings matching "<q>""
    ("/merge", "into"),  # ""<into>" is not a ticket number" (at most 20 characters)
    ("/tickets/{number}/merge-into", "into"),  # the same sentence in the Merge into card
}


def _parameters(dependant):
    yield from dependant.query_params
    for child in dependant.dependencies:
        yield from _parameters(child)


def _routes() -> dict[str, set[str]]:
    """path -> the names of its text query parameters, for every GET route."""
    found = {}
    for route in iter_route_contexts(app.routes):
        if isinstance(route.original_route, APIRoute) and "GET" in route.methods:
            found.setdefault(route.path, set()).update(
                p.alias for p in _parameters(route.dependant) if "str" in str(p.field_info.annotation)
            )
    return found


def _text(page: str) -> str:
    """What a person reads: no tags (so no attribute values either), scripts or styles."""
    page = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", " ", page))


def test_every_text_query_parameter_is_listed():
    routes = _routes()
    assert len(routes) > 60, "the route walk found too little to be a check"
    assert {path: names for path, names in routes.items() if names} == TEXT_PARAMETERS


def test_no_page_shows_text_from_the_address(client, db_session):
    mk(db_session, "root@a.example", UserRole.SUPER_ADMIN)
    ticket_for(db_session, "root@a.example")
    login_as(client, "root@a.example")
    values = {
        "{number}": "1", "{user_id}": "1", "{attachment_id}": "1", "{key}": next(iter(REPORTS)), "{name}": "no-job",
        "{page}": "privacy", "{token}": "no-token",
    }
    shown, together, pages = set(), set(), 0
    for path, names in _routes().items():
        url = path
        for placeholder, value in values.items():
            url = url.replace(placeholder, value)
        assert "{" not in url, f"give {path} a value above"

        def marked(marked_names: set[str]) -> bool:
            nonlocal pages
            found = False
            params = {**ALWAYS, **{name: MARKER for name in marked_names}}
            for headers in ({}, {"HX-Request": "true"}):
                response = client.get(url, params=params, headers=headers, follow_redirects=False)
                assert response.status_code < 500, f"{url} {params}"
                if "text/html" in response.headers.get("content-type", ""):
                    pages += 1
                    found = found or MARKER.lower() in _text(response.text).lower()
            return found

        # The usual message names, declared or not (a page may read the address itself).
        assert not marked(set(MESSAGE_NAMES) - names), f"{path} shows one of {MESSAGE_NAMES} from the address"
        shown.update((path, name) for name in names if marked({name}))
        if len(names) > 1 and marked(names):
            together.add(path)
    assert pages > 100, "too few pages were drawn for this to be a check"
    assert shown == set(ECHOES)
    assert together <= {path for path, _ in ECHOES}


def test_query_parameters_are_read_directly_only_where_listed():
    """The check above knows a route's declared parameters; these read the address themselves."""
    python = {p.relative_to(APP).as_posix() for p in APP.rglob("*.py") if "request.query_params" in p.read_text(encoding="utf-8")}
    templates = {p.name for p in APP.rglob("*.html") if "query_params" in p.read_text(encoding="utf-8")}
    assert python == {
        "list_views.py", "routers/admin.py", "routers/msp_mail.py", "routers/notifications.py", "routers/portal.py",
        "routers/reports.py", "routers/tickets.py", "routers/webhooks.py",
    }
    assert templates == {"base.html"}  # the header's own search box
