"""A problem's Next review date in place of a resolution target (#424): set at triage and retype, cleared on retype away,
the Record a review action, the chip wording, and the two reports."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import select

from app import sla
from app.models import AuditLog, Message, Ticket, TicketStatus, TicketType, User, UserRole
from app.problem_reviews import ReviewError, record_review
from app.settings_store import PROBLEM_REVIEW_DAYS, PROBLEM_REVIEW_MAX_DAYS, REGISTRY, set_setting
from app.sla import dated_rule, queue_sla, review_today, sla_rows, sla_view
from app.ticket_service import set_status
from app.time_zones import end_of_day_utc
from app.triage import change_type
from tests.conftest import create_category, create_team, login_as
from tests.test_reports import NOW as REPORT_NOW, at, admin_user, make_ticket, notes, run
from tests.test_triage import agent, events, new_ticket, triage

ZONE = "Europe/London"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)  # a winter day: London is UTC


def today() -> date:
    return datetime.now(timezone.utc).astimezone(ZoneInfo(ZONE)).date()


def triaged_problem(client, db_session, impact="high", urgency="high"):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    assert triage(client, ticket, category, "problem", impact=impact, urgency=urgency).status_code == 200
    db_session.refresh(ticket)
    return ticket, team, category


def bare_problem(next_review_on, status=TicketStatus.OPEN, **fields):
    ticket = Ticket(
        subject="p", requester_email="r@example.com", type=TicketType.PROBLEM, priority="p3", status=status, triaged_at=NOW,
        created_at=NOW - timedelta(days=3), first_responded_at=NOW - timedelta(days=3), next_review_on=next_review_on, **fields,
    )
    if next_review_on is not None:
        ticket.resolution_due_at = end_of_day_utc(next_review_on, ZONE)
    return ticket


# ---- The settings -----------------------------------------------------------------------------------


def test_the_two_settings_are_in_the_service_level_group_with_the_placeholders():
    assert REGISTRY[PROBLEM_REVIEW_DAYS].default == "14" and REGISTRY[PROBLEM_REVIEW_MAX_DAYS].default == "90"
    assert REGISTRY[PROBLEM_REVIEW_DAYS].group == REGISTRY[PROBLEM_REVIEW_MAX_DAYS].group == REGISTRY["sla_at_risk_percent"].group


# ---- Becoming a problem -------------------------------------------------------------------------------


def test_triage_as_a_problem_sets_the_review_and_the_deadline_is_the_end_of_that_day(client, db_session):
    ticket, *_ = triaged_problem(client, db_session)

    assert ticket.next_review_on == today() + timedelta(days=14)
    assert ticket.resolution_due_at.replace(tzinfo=timezone.utc) == end_of_day_utc(ticket.next_review_on, ZONE)
    created = ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.first_response_due_at.replace(tzinfo=timezone.utc) == created + timedelta(minutes=15)  # P1, from the priority
    assert ticket.priority == "p1"  # impact x urgency still gives the queue order
    [event] = events(db_session, ticket, "review_date_changed")
    assert (event.from_value, event.to_value) == (None, ticket.next_review_on.isoformat())


def test_the_interval_is_a_setting(client, db_session):
    set_setting(db_session, PROBLEM_REVIEW_DAYS, "7")
    db_session.commit()
    ticket, *_ = triaged_problem(client, db_session)
    assert ticket.next_review_on == today() + timedelta(days=7)


def test_retyping_a_problem_to_an_incident_clears_the_date_and_uses_the_priority_targets(client, db_session):
    ticket, *_ = triaged_problem(client, db_session, "medium", "high")  # P2
    review = ticket.next_review_on

    change_type(db_session, ticket, TicketType.INCIDENT, "agent@example.com")
    db_session.commit()
    db_session.refresh(ticket)

    assert ticket.next_review_on is None
    created = ticket.created_at.replace(tzinfo=timezone.utc)
    assert ticket.resolution_due_at.replace(tzinfo=timezone.utc) == created + timedelta(minutes=480)  # P2: 8h
    [_, cleared] = sorted(events(db_session, ticket, "review_date_changed"), key=lambda e: e.id)
    assert (cleared.from_value, cleared.to_value) == (review.isoformat(), None)


def test_retyping_an_incident_to_a_problem_sets_the_date_and_drops_the_resolution_target(client, db_session):
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    ticket = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    triage(client, ticket, category, "incident", impact="medium", urgency="high")
    db_session.refresh(ticket)
    assert ticket.next_review_on is None and ticket.resolution_due_at is not None

    change_type(db_session, ticket, TicketType.PROBLEM, "agent@example.com")
    db_session.commit()
    db_session.refresh(ticket)

    assert ticket.next_review_on == today() + timedelta(days=14)
    assert ticket.resolution_due_at.replace(tzinfo=timezone.utc) == end_of_day_utc(ticket.next_review_on, ZONE)


def test_a_reopened_problem_with_a_spent_date_gets_a_new_one(client, db_session):
    ticket, *_ = triaged_problem(client, db_session)
    ticket.next_review_on = today() - timedelta(days=2)
    db_session.add(ticket)
    db_session.commit()
    set_status(db_session, ticket, TicketStatus.RESOLVED, "agent@example.com", by_resolution=True)
    set_status(db_session, ticket, TicketStatus.OPEN, "agent@example.com")
    db_session.commit()
    db_session.refresh(ticket)
    assert ticket.next_review_on == today() + timedelta(days=14)
    assert ticket.resolution_due_at.replace(tzinfo=timezone.utc) == end_of_day_utc(ticket.next_review_on, ZONE)


# ---- Record a review ------------------------------------------------------------------------------------


def test_the_card_is_prefilled_with_today_plus_the_interval(client, db_session):
    ticket, *_ = triaged_problem(client, db_session)

    page = client.get(f"/tickets/{ticket.number}?action=review")

    assert page.status_code == 200
    assert "Record a review" in page.text
    assert f'value="{today() + timedelta(days=14)}"' in page.text
    assert f'max="{today() + timedelta(days=90)}"' in page.text


def test_a_review_saves_an_internal_note_an_event_an_audit_entry_and_moves_the_deadline(client, db_session):
    ticket, *_ = triaged_problem(client, db_session)
    before = ticket.next_review_on
    chosen = today() + timedelta(days=45)

    response = client.post(f"/tickets/{ticket.number}/review", data={"note": "Vendor fix due in the January update", "next_review_on": chosen.isoformat()})

    assert response.status_code == 200
    db_session.refresh(ticket)
    assert ticket.next_review_on == chosen
    assert ticket.resolution_due_at.replace(tzinfo=timezone.utc) == end_of_day_utc(chosen, ZONE)
    [event] = events(db_session, ticket, "problem_reviewed")
    assert (event.from_value, event.to_value, event.actor_email) == (before.isoformat(), chosen.isoformat(), "agent@example.com")
    [note] = db_session.exec(select(Message).where(Message.ticket_id == ticket.id, Message.body.contains("January update"))).all()
    assert note.visibility.value == "agents_only"
    audit = db_session.exec(select(AuditLog).where(AuditLog.action == "problem_reviewed")).all()
    assert len(audit) == 1 and chosen.isoformat() in audit[0].detail
    assert "Last review" in response.text and "None yet" not in response.text


@pytest.mark.parametrize("offset,why", [(0, "after today"), (-3, "after today"), (91, "at most 90 days")])
def test_a_date_that_is_not_after_today_or_beyond_the_cap_is_refused(client, db_session, offset, why):
    ticket, *_ = triaged_problem(client, db_session)
    before = ticket.next_review_on

    response = client.post(f"/tickets/{ticket.number}/review", data={"note": "Looked", "next_review_on": (today() + timedelta(days=offset)).isoformat()})

    assert why in response.text
    db_session.refresh(ticket)
    assert ticket.next_review_on == before
    assert events(db_session, ticket, "problem_reviewed") == []
    assert db_session.exec(select(Message).where(Message.body.contains("Looked"))).all() == []


def test_the_cap_is_a_setting(client, db_session):
    set_setting(db_session, PROBLEM_REVIEW_MAX_DAYS, "20")
    db_session.commit()
    ticket, *_ = triaged_problem(client, db_session)
    assert "at most 20 days" in client.post(f"/tickets/{ticket.number}/review", data={"note": "x", "next_review_on": (today() + timedelta(days=21)).isoformat()}).text
    assert client.post(f"/tickets/{ticket.number}/review", data={"note": "x", "next_review_on": (today() + timedelta(days=20)).isoformat()}).status_code == 200
    db_session.refresh(ticket)
    assert ticket.next_review_on == today() + timedelta(days=20)


def test_a_note_is_required(client, db_session):
    ticket, *_ = triaged_problem(client, db_session)
    response = client.post(f"/tickets/{ticket.number}/review", data={"note": "   ", "next_review_on": (today() + timedelta(days=5)).isoformat()})
    assert "Say what was found or done" in response.text
    assert events(db_session, ticket, "problem_reviewed") == []


def test_only_an_agent_who_works_the_ticket_may_record_one(client, db_session):
    ticket, team, _ = triaged_problem(client, db_session)
    client.post("/auth/logout")
    other_team = create_team(db_session, "Network")
    agent(client, db_session, member_of=[other_team], email="outsider@example.com")
    data = {"note": "Hello", "next_review_on": (today() + timedelta(days=5)).isoformat()}

    assert client.post(f"/tickets/{ticket.number}/review", data=data).status_code in (403, 404)
    client.post("/auth/logout")
    login_as(client, "requester@example.com")
    assert client.post(f"/tickets/{ticket.number}/review", data=data).status_code in (303, 401, 403, 404)
    db_session.refresh(ticket)
    assert events(db_session, ticket, "problem_reviewed") == []


def test_the_chip_is_offered_only_on_an_open_triaged_problem(client, db_session):
    ticket, team, category = triaged_problem(client, db_session)
    assert "action=review" in client.get(f"/tickets/{ticket.number}").text

    incident = new_ticket(db_session, team)
    triage(client, incident, category, "incident")
    assert "action=review" not in client.get(f"/tickets/{incident.number}").text
    assert "action=review" not in client.get(f"/tickets/{incident.number}?action=review").text  # an invented card opens nothing

    set_status(db_session, ticket, TicketStatus.RESOLVED, "agent@example.com", by_resolution=True)
    db_session.commit()
    assert "action=review" not in client.get(f"/tickets/{ticket.number}").text


def test_record_review_refuses_a_ticket_that_is_not_an_open_problem(db_session):
    team = create_team(db_session, "Desk")
    incident = new_ticket(db_session, team)
    user = User(email="a@example.com", display_name="A", role=UserRole.AGENT)
    db_session.add(user)
    db_session.commit()
    with pytest.raises(ReviewError):
        record_review(db_session, incident, user, "x", (today() + timedelta(days=3)).isoformat())


# ---- Wording ------------------------------------------------------------------------------------------


def chip(db_session, ticket, now=NOW):
    rule = dated_rule(db_session)
    view = sla_view(ticket, now, 25, rule)
    return queue_sla(ticket, view, now), view


@pytest.mark.parametrize(
    "days,text,tone",
    [(3, "Review in 3d", "green"), (2, "Review in 2d", "green"), (1, "Review in 1d", "amber"), (0, "Review due today", "amber"),
     (-2, "Review overdue 2d", "red"), (-1, "Review overdue 1d", "red")],
)
def test_the_chip_says_in_n_days_today_or_overdue_and_is_amber_from_a_day_before(db_session, days, text, tone):
    ticket = bare_problem(NOW.date() + timedelta(days=days))

    shown, view = chip(db_session, ticket)

    assert (shown.text, shown.tone) == (text, tone)
    assert view.which == "review"
    assert "Next review" in shown.title


def test_a_paused_problem_says_paused_and_keeps_its_date(db_session):
    ticket = bare_problem(NOW.date() + timedelta(days=2), status=TicketStatus.AWAITING_USER, sla_paused_at=NOW - timedelta(hours=5))
    due_before = ticket.resolution_due_at

    shown, _ = chip(db_session, ticket)
    ticket.sla_paused_seconds = 5 * 3600  # the wait ends: the clock runs again
    ticket.sla_paused_at = None
    sla.recalculate_deadlines(db_session, ticket)

    assert shown.tone == "blue" and shown.text.startswith("Paused")
    assert ticket.next_review_on == NOW.date() + timedelta(days=2)
    assert ticket.resolution_due_at.replace(tzinfo=timezone.utc) == due_before  # the pause did not move it


def test_the_header_chip_names_the_overdue_review(db_session):
    ticket = bare_problem(NOW.date() - timedelta(days=2))
    view = sla_view(ticket, NOW, 25, dated_rule(db_session))
    assert sla.header_sla(ticket, view, NOW).text == "Review overdue 2d"


def test_the_service_level_card_has_a_next_review_row_instead_of_a_resolution_row(db_session):
    ticket = bare_problem(NOW.date() + timedelta(days=5))
    ticket.first_responded_at = None
    ticket.first_response_due_at = NOW + timedelta(hours=2)

    rows = sla_rows(ticket, NOW, 25, dated_rule(db_session))

    assert [r.label for r in rows] == ["First response", "Next review"]
    assert rows[1].text == "Review in 5d"


def test_a_resolved_problem_is_neither_late_nor_in_time(db_session):
    ticket = bare_problem(NOW.date() - timedelta(days=5), status=TicketStatus.RESOLVED, resolved_at=NOW)
    shown, view = chip(db_session, ticket)
    assert (shown.text, view.state) == ("Resolved", "met")
    assert [r.label for r in sla_rows(ticket, NOW, 25)] == []


def test_the_box_shows_the_next_review_and_the_last_review(client, db_session):
    ticket, *_ = triaged_problem(client, db_session)
    page = client.get(f"/tickets/{ticket.number}").text
    assert "Next review" in page and ticket.next_review_on.isoformat() in page and "None yet" in page
    client.post(f"/tickets/{ticket.number}/review", data={"note": "Checked", "next_review_on": (today() + timedelta(days=3)).isoformat()})
    assert "None yet" not in client.get(f"/tickets/{ticket.number}").text


# ---- Reports -------------------------------------------------------------------------------------------


def test_the_sla_report_leaves_problems_out_of_resolution_figures_but_counts_their_first_response(db_session, client):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    for kind in (TicketType.INCIDENT, TicketType.PROBLEM):
        make_ticket(
            db_session, desk, at("2026-10-05"), priority="p2", ticket_type=kind, status=TicketStatus.RESOLVED,
            first_responded_at=at("2026-10-05", 10, 5), first_response_due_at=at("2026-10-05", 11),
            resolved_at=at("2026-10-06"), resolution_due_at=at("2026-10-05", 18),  # late
        )

    report = run(db_session, admin, "sla")

    row = next(r for r in report.rows if r[0] == "All")
    assert row[2] == 2  # both first responses met
    assert (row[5], row[6]) == (0, 1)  # one resolution counted (the incident's, late), the problem's left out
    assert notes(report)["Left out: problems (measured by review dates)"] == "1"


def test_the_problems_report_shows_next_review_and_counts_overdue_reviews(db_session, client):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    now_day = review_today(db_session, REPORT_NOW)
    make_ticket(db_session, desk, at("2026-10-02"), ticket_type=TicketType.PROBLEM, subject="Late", next_review_on=now_day - timedelta(days=2))
    make_ticket(db_session, desk, at("2026-10-03"), ticket_type=TicketType.PROBLEM, subject="Today", next_review_on=now_day)
    make_ticket(db_session, desk, at("2026-10-04"), ticket_type=TicketType.PROBLEM, subject="Soon", next_review_on=now_day + timedelta(days=4))
    make_ticket(
        db_session, desk, at("2026-10-05"), ticket_type=TicketType.PROBLEM, subject="Waiting", status=TicketStatus.AWAITING_USER,
        next_review_on=now_day - timedelta(days=9), sla_paused_at=at("2026-10-06"),
    )
    make_ticket(db_session, desk, at("2026-10-06"), ticket_type=TicketType.PROBLEM, subject="Done", status=TicketStatus.CLOSED,
                resolved_at=at("2026-10-20"), next_review_on=now_day - timedelta(days=9))

    report = run(db_session, admin, "problems")

    assert report.columns[-2:] == ["Next review", "Review overdue"]
    by_subject = {r[1]: r[-2:] for r in report.rows}
    assert by_subject["Late"] == [(now_day - timedelta(days=2)).isoformat(), "Yes"]
    assert by_subject["Today"] == [now_day.isoformat(), "No"]
    assert by_subject["Soon"][1] == "No"
    assert by_subject["Waiting"][1] == "No"  # paused: its date waits
    assert by_subject["Done"] == [None, None]
    assert notes(report)["Reviews overdue"] == "1"


def test_the_queue_sorts_a_problem_a_lead_day_early_like_its_amber_chip(db_session):
    desk = create_team(db_session, "Desk")
    day = review_today(db_session) + timedelta(days=2)  # amber tomorrow, so it sorts as due about now
    problem = make_ticket(db_session, desk, at("2026-10-05"), priority="p3", ticket_type=TicketType.PROBLEM, next_review_on=day,
                          first_responded_at=at("2026-10-05"), resolution_due_at=end_of_day_utc(day, ZONE))
    incident = make_ticket(db_session, desk, at("2026-10-05"), priority="p3", first_responded_at=at("2026-10-05"),
                           resolution_due_at=end_of_day_utc(day, ZONE) - timedelta(hours=20))
    order = db_session.exec(select(Ticket).order_by(*sla.breach_order(5))).all()
    assert [t.id for t in order[:2]] == [problem.id, incident.id]  # end of day minus 24h is earlier than the incident's minus 20h
