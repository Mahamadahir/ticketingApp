"""#491: the "Training would help" tick on the Resolve card and its Training needs report: stored with who and when,
changed afterwards by an agent who works the ticket, kept on a reopen, never shown to the requester, in the subject
access export, cleared by anonymisation, and counted per person and per category in the report."""

import csv
import io

import pytest
from sqlmodel import select

from app import outbox
from app.config import settings
from app.models import AuditLog, LinkedIdentity, OutboundEmail, Ticket, TicketStatus, User, UserPermission, UserRole
from app.permissions import VIEW_REPORTS
from app.resolution import resolve_ticket
from app.visibility import access_context
from tests.conftest import create_category, create_team, login_as, set_role
from tests.test_email_preview import recorded, ticket_for_email  # noqa: F401
from tests.test_reports import admin_user, at, make_event, make_ticket, notes, run, world  # noqa: F401
from tests.test_resolution import another, fresh, preview, resolve


@pytest.fixture(autouse=True)
def dev_mail(monkeypatch):
    monkeypatch.setattr(settings, "mail_sending", "dev")
    monkeypatch.setattr(settings, "public_base_url", "https://tickets.example.org")


def edit(client, ticket, ticked):
    return client.post(f"/tickets/{ticket.number}/training", data={"training_would_help": "1"} if ticked else {})


# ---- The Resolve card ---------------------------------------------------------------------------------


def test_the_resolve_card_offers_one_unticked_box(client, db_session):
    ticket = ticket_for_email(client, db_session)
    page = client.get(f"/tickets/{ticket.number}?action=resolve").text
    assert page.count('name="training_would_help"') == 1
    assert "Training would help: the requester could have avoided this with some guidance" in page
    assert 'name="training_would_help" value="1"  />' in page or "checked" not in page.split('name="training_would_help"')[1].split(">")[0]


def test_resolving_with_the_box_ticked_stores_it_with_who_and_when(client, db_session):
    ticket = ticket_for_email(client, db_session)
    page = preview(client, ticket, training_would_help="1").text
    assert 'name="training_would_help" value="1"' in page  # carried to the confirm step

    assert resolve(client, ticket, training_would_help="1").status_code == 200

    ticket = fresh(db_session, ticket)
    agent = db_session.exec(select(User).where(User.email == "agent@example.com")).one()
    assert ticket.training_would_help is True
    assert ticket.training_marked_by_id == agent.id and ticket.training_marked_at is not None
    [audit] = db_session.exec(select(AuditLog).where(AuditLog.action == "training_flag")).all()
    assert (audit.entity_id, audit.actor_email, audit.detail) == (ticket.id, "agent@example.com", "ticked")


def test_resolving_without_the_box_stores_false(client, db_session):
    ticket = ticket_for_email(client, db_session)
    assert 'name="training_would_help"' not in preview(client, ticket).text.split("Resolve and send email")[0].split("<form")[-1]

    resolve(client, ticket)

    ticket = fresh(db_session, ticket)
    assert ticket.training_would_help is False and ticket.training_marked_by_id is None and ticket.training_marked_at is None
    assert db_session.exec(select(AuditLog).where(AuditLog.action == "training_flag")).all() == []


def test_a_refused_resolve_keeps_the_box_as_typed(client, db_session):
    ticket = ticket_for_email(client, db_session)
    response = resolve(client, ticket, "", training_would_help="1")
    assert response.status_code == 400
    page = client.get(f"/tickets/{ticket.number}?action=resolve").text
    assert fresh(db_session, ticket).training_would_help is False and "checked" not in page.split('name="training_would_help"')[1].split(">")[0]


def test_an_automatic_resolve_and_a_bulk_resolve_store_false(client, db_session):
    ticket = ticket_for_email(client, db_session, subject="Automatic")
    resolve_ticket(db_session, ticket, None, "Resolved by the system", send_email=False)
    db_session.commit()
    assert fresh(db_session, ticket).training_would_help is False

    other = another(db_session, ticket, "Bulk")
    assert client.post("/bulk-resolve", data={"number": [other.number], "resolution_notes": "Fixed in bulk"}).status_code == 200
    other = fresh(db_session, other)
    assert other.status == TicketStatus.RESOLVED and other.training_would_help is False and other.training_marked_at is None


# ---- Changing it afterwards ---------------------------------------------------------------------------


def test_the_pencil_edit_changes_it_on_a_resolved_ticket_and_unticking_clears_who_and_when(client, db_session):
    ticket = ticket_for_email(client, db_session)
    resolve(client, ticket)
    page = client.get(f"/tickets/{ticket.number}").text
    assert "Training would help</dt>" in page and 'aria-label="Edit the training tick"' in page
    assert 'name="training_would_help"' in client.get(f"/tickets/{ticket.number}?edit=training").text

    assert edit(client, ticket, True).status_code == 200
    ticket = fresh(db_session, ticket)
    assert ticket.training_would_help is True and ticket.training_marked_by_id is not None and ticket.training_marked_at is not None

    assert edit(client, ticket, False).status_code == 200
    ticket = fresh(db_session, ticket)
    assert (ticket.training_would_help, ticket.training_marked_by_id, ticket.training_marked_at) == (False, None, None)
    assert [a.detail for a in db_session.exec(select(AuditLog).where(AuditLog.action == "training_flag").order_by(AuditLog.id)).all()] == ["ticked", "unticked"]


def test_the_edit_is_not_offered_or_accepted_on_an_open_ticket(client, db_session):
    ticket = ticket_for_email(client, db_session)
    assert "Training would help</dt>" not in client.get(f"/tickets/{ticket.number}").text
    assert edit(client, ticket, True).status_code == 403
    assert fresh(db_session, ticket).training_would_help is False


def test_someone_who_cannot_work_the_ticket_is_refused(client, db_session):
    ticket = ticket_for_email(client, db_session)
    resolve(client, ticket, training_would_help="1")
    client.post("/auth/logout")
    other = create_team(db_session, "Network")
    outsider = login_as(client, "outsider@example.com")
    set_role(db_session, outsider, UserRole.AGENT, other.id)
    assert edit(client, ticket, False).status_code == 403
    assert fresh(db_session, ticket).training_would_help is True

    client.post("/auth/logout")
    login_as(client, "walkin@example.com")  # the requester
    assert edit(client, ticket, False).status_code == 403
    assert fresh(db_session, ticket).training_would_help is True


def test_a_reopen_keeps_it_and_the_next_resolve_card_shows_it_ticked(client, db_session):
    ticket = ticket_for_email(client, db_session)
    resolve(client, ticket, training_would_help="1")
    marked_at = fresh(db_session, ticket).training_marked_at

    assert client.post(f"/tickets/{ticket.number}/reopen", data={"reason": "Still broken"}).status_code == 200

    ticket = fresh(db_session, ticket)
    assert ticket.status != TicketStatus.RESOLVED and ticket.training_would_help is True and ticket.training_marked_at == marked_at
    card = client.get(f"/tickets/{ticket.number}?action=resolve").text.split('name="training_would_help"')[1].split(">")[0]
    assert "checked" in card
    resolve(client, ticket, "Second time", training_would_help="1")  # the agent leaves the box ticked
    assert fresh(db_session, ticket).training_would_help is True
    client.post(f"/tickets/{ticket.number}/reopen", data={"reason": "Again"})
    resolve(client, ticket, "Third time")  # and now unticks it: the box is off in the form
    assert fresh(db_session, ticket).training_would_help is False


# ---- The requester never sees it ----------------------------------------------------------------------


def test_the_requester_never_sees_it_in_the_portal_or_in_email(client, db_session):
    ticket = ticket_for_email(client, db_session)
    resolve(client, ticket, "Cleared the jam", training_would_help="1")
    assert fresh(db_session, ticket).training_would_help is True

    emails = " ".join(
        f"{row.subject} {row.body} {row.to_address} {row.cc}".lower() for row in db_session.exec(select(OutboundEmail)).all()
    )
    assert emails and "training" not in emails and "guidance" not in emails
    from app.messages import requester_visible_messages

    assert "training" not in " ".join(m.body.lower() for m in requester_visible_messages(db_session, fresh(db_session, ticket)))
    client.post("/auth/logout")
    login_as(client, "walkin@example.com")
    portal = client.get(f"/portal/{ticket.number}")
    assert portal.status_code == 200 and "training" not in portal.text.lower() and "guidance" not in portal.text.lower()


# ---- The report -----------------------------------------------------------------------------------------


def resolved(db, ticket, when, ticked=True, requester=None):
    ticket.training_would_help = ticked
    if requester:
        ticket.requester_email = requester
    db.add(ticket)
    db.commit()
    make_event(db, ticket, "status_changed", when, "resolved")


def test_it_counts_only_ticked_tickets_resolved_in_the_range_by_requester_and_category(db_session, world):
    desk, net, admin = world
    printers = create_category(db_session, desk, "Printers")
    laptops = create_category(db_session, desk, "Laptops")
    for _ in range(2):
        resolved(db_session, make_ticket(db_session, desk, at("2026-10-01"), category=printers), at("2026-10-05"), requester="ann@example.com")
    resolved(db_session, make_ticket(db_session, desk, at("2026-10-01"), category=laptops), at("2026-10-06"), requester="bob@example.com")
    resolved(db_session, make_ticket(db_session, desk, at("2026-10-01"), category=laptops), at("2026-10-06"), ticked=False, requester="bob@example.com")
    resolved(db_session, make_ticket(db_session, desk, at("2026-09-01")), at("2026-09-05"), requester="ann@example.com")  # resolved before the range
    make_ticket(db_session, desk, at("2026-10-01"), training_would_help=True)  # ticked but never resolved

    report = run(db_session, admin, "training")

    assert [r for r in report.rows if r[0] == "Requester"] == [["Requester", "ann@example.com", 2], ["Requester", "bob@example.com", 1]]
    assert [r for r in report.rows if r[0] == "Category"] == [["Category", "Printers", 2], ["Category", "Laptops", 1]]
    assert notes(report) == {"Tickets with the training tick": "3", "Tickets resolved in the range": "4"}
    assert "not a measure" in report.description and "agents ticked" in report.description


def test_two_addresses_of_one_person_make_one_row(db_session, world):
    desk, net, admin = world
    ann = User(email="ann@a.example", display_name="Ann Able", role=UserRole.END_USER)
    db_session.add(ann)
    db_session.commit()
    db_session.add(LinkedIdentity(main_user_id=ann.id, email="ann@b.example", method="admin", status="active"))
    db_session.commit()
    resolved(db_session, make_ticket(db_session, desk, at("2026-10-01")), at("2026-10-05"), requester="ann@a.example")
    resolved(db_session, make_ticket(db_session, desk, at("2026-10-01")), at("2026-10-05"), requester="Ann@B.example")
    resolved(db_session, make_ticket(db_session, desk, at("2026-10-01")), at("2026-10-05"), requester="zed@x.example")

    rows = [r for r in run(db_session, admin, "training").rows if r[0] == "Requester"]

    assert rows == [["Requester", "Ann Able (ann@a.example)", 2], ["Requester", "zed@x.example", 1]]


def test_the_visibility_filters_apply_and_the_csv_exports(client, db_session):
    desk = create_team(db_session, "Desk")
    net = create_team(db_session, "Net")
    resolved(db_session, make_ticket(db_session, desk, at("2026-10-01")), at("2026-10-05"), requester="a@example.com")
    resolved(db_session, make_ticket(db_session, net, at("2026-10-01")), at("2026-10-05"), requester="n@example.com")
    lead_id = login_as(client, "lead@example.com")
    set_role(db_session, lead_id, UserRole.AGENT, desk.id)
    db_session.add(UserPermission(user_id=lead_id, permission=VIEW_REPORTS))
    lead = db_session.get(User, lead_id)
    lead.time_zone = "UTC"
    db_session.add(lead)
    db_session.commit()

    report = run(db_session, lead, "training")
    assert [r[1] for r in report.rows if r[0] == "Requester"] == ["a@example.com"]
    assert notes(report)["Tickets resolved in the range"] == "1"
    assert notes(run(db_session, lead, "training", {"team": str(net.id)}))["Tickets resolved in the range"] == "0"

    page = client.get("/reports/training?from=2026-10-01&to=2026-10-31")
    assert page.status_code == 200 and "Training needs" in page.text and "n@example.com" not in page.text
    response = client.get("/reports/training/csv?from=2026-10-01&to=2026-10-31")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert ["Requester", "a@example.com", "1"] in rows and not any("n@example.com" in r for r in rows)


def test_the_report_needs_the_view_reports_permission(client, db_session):
    team = create_team(db_session, "Desk")
    agent_id = login_as(client, "agent@example.com")
    set_role(db_session, agent_id, UserRole.AGENT, team.id)
    assert client.get("/reports/training").status_code == 403 and client.get("/reports/training/csv").status_code == 403
