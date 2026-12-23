"""#504: the theme button changes the theme in place (htmx) or, without script, returns to the page with the safe part of its
query; and the redirects that used to drop the view state the person was on keep it."""

import re

import pytest

from app.models import UserRole
from app.theme import DARK, LIGHT, RETURN_QUERY_KEYS, SYSTEM, back_to, safe_return
from tests.test_admin_users_page import boss, person
from tests.test_shell import agent, html_class, stored_theme

HTMX = {"HX-Request": "true"}


# ---- the theme button, with script ---------------------------------------------------------------------------------


def test_the_button_posts_with_htmx_and_keeps_the_page_in_view(client, db_session):
    agent(client, db_session)
    page = client.get("/tickets?view=previous&q=alex")
    form = re.search(r'<form method="post" action="/settings/theme"[^>]*>', page.text).group(0)
    assert 'hx-post="/settings/theme"' in form and 'hx-swap="outerHTML"' in form
    assert 'name="return_to" value="/tickets?view=previous"' in page.text  # q is not carried


@pytest.mark.parametrize("choice", [LIGHT, DARK, SYSTEM])
def test_an_htmx_press_saves_the_theme_and_does_not_redirect(client, db_session, choice):
    agent(client, db_session)
    response = client.post(
        "/settings/theme", data={"theme": choice, "return_to": "/tickets?view=previous"}, headers=HTMX, follow_redirects=False
    )
    assert response.status_code == 200 and "location" not in response.headers
    assert stored_theme(db_session, "agent@example.com") == (None if choice == SYSTEM else choice)
    assert f'"theme": "{choice}"' in response.headers["HX-Trigger"] and "theme-changed" in response.headers["HX-Trigger"]
    # the redrawn button offers the next theme and still knows where to return without script
    nxt = {SYSTEM: LIGHT, LIGHT: DARK, DARK: SYSTEM}[choice]
    assert f'name="theme" value="{nxt}"' in response.text and 'name="return_to" value="/tickets?view=previous"' in response.text
    assert html_class(client.get("/tickets")) == choice  # the next page the server draws agrees


def test_the_page_script_switches_html_in_place_for_every_theme():
    from pathlib import Path

    base = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert 'addEventListener("theme-changed"' in base and "documentElement.className = theme" in base
    assert '["system", "light", "dark"]' in base  # System is a class too: the stylesheet's media query follows the OS


# ---- the theme button, without script ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "came_from, goes_to",
    [
        ("/admin/users?tab=links", "/admin/users?tab=links"),
        ("/tickets?view=previous&q=alex", "/tickets?view=previous"),
        ("/tickets?q=alex&requester=bob&assignee=ann", "/tickets"),
        ("/tickets?status=open&sort=due&dir=desc&page=3", "/tickets?status=open&sort=due&dir=desc&page=3"),
    ],
)
def test_without_script_it_returns_keeping_only_the_safe_keys(client, db_session, came_from, goes_to):
    agent(client, db_session)
    response = client.post("/settings/theme", data={"theme": DARK, "return_to": came_from}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == goes_to


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example/x", "/\\evil.example", "javascript:alert(1)"])
def test_a_foreign_return_still_goes_to_the_default(client, db_session, target):
    agent(client, db_session)
    response = client.post("/settings/theme", data={"theme": DARK, "return_to": target}, follow_redirects=False)
    assert response.headers["location"] == "/settings/notifications"


def test_the_allow_list_holds_no_free_text_key():
    assert not RETURN_QUERY_KEYS & {"q", "requester", "assignee", "search", "name", "email"}
    assert safe_return("/x?q=a&tab=b&q=c") == "/x?tab=b"
    assert back_to("", "/notifications", cleared="2") == "/notifications?cleared=2"
    assert back_to("/notifications?page=2", "/notifications", a="1") == "/notifications?page=2&a=1"


# ---- the audit's fixes ---------------------------------------------------------------------------------------------


def test_mark_all_read_returns_to_the_page_it_was_pressed_on(client, db_session):
    agent(client, db_session)
    response = client.post("/notifications/read-all", data={"return_to": "/notifications?page=3"}, follow_redirects=False)
    assert response.headers["location"] == "/notifications?page=3"
    assert client.post("/notifications/read-all", follow_redirects=False).headers["location"] == "/notifications"
    foreign = client.post("/notifications/read-all", data={"return_to": "//evil.example"}, follow_redirects=False)
    assert foreign.headers["location"] == "/notifications"


def _active_link(client, db_session):
    boss(client, db_session)
    main = person(db_session, "ann@a.example", role=UserRole.END_USER)
    other = person(db_session, "ann@b.example", role=UserRole.END_USER)
    client.post("/admin/links", data={"main_id": main.id, "secondary_id": other.id})
    html = client.get("/admin/users?tab=links&aliases=1").text
    return re.search(r'action="(/admin/links/\d+/unlink)"', html).group(1)


def test_the_link_requests_tab_forms_carry_the_tab_as_it_was(client, db_session):
    _active_link(client, db_session)
    html = client.get("/admin/users?tab=links&aliases=1").text
    assert 'name="return_to" value="/admin/users?tab=links&amp;aliases=1"' in html


def test_unlink_returns_to_the_links_tab_with_old_addresses_still_shown(client, db_session):
    action = _active_link(client, db_session)
    keep = {"return_to": "/admin/users?tab=links&aliases=1"}
    first = client.post(action, data=keep, follow_redirects=False)
    assert first.headers["location"] == "/admin/users?tab=links&aliases=1"
    again = client.post(action, data=keep, follow_redirects=False)  # refused: no longer in force
    assert again.headers["location"] == "/admin/users?tab=links&aliases=1&link_error=not-in-force"


def test_approve_and_decline_keep_the_tab_view_even_when_refused(client, db_session):
    action = _active_link(client, db_session)
    keep = {"return_to": "/admin/users?tab=links&aliases=1"}
    for verb in ("approve", "decline"):
        refused = client.post(action.replace("/unlink", "") + f"/{verb}", data=keep, follow_redirects=False)
        assert refused.headers["location"] == "/admin/users?tab=links&aliases=1&link_error=not-waiting"


def test_a_return_that_is_not_the_users_page_is_ignored_by_the_links_routes(client, db_session):
    action = _active_link(client, db_session)
    response = client.post(action, data={"return_to": "/tickets?page=2"}, follow_redirects=False)
    assert response.headers["location"] == "/admin/users?tab=links"


def test_a_links_return_without_the_tab_falls_back_and_errors_keep_a_valid_address(client, db_session):
    action = _active_link(client, db_session)
    client.post(action, data={"return_to": "/admin/users?tab=links"})  # unlinks
    refused = client.post(action, data={"return_to": "/admin/users?q=ann"}, follow_redirects=False)  # q is dropped, no tab
    assert refused.headers["location"].startswith("/admin/users?tab=links&link_error=")
