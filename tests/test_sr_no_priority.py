"""Service requests have no impact, urgency or priority (#423): their targets come from the kind of request and their urgency
is the Due date. Triage, the Triage box, retyping, the queue, the reports and the data migration."""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlmodel import select

from app.models import Category, RequestType, Team, Ticket, TicketEvent, TicketStatus, TicketType
from app.sla import Level
from app.triage import TriageError, triage_ticket
from app.ticket_service import set_status
from tests.conftest import create_category, create_team
from tests.test_sla_targets import kind, set_sr, triaged_incident, triaged_request
from tests.test_triage import agent, events, new_ticket, triage

PATH = Path(__file__).resolve().parent.parent / "migrations" / "versions" / "c4d8e1f5a926_service_requests_no_priority.py"
spec = importlib.util.spec_from_file_location("sr_no_priority", PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ---- Triage ------------------------------------------------------------------------------------------------------


def test_an_service_request_is_triaged_without_impact_and_urgency_and_its_deadlines_come_from_the_kind(client, db_session):
    laptop = kind(db_session, first_response_minutes=60, fulfilment_days=2)
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team, ticket_type=TicketType.SERVICE_REQUEST)
    agent(client, db_session, member_of=[team])
    data = {"ticket_type": "service_request", "category_id": category.id, "request_type_id": laptop.id}
    assert client.post(f"/tickets/{ticket.number}/triage", data=data).status_code == 200
    db_session.refresh(ticket)
    assert ticket.triaged_at is not None
    assert (ticket.impact, ticket.urgency, ticket.priority) == (None, None, None)
    created = aware(ticket.created_at)
    assert ticket.first_response_due_at == created + timedelta(minutes=60)
    assert ticket.resolution_due_at == created + timedelta(days=2)
    [event] = events(db_session, ticket, "triaged")
    assert "service_request" in event.detail and "None" not in event.detail and "impact" not in event.detail
    assert events(db_session, ticket, "priority_changed") == []


def test_impact_and_urgency_sent_for_a_service_request_are_ignored(client, db_session):
    ticket = triaged_request(client, db_session)  # the helper sends low/low
    assert (ticket.impact, ticket.urgency, ticket.priority) == (None, None, None)


def test_an_incident_is_refused_without_them_and_so_is_a_problem(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    agent(client, db_session, member_of=[team])
    for kind_of in ("incident", "problem"):
        ticket = new_ticket(db_session, team)
        response = client.post(f"/tickets/{ticket.number}/triage", data={"ticket_type": kind_of, "category_id": category.id})
        assert response.status_code == 422 and "Choose the impact and urgency" in response.text
        db_session.refresh(ticket)
        assert ticket.triaged_at is None


def test_the_service_function_refuses_an_incident_without_levels_and_takes_a_service_request_without(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    incident = new_ticket(db_session, team)
    with pytest.raises(TriageError, match="Choose the impact and urgency"):
        triage_ticket(db_session, incident, None, ticket_type=TicketType.INCIDENT, category=category)
    db_session.rollback()
    request = new_ticket(db_session, team, ticket_type=TicketType.SERVICE_REQUEST)
    triage_ticket(db_session, request, None, ticket_type=TicketType.SERVICE_REQUEST, category=category)
    assert request.triaged_at is not None and request.priority is None


def test_the_triage_form_draws_no_impact_or_urgency_for_a_service_request_ticket(client, db_session):
    team = create_team(db_session, "Service Desk")
    request = new_ticket(db_session, team, ticket_type=TicketType.SERVICE_REQUEST)
    incident = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    sr_form = client.get(f"/tickets/{request.number}?action=triage").text
    assert 'name="impact" id="triage-impact" required disabled' in sr_form  # drawn hidden, and not sent
    inc_form = client.get(f"/tickets/{incident.number}?action=triage").text
    assert 'name="impact" id="triage-impact" required >' in inc_form or 'name="impact" id="triage-impact" required  ' in inc_form


# ---- The ticket page ---------------------------------------------------------------------------------------------


def test_the_triage_box_of_a_service_request_has_no_impact_urgency_or_priority(client, db_session):
    laptop = kind(db_session, "Laptop")
    ticket = triaged_request(client, db_session, laptop)
    page = client.get(f"/tickets/{ticket.number}").text
    box = page[page.index('id="box-triage"'):]
    box = box[: box.index("</section>")]
    assert "Kind of request" in box and "Laptop" in box
    assert "Impact" not in box and "Urgency" not in box and "Priority" not in box
    assert 'data-pencil="priority"' not in box and "edit=priority" not in box
    header = page[page.index('<header class="tp-head">'): page.index("</header>")]
    assert "No priority" not in header and "P1" not in header


def test_the_triage_box_of_an_incident_still_has_them(client, db_session):
    ticket = triaged_incident(client, db_session)
    page = client.get(f"/tickets/{ticket.number}").text
    box = page[page.index('id="box-triage"'):]
    box = box[: box.index("</section>")]
    assert "Impact" in box and "Urgency" in box and "Priority" in box and "edit=priority" in box


def test_the_priority_of_a_service_request_cannot_be_set(client, db_session):
    ticket = triaged_request(client, db_session)
    response = client.post(f"/tickets/{ticket.number}/priority", data={"impact": "high", "urgency": "high", "reason": "urgent"})
    assert response.status_code == 400 and "no priority" in response.text
    db_session.refresh(ticket)
    assert ticket.priority is None


# ---- Retyping ----------------------------------------------------------------------------------------------------


def test_retyping_a_service_request_to_an_incident_asks_for_impact_and_urgency(client, db_session):
    ticket = triaged_request(client, db_session)
    page = client.get(f"/tickets/{ticket.number}?edit=type").text
    assert 'name="impact"' in page and 'name="urgency"' in page and "data-type-form" in page

    refused = client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "incident"})
    assert refused.status_code == 422 and "Choose the impact and urgency" in refused.text
    db_session.refresh(ticket)
    assert ticket.type == TicketType.SERVICE_REQUEST and ticket.priority is None

    accepted = client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "incident", "impact": "high", "urgency": "medium"})
    assert accepted.status_code == 200
    db_session.refresh(ticket)
    assert (ticket.type, ticket.impact, ticket.urgency, ticket.priority) == (TicketType.INCIDENT, "high", "medium", "p2")
    assert ticket.first_response_due_at is not None
    [event] = events(db_session, ticket, "priority_changed")
    assert event.from_value is None and event.to_value.startswith("P2")


def test_retyping_a_service_request_to_a_major_incident_needs_no_levels(client, db_session):
    ticket = triaged_request(client, db_session)
    assert client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "major_incident"}).status_code == 200
    db_session.refresh(ticket)
    assert (ticket.type, ticket.priority) == (TicketType.MAJOR_INCIDENT, "p1")


def test_retyping_an_incident_to_a_service_request_clears_the_priority_with_an_event(client, db_session):
    set_sr(db_session, "60", "2")
    ticket = triaged_incident(client, db_session)  # low/low: P4
    assert ticket.priority == "p4"
    assert client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "service_request"}).status_code == 200
    db_session.refresh(ticket)
    assert (ticket.impact, ticket.urgency, ticket.priority) == (None, None, None)
    [event] = events(db_session, ticket, "priority_changed")
    assert event.from_value.startswith("P4") and event.to_value is None
    # Its deadlines are the service request's (the settings, as it has no kind of request), not P4's 480 minutes.
    created = aware(ticket.created_at)
    assert ticket.first_response_due_at == created + timedelta(minutes=60)
    assert ticket.resolution_due_at == created + timedelta(days=2)
    # The type pencil of a service request draws no Impact or Urgency at all.
    page = client.get(f"/tickets/{ticket.number}?edit=type").text
    assert "Choosing Service request clears" not in page


def test_the_type_pencil_of_an_incident_says_service_request_clears_them(client, db_session):
    ticket = triaged_incident(client, db_session)
    assert "Choosing Service request clears the impact, urgency and priority" in client.get(f"/tickets/{ticket.number}?edit=type").text


# ---- The queue ---------------------------------------------------------------------------------------------------


def test_the_queue_shows_a_dash_for_a_service_request_and_sorts_it_after_every_priority(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    request = new_ticket(db_session, team, ticket_type=TicketType.SERVICE_REQUEST)
    low = new_ticket(db_session, team)
    high = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    assert triage(client, request, category, ticket_type="service_request").status_code == 200
    assert triage(client, low, category).status_code == 200
    assert triage(client, high, category, impact="high", urgency="high").status_code == 200

    page = client.get("/tickets?sort=priority&dir=asc").text
    order = [page.index(f'/tickets/{t.number}"') for t in (high, low, request)]
    assert order == sorted(order)
    row = page[page.index(f'/tickets/{request.number}"'):]
    row = row[: row.index("</tr>")]
    assert "–" in row and "None" not in row


# ---- The reports -------------------------------------------------------------------------------------------------


def test_the_reports_list_service_requests_on_their_own_line_and_say_so(client, db_session):
    from app.models import UserRole
    from app.report_kit import PRIORITY_NOTE
    from tests.conftest import login_as, set_role

    set_sr(db_session, "60", "2")
    incident = triaged_incident(client, db_session)
    request = new_ticket(db_session, db_session.get(Team, incident.team_id), ticket_type=TicketType.SERVICE_REQUEST)
    assert triage(client, request, db_session.get(Category, incident.category_id), ticket_type="service_request").status_code == 200
    db_session.refresh(request)
    client.post("/auth/logout")
    set_role(db_session, login_as(client, "boss@example.com"), UserRole.SUPER_ADMIN)
    today = datetime.now(timezone.utc).date()
    window = {"from": (today - timedelta(days=1)).isoformat(), "to": (today + timedelta(days=1)).isoformat()}
    for key in ("sla", "times", "backlog"):
        page = client.get(f"/reports/{key}", params=window).text
        assert "Service requests" in page, key
        assert PRIORITY_NOTE.replace("&", "&amp;") in page or PRIORITY_NOTE in page, key
    csv_text = client.get("/reports/sla/csv", params=window).text
    assert "Service Desk,Service requests," in csv_text and "Service Desk,P4," in csv_text
    assert ",None," not in csv_text
    assert request.priority is None and incident.priority == "p4"


# ---- The migration -----------------------------------------------------------------------------------------------


def run_data_migration(db_session):
    connection = db_session.connection()
    migration.clear_open_service_request_priorities(lambda sql: connection.execute(text(sql)))
    db_session.expire_all()


def test_the_migration_clears_an_open_service_request_but_keeps_its_deadlines_and_leaves_a_closed_one(db_session):
    team = create_team(db_session, "Service Desk")
    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    def make(subject, ticket_type, status):
        ticket = Ticket(
            subject=subject, requester_email="a@example.com", type=ticket_type, status=status, impact="medium", urgency="high",
            priority="p2", triaged_at=now, team_id=team.id, first_response_due_at=now + timedelta(hours=1),
            resolution_due_at=now + timedelta(days=2),
        )
        db_session.add(ticket)
        db_session.commit()
        db_session.refresh(ticket)
        return ticket

    open_request = make("open", TicketType.SERVICE_REQUEST, TicketStatus.IN_PROGRESS)
    closed_request = make("closed", TicketType.SERVICE_REQUEST, TicketStatus.CLOSED)
    resolved_request = make("resolved", TicketType.SERVICE_REQUEST, TicketStatus.RESOLVED)
    incident = make("incident", TicketType.INCIDENT, TicketStatus.OPEN)

    run_data_migration(db_session)

    for ticket in (open_request, closed_request, resolved_request, incident):
        db_session.refresh(ticket)
    assert (open_request.impact, open_request.urgency, open_request.priority) == (None, None, None)
    assert open_request.first_response_due_at == now + timedelta(hours=1) and open_request.resolution_due_at == now + timedelta(days=2)
    [event] = db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == open_request.id, TicketEvent.event_type == "priority_changed")).all()
    assert event.from_value == "P2 (medium impact, high urgency)" and event.to_value is None
    for untouched in (closed_request, resolved_request, incident):
        assert (untouched.impact, untouched.urgency, untouched.priority) == ("medium", "high", "p2")
        assert db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == untouched.id)).all() == []
    # Run again: nothing more to do.
    run_data_migration(db_session)
    assert len(db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == open_request.id)).all()) == 1


def test_the_thread_shows_a_service_requests_triage_with_type_and_team_and_no_priority(client, db_session):
    from app.thread import _triage_fields

    ticket = triaged_request(client, db_session)
    db_session.expire_all()
    evs = list(db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id)).all())

    class Names:
        def of(self, value):
            return value or ""

        def scrub(self, value):
            return value

    fields, _ = _triage_fields(evs, ticket, Names())
    names = [name for name, _ in fields]
    assert "Type" in names and "Team" in names and "Priority" not in names and "Details" not in names
