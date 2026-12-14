"""An agent stops a mailbox change that is on, or cancels one that has not started, from the ticket page's mailbox card (#517, part 1):
the requester's own effect (app/mailbox_changes.py), a required reason on the event and in the audit log, a confirm step, and the
same refusals. Exchange is the FakeExecutor; the people are the local directory."""

from datetime import timedelta

import pytest
from sqlmodel import select

from app import mailbox_changes
from app.models import AuditLog, Message, TicketStatus, User, UserRole
from app.outbox import MAILBOX_CHANGE
from tests.conftest import login_as
from tests.test_agent_mailbox import JANE, REQUESTER, changes_of, events_of, fake_exchange, world  # noqa: F401  (fixtures and helpers)
from tests.test_mailbox_changes import mails, now, reload, run
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)

REASON = "Wrong person: the owner rang IT to say it was not them"


def make(db_session, ticket, starts_in=timedelta(hours=2), lasts=timedelta(hours=8), kind="forwarding", target=JANE):
    start = now() + starts_in
    change = mailbox_changes.create_mailbox_change(
        db_session, ticket, kind=kind, owner_address=REQUESTER, target_address=target, starts_at=start, ends_at=start + lasts,
        created_by=REQUESTER, owner_object_id="OID-OWNER", target_object_id="OID-" + target,
    )
    db_session.commit()
    return change


def turn_on(db_session, change):
    run(db_session, change.starts_at + timedelta(minutes=1))
    change = reload(db_session, change)
    assert change.state == "active"
    return change


def audits(db_session, change):
    db_session.expire_all()
    return [a for a in db_session.exec(select(AuditLog).where(AuditLog.entity_type == "mailbox_change", AuditLog.entity_id == change.id)).all()]


def post(client, world, path, reason=REASON):
    return client.post(f"/tickets/{world.ticket.number}/mailbox/{path}", data={"reason": reason})


# ---- Stop now -----------------------------------------------------------------------------------------------------------------


def test_the_chip_and_the_confirm_question_show_only_for_a_change_that_is_on(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket)
    page = client.get(f"/tickets/{world.ticket.number}").text
    assert "?action=mbx_stop" not in page and "?action=mbx_drop" in page  # scheduled: Cancel only
    turn_on(db_session, change)
    page = client.get(f"/tickets/{world.ticket.number}").text
    assert "?action=mbx_drop" not in page and "?action=mbx_stop" in page
    card = client.get(f"/tickets/{world.ticket.number}?action=mbx_stop").text
    assert "Stop forwarding of Alex Owner&#39;s mail to Jane Friend now?" in card and "Yes, stop it now" in card and "required" in card


def test_stop_now_brings_the_end_forward_records_event_and_audit_and_the_worker_removes_it(client, db_session, world, dev_mail, fake_exchange):
    change = turn_on(db_session, make(db_session, world.ticket))
    assert post(client, world, "stop").status_code == 200
    change = reload(db_session, change)
    assert change.state == "active" and change.ends_at <= now()
    [event] = events_of(db_session, world.ticket, "mailbox_change_stopped_early")
    assert event.actor_email == world.agent.email and REASON in event.detail and "agent" in event.detail
    assert any(a.actor_email == world.agent.email and a.action == "stop_now" and REASON in a.detail for a in audits(db_session, change))
    run(db_session, now() + timedelta(minutes=1))
    assert reload(db_session, change).state == "ended" and not fake_exchange.holds(change)
    assert len(mails(db_session, MAILBOX_CHANGE)) >= 2  # started and stopped, to the other person and the owner or requester


def test_stop_now_needs_a_reason(client, db_session, world, dev_mail):
    change = turn_on(db_session, make(db_session, world.ticket))
    before = change.ends_at
    response = post(client, world, "stop", reason="   ")
    assert response.status_code == 400 and "Say why" in response.text
    assert reload(db_session, change).ends_at == before and not events_of(db_session, world.ticket, "mailbox_change_stopped_early")


def test_stop_now_is_refused_unless_the_change_is_on(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket)  # scheduled
    response = post(client, world, "stop")
    assert response.status_code == 400
    assert reload(db_session, change).state == "scheduled" and not events_of(db_session, world.ticket, "mailbox_change_stopped_early")


def test_stop_now_stops_every_change_that_is_on_for_the_request(client, db_session, world, dev_mail):
    first = make(db_session, world.ticket, kind="full_access")
    second = make(db_session, world.ticket, kind="send_as")
    run(db_session, first.starts_at + timedelta(minutes=1))
    first, second = reload(db_session, first, second)
    assert first.state == second.state == "active"
    assert post(client, world, "stop").status_code == 200
    first, second = reload(db_session, first, second)
    assert first.ends_at <= now() and second.ends_at <= now()
    assert len(events_of(db_session, world.ticket, "mailbox_change_stopped_early")) == 2


# ---- Cancel -------------------------------------------------------------------------------------------------------------------


def test_cancel_drops_a_scheduled_change_resolves_the_request_and_tells_the_requester(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket)
    card = client.get(f"/tickets/{world.ticket.number}?action=mbx_drop").text
    assert "Cancel forwarding of Alex Owner&#39;s mail to Jane Friend?" in card and "Yes, cancel it" in card
    assert post(client, world, "drop").status_code == 200
    change = reload(db_session, change)
    assert change.state == "cancelled"
    [event] = events_of(db_session, world.ticket, "mailbox_change_cancelled")
    assert event.actor_email == world.agent.email and REASON in event.detail
    assert any(a.actor_email == world.agent.email and a.action == "cancelled" and REASON in a.detail for a in audits(db_session, change))
    db_session.refresh(world.ticket)
    assert world.ticket.status == TicketStatus.RESOLVED
    texts = [m.body for m in db_session.exec(select(Message).where(Message.ticket_id == world.ticket.id)).all()]
    assert any("cancelled by IT Support" in (t or "") for t in texts)
    assert not any(REASON in (t or "") for t in texts)  # the reason is not for the requester


def test_cancel_needs_a_reason(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket)
    response = post(client, world, "drop", reason="")
    assert response.status_code == 400 and "Say why" in response.text
    assert reload(db_session, change).state == "scheduled"


def test_cancel_is_refused_once_the_start_time_has_come(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket, starts_in=timedelta(minutes=-1), lasts=timedelta(hours=8))
    assert post(client, world, "drop").status_code == 400
    assert reload(db_session, change).state == "scheduled"
    assert "?action=mbx_drop" not in client.get(f"/tickets/{world.ticket.number}").text


def test_cancel_is_refused_while_the_request_waits_for_approval(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket)
    world.ticket.status = TicketStatus.AWAITING_APPROVAL
    db_session.add(world.ticket)
    db_session.commit()
    assert "?action=mbx_drop" not in client.get(f"/tickets/{world.ticket.number}").text
    assert post(client, world, "drop").status_code == 400
    assert reload(db_session, change).state == "scheduled"


def test_cancel_drops_every_change_that_has_not_started(client, db_session, world, dev_mail):
    first = make(db_session, world.ticket, kind="full_access")
    second = make(db_session, world.ticket, kind="send_as")
    assert post(client, world, "drop").status_code == 200
    first, second = reload(db_session, first, second)
    assert first.state == second.state == "cancelled"
    assert len(events_of(db_session, world.ticket, "mailbox_change_cancelled")) == 2


def test_a_resolved_ticket_with_a_change_still_on_can_be_stopped_and_one_not_started_cancelled(client, db_session, world, dev_mail):
    on = turn_on(db_session, make(db_session, world.ticket))
    world.ticket.status = TicketStatus.RESOLVED  # as after a start: the request is resolved, the change still runs
    db_session.add(world.ticket)
    db_session.commit()
    assert post(client, world, "stop").status_code == 200
    assert reload(db_session, on).ends_at <= now()
    later_change = make(db_session, world.ticket, starts_in=timedelta(days=1), target="bee@example.com")
    assert post(client, world, "drop").status_code == 200
    assert reload(db_session, later_change).state == "cancelled"
    db_session.refresh(world.ticket)
    assert world.ticket.status == TicketStatus.RESOLVED


# ---- Who may ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["stop", "drop"])
def test_an_agent_who_cannot_work_the_ticket_and_the_requester_are_refused(client, db_session, world, dev_mail, path):
    change = turn_on(db_session, make(db_session, world.ticket)) if path == "stop" else make(db_session, world.ticket)
    state = change.state
    outsider = User(email="other-agent@example.com", display_name="Other", role=UserRole.AGENT)  # an agent of no team
    db_session.add(outsider)
    db_session.commit()
    login_as(client, outsider.email)
    assert post(client, world, path).status_code in (403, 404)
    login_as(client, REQUESTER)
    assert post(client, world, path).status_code in (302, 303, 401, 403, 404)
    assert reload(db_session, change).state == state
    assert not events_of(db_session, world.ticket, "mailbox_change_stopped_early") and not events_of(db_session, world.ticket, "mailbox_change_cancelled")
