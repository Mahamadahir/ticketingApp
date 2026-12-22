"""#372: Due date, Required by and Kind of request belong to service requests only; incidents, major incidents and problems
are measured by impact x urgency, and may be Scheduled for a day (`Ticket.scheduled_for`, never an SLA target) with the SLA
clock paused meanwhile; one capitalised label per ticket type."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import select

from app import required_by, sla
from app.due_today import wake_scheduled_tickets
from app.models import TICKET_TYPE_LABELS, Ticket, TicketEvent, TicketStatus, TicketType
from app.required_by import RequiredByError, parse_required_by, set_due, set_required_by
from app.settings_store import DEFAULT_TIME_ZONE, set_setting
from app.sla import Level
from app.ticket_service import ScheduledNeedsDate, set_status
from app.ticket_types import pauses_sla, scheduled_date, takes_due_date
from app.triage import change_type
from tests.conftest import create_category, create_team, freeze_now
from tests.test_message_channel_migration import rows, scratch  # noqa: F401  (scratch is a fixture)
from tests.test_reports import admin_user, at, make_ticket, notes, run, table
from tests.test_request_types import make
from tests.test_triage import agent, events, new_ticket

SR, INC, MI, PRB = TicketType.SERVICE_REQUEST, TicketType.INCIDENT, TicketType.MAJOR_INCIDENT, TicketType.PROBLEM
NOT_SR = [INC, MI, PRB]
P3_RESOLUTION = timedelta(minutes=4320)  # the placeholder P3 target (app/settings_store.py)


@pytest.fixture(autouse=True)
def utc_default_zone(db_session):
    set_setting(db_session, DEFAULT_TIME_ZONE, "UTC")
    db_session.commit()


def day(offset):
    return (datetime.now(timezone.utc).date() + timedelta(days=offset)).isoformat()


def worked(db_session, team, ticket_type=INC, status=TicketStatus.OPEN, impact=Level.HIGH, urgency=Level.LOW, **fields):
    """A triaged ticket in the team with its deadlines (P3 for high impact, low urgency)."""
    ticket = new_ticket(db_session, team, ticket_type=ticket_type)
    ticket.triaged_at, ticket.status = datetime.now(timezone.utc), status
    for key, value in fields.items():
        setattr(ticket, key, value)
    sla.apply_impact_urgency(db_session, ticket, impact, urgency)
    db_session.add(ticket)
    db_session.commit()
    db_session.refresh(ticket)
    return ticket


def desk(client, db_session):
    team = create_team(db_session, "Service Desk")
    agent(client, db_session, member_of=[team])
    return team


def aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ---- The rules in one place --------------------------------------------------------------------------


def test_only_a_service_request_takes_a_due_date_and_scheduled_pauses_the_other_types():
    assert [takes_due_date(t) for t in TicketType] == [t == SR for t in TicketType]
    for ticket_type in TicketType:
        assert pauses_sla(ticket_type, TicketStatus.AWAITING_USER)
        assert pauses_sla(ticket_type, TicketStatus.SCHEDULED) == (ticket_type != SR)
        assert not pauses_sla(ticket_type, TicketStatus.OPEN)


# ---- One capitalised label per type ------------------------------------------------------------------


def test_each_type_has_one_capitalised_label():
    assert TICKET_TYPE_LABELS == {
        INC: "Incident", SR: "Service request", MI: "Major incident", PRB: "Problem",
    }
    assert [t.label for t in TicketType] == ["Incident", "Service request", "Major incident", "Problem"]


def test_the_labels_are_capitalised_on_the_triage_form_the_ticket_page_and_the_portal_form(client, db_session):
    team = desk(client, db_session)
    ticket = new_ticket(db_session, team)

    form = client.get(f"/tickets/{ticket.number}?action=triage").text
    for label in ("Incident", "Service request", "Major incident", "Problem"):
        assert f">{label}</option>" in form
    assert ">service request</option>" not in form and ">major incident</option>" not in form

    worked_ticket = worked(db_session, team, MI)
    page = client.get(f"/tickets/{worked_ticket.number}").text
    assert ">Major incident</span>" in page and ">major incident<" not in page
    assert ">Major incident</option>" in client.get(f"/tickets/{worked_ticket.number}?edit=type").text

    portal = client.get("/portal/new").text
    assert ">Major incident</option>" in portal and ">Service request</option>" in portal


def test_the_reports_type_filter_and_breakdown_use_the_labels(client, db_session):
    desk_team = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    make_ticket(db_session, desk_team, at("2026-10-05"), ticket_type=MI)
    make_ticket(db_session, desk_team, at("2026-10-05"), ticket_type=SR)
    report = run(db_session, admin, "volume")
    types = {row[1] for row in report.rows if row[0] == "Type"}
    assert {"Major incident", "Service request"} <= types
    page = client.get("/reports/volume?from=2026-10-01&to=2026-10-31").text
    assert ">Major incident</option>" in page and ">Problem</option>" in page


# ---- The triage form shows and hides what only a service request has ---------------------------------------


def test_the_triage_form_hides_kind_of_request_and_due_unless_the_type_is_a_service_request(client, db_session):
    make(db_session, "Meeting room")
    team = desk(client, db_session)
    incident = new_ticket(db_session, team)
    request = new_ticket(db_session, team, ticket_type=SR)

    page = client.get(f"/tickets/{incident.number}?action=triage").text
    assert '<label data-sr-only hidden>Kind of request' in page
    assert '<div id="triage-dates" data-sr-only hidden>' in page
    assert 'name="due_on" value="" disabled' in page  # a hidden box is never sent
    assert 'triage-type.js' in page  # switching the Type shows and hides them straight away

    page = client.get(f"/tickets/{request.number}?action=triage").text
    assert '<label data-sr-only >Kind of request' in page
    assert '<div id="triage-dates" data-sr-only >' in page
    assert 'name="due_on" value="" disabled' not in page


def test_the_htmx_redraws_follow_the_type_in_the_form(client, db_session):
    team = desk(client, db_session)
    ticket = new_ticket(db_session, team)

    hidden = client.get("/tickets/triage-dates", params={"number": ticket.number, "ticket_type": "incident"}).text
    assert '<div id="triage-dates" data-sr-only hidden>' in hidden and "disabled" in hidden
    shown = client.get("/tickets/triage-dates", params={"number": ticket.number, "ticket_type": "service_request"}).text
    assert '<div id="triage-dates" data-sr-only >' in shown and "disabled" not in shown

    subs = client.get("/tickets/triage-subrequests", params={"number": ticket.number, "ticket_type": "problem"}).text
    assert 'id="triage-subrequests" data-sr-only hidden' in subs


def test_the_ticket_page_shows_due_and_required_by_only_on_a_service_request(client, db_session):
    team = desk(client, db_session)
    request = worked(db_session, team, SR, due_on=datetime.now(timezone.utc).date() + timedelta(days=5))
    incident = worked(db_session, team, INC)

    assert "<dt>Due<small" in client.get(f"/tickets/{request.number}").text  # a set Due date has its rule under the label (#441)
    page = client.get(f"/tickets/{incident.number}").text
    assert "<dt>Due" not in page and "<dt>Due</dt>" not in page and "<dt>Required by</dt>" not in page
    assert "Scheduled needs a date: Due" not in client.get(f"/tickets/{incident.number}?edit=status").text
    assert "Scheduled for" in client.get(f"/tickets/{incident.number}?edit=status").text


# ---- The backend refuses a Due date on any other type ------------------------------------------------


@pytest.mark.parametrize("ticket_type", NOT_SR)
def test_set_due_and_set_required_by_refuse_other_types(db_session, ticket_type):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, ticket_type)
    with pytest.raises(RequiredByError, match="Only a service request"):
        set_due(db_session, ticket, datetime.now(timezone.utc).date() + timedelta(days=4), "because", "agent@example.com")
    with pytest.raises(RequiredByError, match="Only a service request"):
        set_required_by(db_session, ticket, datetime.now(timezone.utc).date() + timedelta(days=4), "agent@example.com")
    assert ticket.due_on is None and ticket.required_by is None


def test_a_service_request_still_takes_a_due_date_and_it_is_the_target(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, SR)
    target = datetime.now(timezone.utc).date() + timedelta(days=4)
    assert set_due(db_session, ticket, target, None, "agent@example.com")
    assert ticket.due_on == target
    assert aware(ticket.resolution_due_at) == datetime(target.year, target.month, target.day, tzinfo=timezone.utc) + timedelta(days=1)


def test_the_due_route_and_the_triage_form_refuse_a_due_date_on_an_incident(client, db_session):
    team = desk(client, db_session)
    category = create_category(db_session, team, "Hardware")
    incident = worked(db_session, team, INC)
    assert client.post(f"/tickets/{incident.number}/due", data={"due_on": day(4), "due_reason": "x"}).status_code == 403
    db_session.refresh(incident)
    assert incident.due_on is None

    untriaged = new_ticket(db_session, team)
    response = client.post(
        f"/tickets/{untriaged.number}/triage",
        data={"ticket_type": "incident", "impact": "low", "urgency": "low", "category_id": category.id, "due_on": day(4)},
    )
    assert response.status_code == 400 and "Only a service request has a Due date" in response.text
    db_session.refresh(untriaged)
    assert untriaged.triaged_at is None and untriaged.due_on is None  # nothing was half done

    response = client.post(
        f"/tickets/{untriaged.number}/triage",
        data={"ticket_type": "service_request", "impact": "low", "urgency": "low", "category_id": category.id, "due_on": day(4)},
    )
    assert response.status_code == 200
    db_session.refresh(untriaged)
    assert untriaged.due_on.isoformat() == day(4)


def test_a_due_date_typed_on_a_status_path_is_never_stored_as_a_due_date_on_an_incident(client, db_session):
    team = desk(client, db_session)
    incident = worked(db_session, team, INC)
    for path, data in (
        ("status", {"status": "scheduled", "due_on": day(4), "due_reason": "User busy"}),
    ):
        assert client.post(f"/tickets/{incident.number}/{path}", data=data).status_code == 200
    db_session.refresh(incident)
    assert incident.due_on is None and incident.scheduled_for.isoformat() == day(4)
    # The preview of an email that sets Scheduled refuses a missing date with the right words.
    other = worked(db_session, team, INC)
    response = client.post(f"/tickets/{other.number}/email/preview", data={"body": "Booked", "next_status": "scheduled"})
    assert response.status_code == 400 and "Scheduled for" in response.text


def test_an_old_due_date_on_an_incident_is_not_a_target(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, INC)
    ticket.due_on = datetime.now(timezone.utc).date() + timedelta(days=1)  # as if left by an old version
    sla.recalculate_deadlines(db_session, ticket)
    assert not sla.due_date_is_target(ticket)
    assert aware(ticket.resolution_due_at) == aware(ticket.created_at) + P3_RESOLUTION


# ---- Retyping away from a service request ------------------------------------------------------------


def test_retyping_a_service_request_clears_due_and_required_by_with_events(client, db_session):
    request_type = make(db_session, "Meeting room")
    request_type.offers_required_by = True
    db_session.add(request_type)
    db_session.commit()
    team = desk(client, db_session)
    ticket = worked(
        db_session, team, SR, request_type_id=request_type.id,
        required_by=datetime.now(timezone.utc).date() + timedelta(days=9),
        due_on=datetime.now(timezone.utc).date() + timedelta(days=8),
    )
    sla.recalculate_deadlines(db_session, ticket)
    db_session.commit()
    assert aware(ticket.resolution_due_at) > aware(ticket.created_at) + P3_RESOLUTION + timedelta(days=3)

    assert client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "incident", "impact": "medium", "urgency": "medium"}).status_code == 200

    db_session.refresh(ticket)
    assert ticket.type == INC and ticket.due_on is None and ticket.required_by is None and ticket.request_type_id is None
    [due] = events(db_session, ticket, "due_changed")
    [required] = events(db_session, ticket, "required_by_changed")
    assert due.to_value is None and "no longer a service request" in due.detail
    assert required.to_value is None and "no longer a service request" in required.detail
    assert aware(ticket.resolution_due_at) == aware(ticket.created_at) + P3_RESOLUTION  # measured by its priority again


def test_retyping_a_scheduled_service_request_keeps_its_day_and_pauses_the_clock(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, SR, due_on=datetime.now(timezone.utc).date() + timedelta(days=3))
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    assert ticket.sla_paused_at is None  # a service request's Scheduled does not pause

    change_type(db_session, ticket, INC, "agent@example.com", sla.Level.LOW, sla.Level.LOW)
    db_session.commit()

    assert ticket.due_on is None and ticket.scheduled_for == datetime.now(timezone.utc).date() + timedelta(days=3)
    assert ticket.sla_paused_at is not None and ticket.scheduled_reason
    change_type(db_session, ticket, SR, "agent@example.com")
    assert ticket.scheduled_for is None and ticket.due_on == datetime.now(timezone.utc).date() + timedelta(days=3)
    assert ticket.sla_paused_at is None  # back to a service request: the Due date is the target


# ---- Scheduled for an incident: a date, a reason, a paused clock --------------------------------------


def schedule(client, ticket, **extra):
    return client.post(f"/tickets/{ticket.number}/status", data={"status": "scheduled", **extra})


@pytest.mark.parametrize("ticket_type", NOT_SR)
def test_scheduling_needs_a_date_and_a_reason(client, db_session, ticket_type):
    team = desk(client, db_session)
    ticket = worked(db_session, team, ticket_type)

    no_date = schedule(client, ticket, due_reason="User busy until Friday")
    assert no_date.status_code == 400 and "Scheduled for" in no_date.text
    no_reason = schedule(client, ticket, due_on=day(3))
    assert no_reason.status_code == 400 and "Say why" in no_reason.text
    past = schedule(client, ticket, due_on=day(-1), due_reason="x")
    assert past.status_code == 400 and "already past" in past.text
    db_session.refresh(ticket)
    assert ticket.status == TicketStatus.OPEN and ticket.sla_paused_at is None

    assert schedule(client, ticket, due_on=day(3), due_reason="User busy until Friday; OWA meanwhile").status_code == 200
    db_session.refresh(ticket)
    assert ticket.status == TicketStatus.SCHEDULED
    assert ticket.scheduled_for.isoformat() == day(3) and ticket.scheduled_reason == "User busy until Friday; OWA meanwhile"
    assert ticket.due_on is None  # never a Due date
    assert ticket.sla_paused_at is not None
    [event] = events(db_session, ticket, "scheduled_for_changed")
    assert event.to_value == day(3) and event.detail == "User busy until Friday; OWA meanwhile"
    assert scheduled_date(ticket).isoformat() == day(3)


def test_set_status_alone_refuses_scheduled_without_a_date_for_every_type(db_session):
    team = create_team(db_session, "Desk")
    for ticket_type in TicketType:
        ticket = worked(db_session, team, ticket_type)
        with pytest.raises(ScheduledNeedsDate):
            set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")


def test_the_clock_pauses_while_scheduled_and_the_deadline_moves_by_the_paused_time(client, db_session):
    team = desk(client, db_session)
    ticket = worked(db_session, team, INC)
    created = aware(ticket.created_at)
    before = aware(ticket.resolution_due_at)
    assert before == created + P3_RESOLUTION

    schedule(client, ticket, due_on=day(3), due_reason="User busy")
    db_session.refresh(ticket)
    assert sla.sla_view(ticket, datetime.now(timezone.utc), 25).state == "paused"
    row = {r.label: r for r in sla.sla_rows(ticket, datetime.now(timezone.utc), 25)}["Resolution"]
    assert row.text == "Paused" and row.title == f"Paused · scheduled for {datetime.fromisoformat(day(3)):%d %b %Y}"
    assert sla.queue_sla(ticket, sla.sla_view(ticket, datetime.now(timezone.utc), 25), datetime.now(timezone.utc)).text == row.title

    ticket.sla_paused_at -= timedelta(days=3)  # as if it had been Scheduled for three days
    db_session.add(ticket)
    db_session.commit()
    woken = wake_scheduled_tickets(db_session, datetime.now(timezone.utc) + timedelta(days=4))

    assert woken == 1
    db_session.refresh(ticket)
    assert ticket.status == TicketStatus.OPEN and ticket.sla_paused_at is None
    assert 3 * 86400 <= ticket.sla_paused_seconds < 3 * 86400 + 120
    assert aware(ticket.resolution_due_at) == created + P3_RESOLUTION + timedelta(seconds=ticket.sla_paused_seconds)
    assert ticket.scheduled_for is None and ticket.scheduled_reason is None  # cleared when it leaves Scheduled
    assert sla.sla_view(ticket, datetime.now(timezone.utc), 25).state == "ok"


def test_the_wake_up_follows_the_scheduled_for_date_and_not_before(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, PRB, scheduled_for=datetime.now(timezone.utc).date() + timedelta(days=3), scheduled_reason="x")
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    db_session.commit()
    assert wake_scheduled_tickets(db_session, datetime.now(timezone.utc) + timedelta(days=1)) == 0
    assert wake_scheduled_tickets(db_session, datetime.now(timezone.utc) + timedelta(days=4)) == 1


def test_leaving_scheduled_for_another_status_clears_the_date_and_resumes_the_clock(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, INC, scheduled_for=datetime.now(timezone.utc).date() + timedelta(days=3), scheduled_reason="x")
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    ticket.sla_paused_at -= timedelta(hours=5)
    set_status(db_session, ticket, TicketStatus.IN_PROGRESS, "agent@example.com")
    assert ticket.scheduled_for is None and ticket.sla_paused_at is None and ticket.sla_paused_seconds >= 5 * 3600


def test_awaiting_user_to_scheduled_stays_one_pause_for_an_incident(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, INC, scheduled_for=datetime.now(timezone.utc).date() + timedelta(days=3), scheduled_reason="x")
    set_status(db_session, ticket, TicketStatus.AWAITING_USER, "agent@example.com")
    ticket.sla_paused_at -= timedelta(hours=2)
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    assert ticket.sla_paused_seconds == 0 and ticket.sla_paused_at is not None  # not ended, not restarted
    ticket.sla_paused_at -= timedelta(hours=1)
    set_status(db_session, ticket, TicketStatus.OPEN, "agent@example.com")
    assert 3 * 3600 <= ticket.sla_paused_seconds < 3 * 3600 + 120


def test_the_pause_after_a_reopen_counts_from_the_restart(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, INC, sla_paused_seconds=3600, scheduled_for=datetime.now(timezone.utc).date() + timedelta(days=3), scheduled_reason="x")
    set_status(db_session, ticket, TicketStatus.RESOLVED, "agent@example.com", by_resolution=True)
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")  # a reopen straight to Scheduled
    restarted = aware(ticket.resolution_restarted_at)
    assert restarted is not None and ticket.sla_paused_at is not None
    ticket.sla_paused_at -= timedelta(days=2)
    set_status(db_session, ticket, TicketStatus.OPEN, "agent@example.com")
    # From the restart: the target plus only the two days since the reopen, not the hour paused before it.
    assert 2 * 86400 <= sla.resolution_paused_seconds(ticket) < 2 * 86400 + 120
    assert aware(ticket.resolution_due_at) == restarted + P3_RESOLUTION + timedelta(seconds=sla.resolution_paused_seconds(ticket))


def test_a_service_request_scheduled_behaves_as_before(client, db_session):
    team = desk(client, db_session)
    ticket = worked(db_session, team, SR)
    response = schedule(client, ticket, due_on=day(3))
    assert response.status_code == 200
    db_session.refresh(ticket)
    assert ticket.status == TicketStatus.SCHEDULED and ticket.due_on.isoformat() == day(3)
    assert ticket.scheduled_for is None and ticket.sla_paused_at is None  # no pause, no Scheduled-for date
    target = ticket.due_on
    assert aware(ticket.resolution_due_at) == datetime(target.year, target.month, target.day, tzinfo=timezone.utc) + timedelta(days=1)
    assert sla.sla_view(ticket, datetime.now(timezone.utc), 25).state != "paused"
    assert client.post(f"/tickets/{ticket.number}/status", data={"status": "scheduled", "due_on": ""}).status_code == 200
    missing = worked(db_session, team, SR)
    assert schedule(client, missing).status_code == 400  # still needs the Due date


def test_the_requester_is_told_the_scheduled_for_day(client, db_session):
    from app.messages import requester_status

    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, INC, scheduled_for=datetime.now(timezone.utc).date() + timedelta(days=3), scheduled_reason="x")
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    status = requester_status(db_session, ticket, "UTC")
    assert status.sentence.startswith("Scheduled for ")


# ---- Reports exclude Scheduled time for incidents ----------------------------------------------------


def test_the_reports_leave_out_scheduled_time_on_an_incident_as_they_do_awaiting_user(db_session, client):
    desk_team = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    # Open 10:00, Scheduled 11:00 to 15:00 (four hours), resolved 18:00: eight hours elapsed, four of them on the clock.
    ticket = make_ticket(db_session, desk_team, at("2026-10-05"), priority="p3", ticket_type=INC,
                         first_responded_at=at("2026-10-05", 10, 30))
    sla.recalculate_deadlines(db_session, ticket)
    sla.on_status_change(db_session, ticket, TicketStatus.OPEN, TicketStatus.SCHEDULED, at("2026-10-05", 11))
    ticket.status = TicketStatus.SCHEDULED
    sla.on_status_change(db_session, ticket, TicketStatus.SCHEDULED, TicketStatus.OPEN, at("2026-10-05", 15))
    ticket.status, ticket.resolved_at = TicketStatus.RESOLVED, at("2026-10-05", 18)
    db_session.add(ticket)
    db_session.commit()
    assert ticket.sla_paused_seconds == 4 * 3600

    times = table(run(db_session, admin, "times"))
    assert times[("Desk", "P3")][3:] == [1, 240.0, 240.0]  # resolution minutes: 480 elapsed less 240 scheduled
    # The deadline moved by the paused time, so the ticket is judged against it, not against created + 72h alone.
    assert aware(ticket.resolution_due_at) == at("2026-10-05") + P3_RESOLUTION + timedelta(hours=4)
    report = run(db_session, admin, "sla")
    assert table(report)[("Desk", "P3")][3:5] == [1, 0]  # resolution: met 1, breached 0
    assert "Scheduled" in report.description and "Scheduled" in run(db_session, admin, "times").description


def test_a_scheduled_incident_is_undecided_in_the_sla_report_not_breached(db_session, client):
    desk_team = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    make_ticket(db_session, desk_team, at("2026-10-05"), priority="p3", status=TicketStatus.SCHEDULED, ticket_type=INC,
                sla_paused_at=at("2026-10-06"), resolution_due_at=at("2026-10-06"), first_responded_at=at("2026-10-05", 11),
                first_response_due_at=at("2026-10-05", 14))
    assert notes(run(db_session, admin, "sla"))["Resolution not yet decided (clock running or paused)"] == "1"


# ---- The migration ----------------------------------------------------------------------------------

BEFORE = "a359e1c7d2b4"

SEED = """
INSERT INTO ticket (id, number, subject, type, source, status, requester_email, needs_category_review, is_escalated, reported_at,
                    created_at, updated_at, priority, due_on, required_by, due_set_by_hand, sla_paused_seconds, resolution_due_at) VALUES
 (1,301,'scheduled incident','INCIDENT','PORTAL','SCHEDULED','r@x.com',false,false,now(),'2026-11-20 10:00+00','2026-11-21 10:00+00','p3','2026-12-03',NULL,true,600,'2026-12-04 00:00+00'),
 (2,302,'open incident with a due date','PROBLEM','PORTAL','OPEN','r@x.com',false,false,now(),'2026-11-20 10:00+00','2026-11-21 10:00+00','p2','2026-12-03',NULL,true,0,'2026-12-04 00:00+00'),
 (3,303,'a service request','SERVICE_REQUEST','PORTAL','OPEN','r@x.com',false,false,now(),'2026-11-20 10:00+00','2026-11-21 10:00+00','p2','2026-12-03','2026-12-04',false,0,'2026-12-04 00:00+00'),
 (4,304,'resolved incident','INCIDENT','PORTAL','RESOLVED','r@x.com',false,false,now(),'2026-11-20 10:00+00','2026-11-21 10:00+00','p2','2026-12-03',NULL,true,0,'2026-12-04 00:00+00'),
 (5,305,'incident without one','INCIDENT','PORTAL','OPEN','r@x.com',false,false,now(),'2026-11-20 10:00+00','2026-11-21 10:00+00','p2',NULL,NULL,false,0,'2026-11-20 18:00+00');
INSERT INTO ticketevent (ticket_id, event_type, from_value, to_value, created_at) VALUES (1,'status_changed','open','scheduled','2026-11-21 10:00+00');
"""


def test_existing_incidents_with_a_due_date_are_migrated(scratch):
    alembic, connect = scratch
    alembic("upgrade", BEFORE)
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(SEED)

    alembic("upgrade", "c4d8e1f5a926")  # up to #423 (clears an open service request's priority); #424's problem review dates would move a problem's deadline

    got = {
        row[0]: row[1:] for row in rows(
            connect,
            "SELECT id, due_on::text, scheduled_for::text, required_by::text, sla_paused_at IS NOT NULL, resolution_due_at::text FROM ticket ORDER BY id",
        )
    }
    # Scheduled: the Due date becomes Scheduled for, the clock is paused, the deadline is the priority's (P3 = 72h, plus 600s paused).
    assert got[1] == (None, "2026-12-03", None, True, "2026-11-23 10:10:00+00")
    # Open with a Due date: cleared, deadline from the priority (P2 = 8h after creation).
    assert got[2] == (None, None, None, False, "2026-11-20 18:00:00+00")
    # A service request keeps its dates and deadline (its priority is cleared by #423's migration, with an event).
    assert got[3] == ("2026-12-03", None, "2026-12-04", False, "2026-12-04 00:00:00+00")
    # Resolved: the deadline it was judged against stays.
    assert got[4][4] == "2026-12-04 00:00:00+00"
    assert got[5] == (None, None, None, False, "2026-11-20 18:00:00+00")
    events_ = rows(connect, "SELECT ticket_id, event_type, from_value, to_value FROM ticketevent WHERE event_type <> 'status_changed' ORDER BY ticket_id")
    assert events_ == [(1, "scheduled_for_changed", None, "2026-12-03"), (2, "due_changed", "2026-12-03", None),
        (3, "priority_changed", "P2 (? impact, ? urgency)", None),
    ]

    alembic("downgrade", BEFORE)
    alembic("upgrade", "head")
    alembic("check")


# ---- Review findings ---------------------------------------------------------------------------------


def test_a_pause_started_by_a_retype_counts_from_when_the_ticket_went_into_scheduled(db_session):
    team = create_team(db_session, "Desk")
    ticket = worked(db_session, team, SR, due_on=datetime.now(timezone.utc).date() + timedelta(days=9))
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    entered = datetime.now(timezone.utc) - timedelta(days=5)
    event = db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == "status_changed")).one()
    event.created_at = entered
    db_session.add(event)
    db_session.commit()

    change_type(db_session, ticket, INC, "agent@example.com", sla.Level.LOW, sla.Level.LOW)

    assert abs((aware(ticket.sla_paused_at) - entered).total_seconds()) < 1  # not the moment of the retype


def test_moving_the_scheduled_for_date_needs_a_fresh_reason(client, db_session):
    team = desk(client, db_session)
    ticket = worked(db_session, team, INC)
    assert schedule(client, ticket, due_on=day(3), due_reason="User on holiday").status_code == 200
    # Choosing Scheduled again with the same date keeps the reason; a new date without one is refused.
    assert schedule(client, ticket, due_on=day(3)).status_code == 200
    moved = schedule(client, ticket, due_on=day(5))
    assert moved.status_code == 400 and "why the Scheduled for date is being moved" in moved.text
    ok = schedule(client, ticket, due_on=day(5), due_reason="Back a day later")
    assert ok.status_code == 200
    db_session.refresh(ticket)
    assert ticket.scheduled_for.isoformat() == day(5) and ticket.scheduled_reason == "Back a day later"
    [first, second] = events(db_session, ticket, "scheduled_for_changed")
    assert second.from_value == day(3) and second.detail == "Back a day later"


# Scheduled for today: the change is refused only once the morning (07:00 by default) has started where the requester is.
@pytest.mark.parametrize(
    "zone, moment, started",
    [
        ("UTC", "2026-12-15T00:30", False),
        ("UTC", "2026-12-15T05:30", False),
        ("UTC", "2026-12-15T06:59", False),
        ("UTC", "2026-12-15T07:00", True),
        ("UTC", "2026-12-15T23:30", True),
        ("Europe/London", "2026-07-15T00:30", False),
        ("Europe/London", "2026-07-15T05:30", False),
        ("Europe/London", "2026-07-15T06:00", True),  # 07:00 BST
        ("Europe/London", "2026-07-15T23:30", False),  # already 00:30 on the 16th
    ],
)
def test_a_scheduled_incident_cannot_become_a_service_request_on_a_day_that_has_started(
    client, db_session, monkeypatch, zone, moment, started
):
    set_setting(db_session, DEFAULT_TIME_ZONE, zone)
    db_session.commit()
    now = datetime.fromisoformat(f"{moment}+00:00")
    freeze_now(monkeypatch, now, required_by)
    today = now.astimezone(ZoneInfo(zone)).date()
    team = desk(client, db_session)
    ticket = worked(db_session, team, INC, scheduled_for=today, scheduled_reason="x")
    set_status(db_session, ticket, TicketStatus.SCHEDULED, "agent@example.com")
    db_session.commit()

    response = client.post(f"/tickets/{ticket.number}/type", data={"ticket_type": "service_request"})

    db_session.refresh(ticket)
    if started:
        assert response.status_code == 400 and "Take the ticket out of Scheduled" in response.text
        assert ticket.type == INC and ticket.due_on is None and ticket.sla_paused_at is not None
    else:
        assert response.status_code == 200
        assert ticket.type == SR and ticket.due_on == today
