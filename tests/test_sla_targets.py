"""SLA targets by type (#420): `targets_for` is the one place a ticket's targets come from. An incident or problem takes
them from its priority, a major incident is always P1, and a service request takes them from its kind of request (or the
`sr_*` settings)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select

from app import sla
from app.models import RequestType, Ticket, TicketStatus, TicketType
from app.request_types import RequestTypeError, create_request_type, update_request_type
from app.settings_store import SR_FIRST_RESPONSE_MINUTES, SR_FULFILMENT_DAYS, set_setting
from app.sla import MAJOR_INCIDENT_LOCKED, targets_for
from app.ticket_service import set_status
from tests.conftest import create_category, create_team, login_as
from tests.test_request_types import admin, make
from tests.test_triage import agent, events, new_ticket, triage

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def kind(db_session, name="Laptop", **fields):
    request_type = make(db_session, name)
    for key, value in fields.items():
        setattr(request_type, key, value)
    db_session.add(request_type)
    db_session.commit()
    db_session.refresh(request_type)
    return request_type


def ticket_of(ticket_type, priority=None, request_type=None, triaged=True, **fields):
    ticket = Ticket(
        subject="x", requester_email="a@example.com", type=ticket_type, priority=priority,
        request_type_id=request_type.id if request_type is not None else None,
        triaged_at=NOW if triaged else None, created_at=NOW, **fields,
    )
    return ticket


def set_sr(db_session, minutes, days):
    set_setting(db_session, SR_FIRST_RESPONSE_MINUTES, minutes)
    set_setting(db_session, SR_FULFILMENT_DAYS, days)
    db_session.commit()


# ---- targets_for ------------------------------------------------------------------------------------


def test_an_incident_takes_its_targets_from_the_priority_and_a_problem_its_first_response(db_session):
    assert targets_for(db_session, ticket_of(TicketType.INCIDENT, "p1")) == (15, 240)
    assert targets_for(db_session, ticket_of(TicketType.PROBLEM, "p3")) == (240, None)  # no resolution target: a Next review date (#424)
    assert targets_for(db_session, ticket_of(TicketType.INCIDENT, None, triaged=False)) == (None, None)


@pytest.mark.parametrize("stored", ["p1", "p2", "p4", None])
def test_a_major_incident_is_measured_as_p1_whatever_the_priority_says(db_session, stored):
    assert targets_for(db_session, ticket_of(TicketType.MAJOR_INCIDENT, stored)) == (15, 240)


def test_a_service_request_takes_its_targets_from_its_kind_of_request(db_session):
    laptop = kind(db_session, first_response_minutes=60, fulfilment_days=2)
    # The priority plays no part.
    for priority in ("p1", "p4", None):
        assert targets_for(db_session, ticket_of(TicketType.SERVICE_REQUEST, priority, laptop)) == (60, 2 * 1440)


def test_blank_values_on_the_kind_fall_back_to_the_settings_each_on_its_own(db_session):
    set_sr(db_session, "480", "5")
    only_minutes = kind(db_session, "A", first_response_minutes=30)
    only_days = kind(db_session, "B", fulfilment_days=1)
    none_set = kind(db_session, "C")
    assert targets_for(db_session, ticket_of(TicketType.SERVICE_REQUEST, None, only_minutes)) == (30, 5 * 1440)
    assert targets_for(db_session, ticket_of(TicketType.SERVICE_REQUEST, None, only_days)) == (480, 1440)
    assert targets_for(db_session, ticket_of(TicketType.SERVICE_REQUEST, None, none_set)) == (480, 5 * 1440)


def test_other_request_with_no_kind_uses_the_settings_and_a_blank_setting_means_not_tracked(db_session):
    other = ticket_of(TicketType.SERVICE_REQUEST)
    assert targets_for(db_session, other) == (480, 5 * 1440)  # the placeholders
    set_sr(db_session, "90", "3")
    assert targets_for(db_session, other) == (90, 3 * 1440)
    set_sr(db_session, "", "")
    assert targets_for(db_session, other) == (None, None)
    set_sr(db_session, "", "4")
    assert targets_for(db_session, other) == (None, 4 * 1440)
    # A kind's own value still counts when the setting is blank.
    laptop = kind(db_session, first_response_minutes=45)
    assert targets_for(db_session, ticket_of(TicketType.SERVICE_REQUEST, None, laptop)) == (45, 4 * 1440)


def test_an_untriaged_service_request_has_no_targets_yet(db_session):
    assert targets_for(db_session, ticket_of(TicketType.SERVICE_REQUEST, triaged=False)) == (None, None)


# ---- recalculate_deadlines --------------------------------------------------------------------------


def test_a_service_request_with_no_priority_has_deadlines(db_session):
    set_sr(db_session, "60", "2")
    ticket = ticket_of(TicketType.SERVICE_REQUEST)
    sla.recalculate_deadlines(db_session, ticket)
    assert ticket.first_response_due_at == NOW + timedelta(minutes=60)
    assert ticket.resolution_due_at == NOW + timedelta(days=2)
    assert sla.has_sla(ticket) and sla.sla_view(ticket, NOW, 25).state == "ok"
    assert [row.label for row in sla.sla_rows(ticket, NOW, 25)] == ["First response", "Resolution"]


def test_a_due_date_still_replaces_the_resolution_target_but_not_the_first_response(db_session):
    set_sr(db_session, "60", "2")
    ticket = ticket_of(TicketType.SERVICE_REQUEST, due_on=(NOW + timedelta(days=9)).date())
    sla.recalculate_deadlines(db_session, ticket)
    assert ticket.first_response_due_at == NOW + timedelta(minutes=60)
    assert timedelta(days=9) < ticket.resolution_due_at - NOW <= timedelta(days=10)  # the end of the Due date, not 2 days


def test_a_reopen_restarts_a_service_request_from_the_fulfilment_days(db_session):
    laptop = kind(db_session, fulfilment_days=3)
    ticket = ticket_of(TicketType.SERVICE_REQUEST, None, laptop, due_on=(NOW + timedelta(days=1)).date())
    ticket.status = TicketStatus.RESOLVED
    ticket.resolved_at = NOW + timedelta(hours=1)
    sla.recalculate_deadlines(db_session, ticket)
    reopened = NOW + timedelta(days=2)
    sla.on_status_change(db_session, ticket, TicketStatus.RESOLVED, TicketStatus.OPEN, reopened)
    # The Due date is no longer the target: the kind's three days run from the reopen.
    assert ticket.resolution_due_at == reopened + timedelta(days=3)


def test_the_priority_no_longer_feeds_a_service_request_but_still_feeds_an_incident(db_session):
    set_sr(db_session, "60", "2")
    request = ticket_of(TicketType.SERVICE_REQUEST, "p1")
    incident = ticket_of(TicketType.INCIDENT, "p1")
    for ticket in (request, incident):
        sla.recalculate_deadlines(db_session, ticket)
    assert request.first_response_due_at == NOW + timedelta(minutes=60)
    assert incident.first_response_due_at == NOW + timedelta(minutes=15)


# ---- Existing tickets are never rewritten -----------------------------------------------------------


def triaged_request(client, db_session, request_type=None, **extra):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team, ticket_type=TicketType.SERVICE_REQUEST)
    agent(client, db_session, member_of=[team])
    if request_type is not None:
        extra["request_type_id"] = request_type.id
    response = triage(client, ticket, category, ticket_type="service_request", **extra)
    assert response.status_code == 200
    db_session.refresh(ticket)
    return ticket


def test_triage_works_a_service_requests_deadlines_out_from_the_kind_of_request(client, db_session):
    laptop = kind(db_session, first_response_minutes=60, fulfilment_days=2)
    ticket = triaged_request(client, db_session, laptop)
    created = ticket.created_at if ticket.created_at.tzinfo else ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.first_response_due_at == created + timedelta(minutes=60)
    assert ticket.resolution_due_at == created + timedelta(days=2)


def test_triage_with_no_kind_uses_the_settings(client, db_session):
    set_sr(db_session, "90", "3")
    ticket = triaged_request(client, db_session)
    created = ticket.created_at if ticket.created_at.tzinfo else ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.first_response_due_at == created + timedelta(minutes=90)
    assert ticket.resolution_due_at == created + timedelta(days=3)


def test_editing_a_request_types_targets_leaves_an_open_ticket_alone(client, db_session):
    laptop = kind(db_session, first_response_minutes=60, fulfilment_days=2)
    ticket = triaged_request(client, db_session, laptop)
    before = (ticket.first_response_due_at, ticket.resolution_due_at)
    update_request_type(
        db_session, laptop, laptop.name, "", laptop.approval_group_id, 51, True, first_response_minutes=10, fulfilment_days=1, set_targets=True,
    )
    db_session.commit()
    db_session.refresh(ticket)
    assert (ticket.first_response_due_at, ticket.resolution_due_at) == before


def test_changing_a_tickets_kind_of_request_works_its_deadlines_out_again(db_session):
    from app.agent_mailbox import _set_request_type
    from app.models import User

    quick = kind(db_session, "Quick", first_response_minutes=10, fulfilment_days=1)
    team = create_team(db_session, "Desk")
    ticket = new_ticket(db_session, team, ticket_type=TicketType.SERVICE_REQUEST)
    ticket.triaged_at = NOW
    db_session.add(ticket)
    db_session.commit()
    sla.recalculate_deadlines(db_session, ticket)
    assert ticket.first_response_due_at is not None
    created = ticket.created_at if ticket.created_at.tzinfo else ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.first_response_due_at == created + timedelta(minutes=480)
    from app import agent_mailbox

    original = agent_mailbox._matching_type
    agent_mailbox._matching_type = lambda session, kind_name: quick
    try:
        _set_request_type(db_session, ticket, "forwarding", User(email="a@example.com", display_name="A"))
    finally:
        agent_mailbox._matching_type = original
    assert ticket.first_response_due_at == created + timedelta(minutes=10)
    assert ticket.resolution_due_at == created + timedelta(days=1)


# ---- A major incident is always P1 ------------------------------------------------------------------


def triaged_incident(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    assert triage(client, ticket, category).status_code == 200
    db_session.refresh(ticket)
    return ticket


def test_triaging_as_a_major_incident_gives_p1_whatever_was_chosen(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    response = triage(client, ticket, category, ticket_type="major_incident")  # impact and urgency low/low are sent
    assert response.status_code == 200
    db_session.refresh(ticket)
    assert (ticket.impact, ticket.urgency, ticket.priority) == ("high", "high", "p1")
    assert ticket.first_response_due_at is not None
    [event] = events(db_session, ticket, "triaged")
    assert "P1" in event.detail
    assert events(db_session, ticket, "priority_changed") == []  # the triaged event carries it


def test_triaging_as_a_major_incident_needs_no_impact_or_urgency(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    data = {"ticket_type": "major_incident", "category_id": category.id}
    assert client.post(f"/tickets/{ticket.number}/triage", data=data).status_code == 200
    db_session.refresh(ticket)
    assert ticket.priority == "p1"
    # Any other type still does.
    other = new_ticket(db_session, team)
    assert client.post(f"/tickets/{other.number}/triage", data={"ticket_type": "incident", "category_id": category.id}).status_code == 422


def test_the_triage_form_hides_impact_and_urgency_for_a_major_incident(client, db_session):
    team = create_team(db_session, "Service Desk")
    ticket = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    response = client.get(f"/tickets/{ticket.number}?action=triage")
    assert response.status_code == 200
    assert "Major incidents are always P1" in response.text and "data-has-priority" in response.text


def test_retyping_to_a_major_incident_sets_p1_with_an_event_and_locks_the_priority(client, db_session):
    ticket = triaged_incident(client, db_session)  # low/low: P4
    assert ticket.priority == "p4"
    assert client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "major_incident"}).status_code == 200
    db_session.refresh(ticket)
    assert (ticket.impact, ticket.urgency, ticket.priority) == ("high", "high", "p1")
    assert ticket.resolution_due_at is not None
    created = ticket.created_at if ticket.created_at.tzinfo else ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.resolution_due_at == created + timedelta(minutes=240)
    [event] = events(db_session, ticket, "priority_changed")
    assert event.to_value.startswith("P1")

    refused = client.post(f"/tickets/{ticket.number}/priority", data={"impact": "low", "urgency": "low", "reason": "calmer"})
    assert refused.status_code == 400 and MAJOR_INCIDENT_LOCKED in refused.text
    db_session.refresh(ticket)
    assert ticket.priority == "p1"
    page = client.get(f"/tickets/{ticket.number}").text
    assert "a major incident is always P1" in page and "editing=priority" not in page


def test_retyping_away_from_a_major_incident_keeps_p1_and_unlocks_the_priority(client, db_session):
    ticket = triaged_incident(client, db_session)
    client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "major_incident"})
    assert client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "incident"}).status_code == 200
    db_session.refresh(ticket)
    assert (ticket.impact, ticket.urgency, ticket.priority) == ("high", "high", "p1")
    changed = client.post(f"/tickets/{ticket.number}/priority", data={"impact": "low", "urgency": "low", "reason": "downgraded"})
    assert changed.status_code == 200
    db_session.refresh(ticket)
    assert ticket.priority == "p4"


def test_a_major_incident_already_high_high_changes_no_priority_but_still_has_p1_targets(client, db_session):
    ticket = triaged_incident(client, db_session)
    assert client.post(f"/tickets/{ticket.number}/priority", data={"impact": "high", "urgency": "high", "reason": "big"}).status_code == 200
    before = len(events(db_session, ticket, "priority_changed"))
    client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "major_incident"})
    assert len(events(db_session, ticket, "priority_changed")) == before


# ---- Retyping a service request ---------------------------------------------------------------------


def test_retyping_between_a_service_request_and_an_incident_works_the_deadlines_out_from_the_new_type(client, db_session):
    set_sr(db_session, "60", "2")
    ticket = triaged_incident(client, db_session)  # P4: 480 minutes to first response
    created = ticket.created_at if ticket.created_at.tzinfo else ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.first_response_due_at == created + timedelta(minutes=480)
    client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "service_request"})
    db_session.refresh(ticket)
    assert ticket.first_response_due_at == created + timedelta(minutes=60)
    assert ticket.resolution_due_at == created + timedelta(days=2)
    # Back to an incident: it asks for the impact and urgency (#423), and the targets come from the priority again.
    assert client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "incident", "impact": "low", "urgency": "low"}).status_code == 200
    db_session.refresh(ticket)
    assert ticket.first_response_due_at == created + timedelta(minutes=480)


# ---- Admin: the kind of request's targets, and the settings -----------------------------------------


def test_the_request_type_editor_saves_validates_and_clears_the_two_targets(client, db_session):
    admin(client, db_session)
    base = {"name": "Laptop", "approval_group_id": "", "pass_percent": ""}
    created = client.post("/admin/request-types", data={**base, "first_response_minutes": "60", "fulfilment_days": "3"}, follow_redirects=False)
    assert created.status_code == 303
    laptop = db_session.exec(select(RequestType).where(RequestType.name == "Laptop")).one()
    assert (laptop.first_response_minutes, laptop.fulfilment_days) == (60, 3)

    page = client.get(f"/admin/request-types?type={laptop.id}").text
    assert 'name="first_response_minutes"' in page and 'value="60"' in page and 'value="3"' in page

    for bad in ({"first_response_minutes": "0"}, {"first_response_minutes": "x"}, {"fulfilment_days": "0"}, {"fulfilment_days": "99999"}, {"first_response_minutes": "9999999"}):
        refused = client.post(f"/admin/request-types/{laptop.id}", data={**base, **bad}, follow_redirects=False)
        assert refused.status_code in (400, 422), bad
    db_session.expire_all()
    laptop = db_session.get(RequestType, laptop.id)
    assert (laptop.first_response_minutes, laptop.fulfilment_days) == (60, 3)

    saved = client.post(f"/admin/request-types/{laptop.id}", data={**base, "first_response_minutes": "", "fulfilment_days": ""}, follow_redirects=False)
    assert saved.status_code == 303
    db_session.expire_all()
    laptop = db_session.get(RequestType, laptop.id)
    assert (laptop.first_response_minutes, laptop.fulfilment_days) == (None, None)


def test_the_service_request_settings_take_whole_numbers_or_blank(client, db_session):
    admin(client, db_session)

    def save(key, value):
        return client.post("/admin/settings", data={"key": key, "value": value}, follow_redirects=False).status_code

    assert save(SR_FIRST_RESPONSE_MINUTES, "120") == 303
    assert save(SR_FIRST_RESPONSE_MINUTES, "") == 303
    assert save(SR_FIRST_RESPONSE_MINUTES, "0") != 303
    assert save(SR_FULFILMENT_DAYS, "7") == 303
    assert save(SR_FULFILMENT_DAYS, "") == 303
    assert save(SR_FULFILMENT_DAYS, "0") != 303
    assert save(SR_FULFILMENT_DAYS, "x") != 303


def test_create_request_type_refuses_out_of_range_targets(db_session):
    with pytest.raises(RequestTypeError):
        create_request_type(db_session, "Bad", "", None, 51, first_response_minutes=0)
    with pytest.raises(RequestTypeError):
        create_request_type(db_session, "Bad", "", None, 51, fulfilment_days=4000)
