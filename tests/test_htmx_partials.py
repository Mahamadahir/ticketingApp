"""Forms on the ticket page swap their response into <main>. If the response is the whole page,
the header and nav appear twice. Every action must return only the page content for htmx."""

import pytest
from sqlmodel import select

from app.models import Ticket, UserRole
from tests.conftest import create_category
from tests.test_sla import triaged_ticket
from tests.test_triage import agent, new_ticket

HX = {"HX-Request": "true"}
LAYOUT = "IT Support Ticketing"


def assert_partial(response):
    assert response.status_code == 200, response.text
    assert LAYOUT not in response.text
    assert "<nav>" not in response.text
    assert "<html" not in response.text.lower()
    assert "back to tickets" in response.text  # still the ticket content


def test_status_change_returns_the_content_only(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    assert_partial(client.post(f"/tickets/{ticket.number}/status", data={"status": "in_progress"}, headers=HX))


def test_a_normal_request_still_gets_the_whole_page(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    page = client.get(f"/tickets/{ticket.number}")
    assert page.text.count("<nav>") == 1 and LAYOUT in page.text
    full = client.post(f"/tickets/{ticket.number}/status", data={"status": "in_progress"})
    assert full.text.count("<nav>") == 1


def test_the_ticket_page_actions_return_the_content_only(client, db_session):
    ticket, team = triaged_ticket(client, db_session)
    n = ticket.number
    category = create_category(db_session, team, "Software")
    actions = [
        ("status", {"status": "in_progress"}),
        ("note", {"body": "an internal note"}),
        ("priority", {"impact": "low", "urgency": "low"}),
        ("assign", {}),
        ("followers", {"email": "cc@example.com"}),
        ("link", {"parent_number": "9999"}),
        ("reassign", {"team_id": team.id}),
        ("split", {"subject_0": "Part", "category_id_0": category.id}),
    ]
    for path, data in actions:
        response = client.post(f"/tickets/{n}/{path}", data=data, headers=HX)
        if response.status_code == 200:
            assert_partial(response)
        else:
            # A refusal is a message aimed at #flash, never a page.
            assert response.headers.get("HX-Retarget") == "#flash", (path, response.text)
            assert "<nav>" not in response.text


def test_triage_returns_the_content_only(client, db_session):
    team_ticket = new_ticket(db_session)
    from tests.conftest import create_team

    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    agent(client, db_session, member_of=[team])
    ticket = db_session.exec(select(Ticket).where(Ticket.id == team_ticket.id)).one()
    response = client.post(
        f"/tickets/{ticket.number}/triage",
        data={"ticket_type": "incident", "impact": "high", "urgency": "high", "category_id": category.id},
        headers=HX,
    )
    assert response.status_code == 200
    assert "<nav>" not in response.text and LAYOUT not in response.text


def test_portal_actions_return_the_content_only(client, db_session):
    from tests.test_portal import create_ticket_for
    from tests.conftest import login_as

    ticket = create_ticket_for(db_session, "me@example.com")
    login_as(client, "me@example.com")
    for path, data in [("comment", {"body": "Still broken"}), ("followers", {"email": "cc@example.com"})]:
        response = client.post(f"/portal/{ticket.number}/{path}", data=data, headers=HX)
        assert response.status_code == 200, (path, response.text)
        assert "<nav>" not in response.text and LAYOUT not in response.text, path


# ---- hx-boost (#410): links and plain forms swap the whole <body> ------------------------------------------------

BOOSTED = {"HX-Request": "true", "HX-Boosted": "true"}


def assert_full_frame(response, status=200):
    assert response.status_code == status, response.text
    assert response.text.count("<nav>") == 1 and "<html" in response.text.lower()


def another_client(client):
    return client.__class__(client.app)


def test_the_body_boosts_the_frame_once(client, db_session):
    agent(client, db_session)
    console = client.get("/tickets").text
    assert console.count('hx-boost="true"') == 1 and '<body hx-boost="true">' in console
    assert another_client(client).get("/auth/login").text.count('hx-boost="true"') == 1  # the sign-in page uses the same base


def test_a_boosted_get_gets_the_full_frame_in_the_console_and_the_portal(client, db_session):
    from tests.conftest import login_as

    agent(client, db_session)
    assert_full_frame(client.get("/tickets", headers=BOOSTED))
    assert_full_frame(client.get("/notifications", headers=BOOSTED))
    other = another_client(client)
    login_as(other, "me@example.com")
    assert_full_frame(other.get("/portal", headers=BOOSTED))


def test_a_history_restore_gets_the_full_frame(client, db_session):
    agent(client, db_session)
    assert_full_frame(client.get("/tickets", headers={**HX, "HX-History-Restore-Request": "true"}))


def test_a_boosted_plain_form_post_that_redirects_gets_the_full_frame(client, db_session):
    agent(client, db_session)
    data = {"theme": "dark", "return_to": "/tickets"}
    posted = client.post("/settings/theme", data=data, headers=BOOSTED, follow_redirects=False)
    assert posted.status_code == 303 and posted.headers["location"] == "/tickets"
    assert_full_frame(client.post("/settings/theme", data=data, headers=BOOSTED))


def test_a_boosted_portal_form_redirects_where_an_htmx_form_gets_hx_redirect(client, db_session):
    from tests.conftest import login_as
    from tests.test_portal import create_ticket_for

    ticket = create_ticket_for(db_session, "me@example.com")
    login_as(client, "me@example.com")
    boosted = client.post(f"/portal/{ticket.number}/comment", data={"body": "Still broken"}, headers=BOOSTED, follow_redirects=False)
    assert boosted.status_code in (200, 303) and "HX-Redirect" not in boosted.headers
    if boosted.status_code == 200:
        assert_full_frame(boosted)


@pytest.mark.parametrize("path,status", [("/tickets/999999", 404), ("/admin/audit-log?sort=bogus", 422)])
def test_an_error_to_a_boosted_request_is_the_full_error_page(client, db_session, path, status):
    from tests.conftest import login_as, set_role

    set_role(db_session, login_as(client, "boss@example.com"), UserRole.SUPER_ADMIN)
    response = client.get(path, headers=BOOSTED)
    assert_full_frame(response, status)
    assert "HX-Retarget" not in response.headers and 'role="alert"' in response.text
    # The same refusal to a plain htmx request is still the small message for #flash.
    small = client.get(path, headers=HX)
    assert small.status_code == status and small.headers.get("HX-Retarget") == "#flash" and "<nav>" not in small.text


def test_no_access_to_a_boosted_request_is_the_full_no_access_page(client, db_session):
    from tests.conftest import create_team
    from tests.test_visibility import make_ticket

    ticket = make_ticket(db_session, create_team(db_session, "Secret team").id)
    agent(client, db_session)
    response = client.get(f"/tickets/{ticket.number}", headers=BOOSTED)
    assert_full_frame(response, 403)
    assert "You don't have access" in response.text
    assert "HX-Retarget" not in response.headers


def test_a_boosted_post_with_a_missing_field_is_a_422_page(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    assert_full_frame(client.post(f"/tickets/{ticket.number}/status", data={}, headers=BOOSTED), 422)


def tags_with(page, needle):
    import re

    return [tag for tag in re.findall(r"<(?:a|form)\b[^>]*>", page) if needle in tag]


def assert_opted_out(page, needle):
    found = tags_with(page, needle)
    assert found, needle
    for tag in found:
        assert 'hx-boost="false"' in tag, tag


def test_the_sign_in_and_sign_out_links_and_forms_opt_out_of_boost(client, db_session):
    from app.templating import templates
    from tests.conftest import login_as

    anonymous = another_client(client)
    login = anonymous.get("/auth/login").text
    assert_opted_out(login, 'action="/auth/')
    assert_opted_out(login, 'href="/auth/')
    assert_opted_out(anonymous.get("/auth/break-glass").text, 'action="/auth/break-glass"')
    assert_opted_out(anonymous.get("/auth/dev-login").text, 'action="/auth/dev-login"')
    # The outage banner's sign-in link.
    banner = templates.env.get_template("_outage_banner.html").render(outage_status=lambda: True, user=None)
    assert_opted_out(banner, 'href="/auth/login"')
    # Sign out, in the console and in the portal; the theme form changes <html>, so it needs a real request too.
    agent(client, db_session)
    console = client.get("/tickets").text
    assert_opted_out(console, 'action="/auth/logout"')
    assert_opted_out(console, 'action="/settings/theme"')
    assert_opted_out(console, "data-act-open")  # the Team activity item: a modifier-click, or no script, is a plain link
    other = another_client(client)
    login_as(other, "me@example.com")
    assert_opted_out(other.get("/portal").text, 'action="/auth/logout"')


def test_the_report_csv_and_the_subject_access_export_opt_out_of_boost(client, db_session):
    from tests.conftest import login_as, set_role

    set_role(db_session, login_as(client, "boss@example.com"), UserRole.SUPER_ADMIN)
    assert_opted_out(client.get("/reports/backlog").text, "/reports/backlog/csv")
    assert_opted_out(client.get("/admin/data-protection").text, 'action="/admin/data-protection/subject-access"')


def test_attachment_links_opt_out_of_boost(client, db_session):
    from app.models import Attachment, Message, MessageDirection

    ticket, _ = triaged_ticket(client, db_session)
    message = Message(ticket_id=ticket.id, sender="me@example.com", body="see file", direction=MessageDirection.INBOUND)
    db_session.add(message)
    db_session.commit()
    db_session.add(Attachment(ticket_id=ticket.id, message_id=message.id, filename="a.pdf", size=10, content_type="application/pdf",
                              content_hash="a" * 64, blob_key="a", is_inline=False))
    db_session.commit()
    page = client.get(f"/tickets/{ticket.number}").text
    assert_opted_out(page, 'href="/attachments/')
    assert tags_with(page, "?download=1")


def test_the_microsoft_account_link_form_opts_out_of_boost(client, db_session):
    """It answers with a redirect to Microsoft, which an XHR cannot follow."""
    agent(client, db_session)
    assert_opted_out(client.get("/settings/link-account").text, 'action="/settings/link-account/sign-in"')
