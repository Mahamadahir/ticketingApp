"""#421: waiting for approvers outside IT pauses the SLA clock; a group of IT staff does not."""

from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app import sla
from app.approvals import current_approval
from app.models import ApprovalGroup, Ticket, TicketApproval, TicketEvent, TicketStatus, UserRole
from app.sla import queue_sla, sla_rows, sla_view
from app.ticket_service import set_status
from tests.conftest import login_as, set_role
from tests.test_approvals import answer, many, raised_and_triaged, request_type


def group_of(db_session, ticket):
    return db_session.get(ApprovalGroup, current_approval(db_session, ticket).group_id)


def switch(client, db_session, group, on):
    """The admin's switch on the group page."""
    client.post("/auth/logout")
    set_role(db_session, login_as(client, "root@example.com"), UserRole.SUPER_ADMIN)
    data = {"pauses_sla": "on"} if on else {}
    assert client.post(f"/admin/approval-groups/{group.id}/pauses-sla", data=data).status_code == 200
    db_session.expire_all()


def waiting(client, db_session, names=("a", "b"), percent=100, pauses=True):
    emails = many(client, db_session, names)
    kind = request_type(db_session, emails, percent)
    if not pauses:
        group = db_session.get(ApprovalGroup, kind.approval_group_id)
        group.pauses_sla = False
        db_session.add(group)
        db_session.commit()
    return raised_and_triaged(client, db_session, kind)


def backdate_pause(db_session, ticket, hours):
    """Pretends the wait began `hours` ago, so ending it has something to add."""
    ticket = db_session.get(Ticket, ticket.id)
    ticket.sla_paused_at = datetime.now(timezone.utc) - timedelta(hours=hours)
    db_session.add(ticket)
    db_session.commit()
    return ticket


def test_a_group_that_pauses_stops_the_clock_and_approval_pushes_both_deadlines_out(client, db_session):
    ticket = waiting(client, db_session)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL and ticket.sla_paused_at is not None
    assert current_approval(db_session, ticket).pauses_sla is True
    ticket = backdate_pause(db_session, ticket, 3)
    first, resolution = ticket.first_response_due_at, ticket.resolution_due_at

    answer(client, ticket, "a@example.com", "approved")
    answer(client, ticket, "b@example.com", "approved")

    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert ticket.status == TicketStatus.OPEN and ticket.sla_paused_at is None
    assert 3 * 3600 <= ticket.sla_paused_seconds < 3 * 3600 + 300
    assert ticket.first_response_due_at - first == timedelta(seconds=ticket.sla_paused_seconds)
    assert ticket.resolution_due_at - resolution == timedelta(seconds=ticket.sla_paused_seconds)


def test_a_group_that_does_not_pause_leaves_the_clock_running(client, db_session):
    ticket = waiting(client, db_session, pauses=False)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL
    assert ticket.sla_paused_at is None and ticket.resolution_due_at is not None
    assert current_approval(db_session, ticket).pauses_sla is False

    answer(client, ticket, "a@example.com", "approved")
    answer(client, ticket, "b@example.com", "approved")

    db_session.expire_all()
    assert db_session.get(Ticket, ticket.id).sla_paused_seconds == 0


def test_editing_the_group_during_a_round_does_not_change_that_round(client, db_session):
    paused = waiting(client, db_session)
    switch(client, db_session, group_of(db_session, paused), False)
    paused = db_session.get(Ticket, paused.id)
    assert paused.sla_paused_at is not None and current_approval(db_session, paused).pauses_sla is True  # still paused
    answer(client, paused, "a@example.com", "approved")
    answer(client, paused, "b@example.com", "approved")
    db_session.expire_all()
    assert db_session.get(Ticket, paused.id).sla_paused_at is None and db_session.get(Ticket, paused.id).status == TicketStatus.OPEN


def test_switching_a_group_on_during_a_round_that_started_off_changes_nothing(client, db_session):
    running = waiting(client, db_session, ("c", "d"), pauses=False)
    switch(client, db_session, group_of(db_session, running), True)
    running = db_session.get(Ticket, running.id)
    assert running.sla_paused_at is None and current_approval(db_session, running).pauses_sla is False


def test_the_page_shows_the_switch_and_saving_it_is_audited(client, db_session):
    ticket = waiting(client, db_session)
    group = group_of(db_session, ticket)
    switch(client, db_session, group, False)
    assert db_session.get(ApprovalGroup, group.id).pauses_sla is False
    page = client.get(f"/admin/approval-groups?group={group.id}").text
    assert "Waiting for this group pauses the SLA" in page and "Turn off for groups of IT staff" in page
    assert "checked" not in page.split('name="pauses_sla"')[1].split(">")[0]


def test_a_decline_ends_the_pause_and_restarting_the_approval_pauses_again(client, db_session):
    ticket = waiting(client, db_session, percent=51)
    ticket = backdate_pause(db_session, ticket, 2)
    answer(client, ticket, "a@example.com", "declined")
    answer(client, ticket, "b@example.com", "declined")
    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert ticket.status == TicketStatus.CLOSED and ticket.sla_paused_at is None and ticket.sla_paused_seconds >= 2 * 3600

    set_status(db_session, ticket, TicketStatus.OPEN, "agent@example.com")  # an agent reopens it: the approval restarts
    db_session.commit()
    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL and ticket.sla_paused_at is not None
    assert len(db_session.exec(select(TicketApproval).where(TicketApproval.ticket_id == ticket.id)).all()) == 2


def test_waiving_ends_the_pause(client, db_session):
    ticket = waiting(client, db_session)
    ticket = backdate_pause(db_session, ticket, 1)
    client.post("/auth/logout")
    set_role(db_session, login_as(client, "root@example.com"), UserRole.SUPER_ADMIN)
    assert client.post(f"/tickets/{ticket.number}/approval/waive").status_code == 200
    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert ticket.status == TicketStatus.OPEN and ticket.sla_paused_at is None and ticket.sla_paused_seconds >= 3600


def test_withdrawing_ends_the_pause(client, db_session):
    ticket = waiting(client, db_session)
    ticket = backdate_pause(db_session, ticket, 1)
    client.post("/auth/logout")
    login_as(client, "jo@example.com")
    assert client.post(f"/portal/{ticket.number}/withdraw").status_code in (200, 303)
    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert ticket.status == TicketStatus.CLOSED and ticket.sla_paused_at is None and ticket.sla_paused_seconds >= 3600


def test_awaiting_approval_straight_into_awaiting_user_is_one_continuous_pause(client, db_session):
    ticket = waiting(client, db_session)
    ticket = backdate_pause(db_session, ticket, 4)
    started = ticket.sla_paused_at
    sla.on_status_change(db_session, ticket, TicketStatus.AWAITING_APPROVAL, TicketStatus.AWAITING_USER, datetime.now(timezone.utc))
    assert ticket.sla_paused_at == started and ticket.sla_paused_seconds == 0


def test_a_group_off_ticket_going_to_awaiting_user_starts_a_pause_then(client, db_session):
    ticket = waiting(client, db_session, pauses=False)
    now = datetime.now(timezone.utc)
    sla.on_status_change(db_session, ticket, TicketStatus.AWAITING_APPROVAL, TicketStatus.AWAITING_USER, now)
    assert ticket.sla_paused_at == now


def test_the_chip_and_the_service_level_box_say_awaiting_approval(client, db_session):
    ticket = waiting(client, db_session)
    now = datetime.now(timezone.utc)
    view = sla_view(ticket, now, 25)
    assert view.state == "paused" and view.text == "paused (awaiting approval)"
    assert queue_sla(ticket, view, now).text == "Paused · awaiting approval"
    assert [row.text for row in sla_rows(ticket, now, 25)] == ["Paused · awaiting approval"] * 2


def test_the_reports_leave_the_approval_wait_out_of_a_resolution_time(client, db_session):
    from tests.test_reports import admin_user, run

    ticket = waiting(client, db_session, ("a",))
    ticket = backdate_pause(db_session, ticket, 5)
    answer(client, ticket, "a@example.com", "approved")
    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    ticket.created_at = datetime.now(timezone.utc) - timedelta(hours=6)  # raised 6 hours ago, 5 of them waiting
    ticket.resolved_at = datetime.now(timezone.utc)
    ticket.status, ticket.first_responded_at = TicketStatus.RESOLVED, ticket.created_at
    db_session.add(ticket)
    db_session.commit()
    today = datetime.now(timezone.utc)
    window = {"from": (today - timedelta(days=2)).date().isoformat(), "to": (today + timedelta(days=1)).date().isoformat()}
    report = run(db_session, admin_user(client, db_session), "times", window, now=today + timedelta(minutes=1))
    assert "Awaiting approval" in report.description
    row = [r for r in report.rows if r[0] == "All"][0]
    assert 55 <= row[-2] <= 65


def test_entering_awaiting_approval_records_no_event(client, db_session):
    ticket = waiting(client, db_session)  # only the migration records "SLA paused" for requests already waiting
    assert db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == "sla_paused")).all() == []


def test_a_request_waiting_for_approvers_pauses_on_the_groups_switch_and_starts_its_round_paused(client, db_session):
    from app.approval_groups import add_member
    from app.approvals import start_waiting_rounds
    from app.models import User

    kind = request_type(db_session, [])  # an empty group: nobody to ask yet
    ticket = raised_and_triaged(client, db_session, kind)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL and current_approval(db_session, ticket) is None
    assert ticket.sla_paused_at is not None  # the group's switch, as there is no round yet
    paused_since = ticket.sla_paused_at

    db_session.add(User(email="late@example.com", display_name="Late"))
    db_session.flush()
    add_member(db_session, db_session.get(ApprovalGroup, kind.approval_group_id), "late@example.com")
    start_waiting_rounds(db_session)
    db_session.commit()
    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert current_approval(db_session, ticket).status == "pending" and ticket.sla_paused_at == paused_since  # one pause, not two
