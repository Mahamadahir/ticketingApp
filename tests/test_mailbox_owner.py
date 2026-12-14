"""The owner of a mailbox (#517, part 2): told at set-up how to stop it (decision 2), able to Stop now / Cancel from their own portal page
when someone else asked (decision 3), and pickable on the agent's Set up mailbox change card (decision 4). Exchange is the FakeExecutor;
the people are the local directory (an object id is `local-<id>`)."""

import dataclasses
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app import agent_mailbox, mailbox_changes, people_directory
from app.models import AuditLog, Message, TicketStatus
from app.outbox import MAILBOX_CHANGE
from app.settings_store import MAILBOX_TARGET_BLOCKLIST, set_setting
from tests.conftest import login_as
from tests.test_agent_mailbox import BEE, JANE, REQUESTER, changes_of, events_of, fake_exchange, form, oid, setup, world  # noqa: F401
from tests.test_mailbox_changes import mails, now, reload, request_ticket, run
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)


def owner_mails(db_session, address):
    return [m for m in mails(db_session, MAILBOX_CHANGE) if m.to_address == address]


def make(db_session, ticket, owner=BEE, kind="forwarding", target=JANE, starts_in=timedelta(hours=2), lasts=timedelta(hours=8)):
    start = now() + starts_in
    change = mailbox_changes.create_mailbox_change(
        db_session, ticket, kind=kind, owner_address=owner, target_address=target, starts_at=start, ends_at=start + lasts, created_by=REQUESTER,
        owner_object_id="OID-" + owner, target_object_id="OID-" + target,
    )
    db_session.commit()
    return change


# ---- Decision 4: the owner picker on the agent card -------------------------------------------------------------------------


def test_the_card_starts_with_the_requester_and_has_the_picker(client, db_session, world):
    card = client.get(f"/tickets/{world.ticket.number}?action=mailbox&kind=forwarding").text
    assert "Alex Owner" in card and 'name="owner_object_id"' in card and "Whose mailbox is it?" in card
    assert "(not the requester)" not in card


def test_a_picked_owner_gets_the_change_and_the_requester_stays_the_requester(client, db_session, world, dev_mail):
    assert setup(client, world, owner_object_id=oid(world.bee)).status_code == 200
    (change,) = changes_of(db_session, world.ticket)
    assert (change.owner_address, change.target_address) == (BEE, JANE)
    assert change.owner_object_id == oid(world.bee)
    db_session.refresh(world.ticket)
    assert world.ticket.requester_email == REQUESTER  # the ticket is still the requester's
    [event] = events_of(db_session, world.ticket, agent_mailbox.EVENT_CONFIRMED)
    assert event.actor_email == world.agent.email  # the agent's note is the approval: no second approver


def test_the_picked_owner_is_emailed_at_set_up_once_with_how_to_stop(client, db_session, world, dev_mail, fake_exchange):
    assert setup(client, world, owner_object_id=oid(world.bee)).status_code == 200
    [told] = owner_mails(db_session, BEE)
    assert "/portal/mailbox-access" in told.body and "Stop now" in told.body and "ask IT" in told.body
    assert "Jane Friend" in told.body and "Alex Owner asked for this" in told.body
    (change,) = changes_of(db_session, world.ticket)
    run(db_session, change.starts_at + timedelta(minutes=1))
    assert len(owner_mails(db_session, BEE)) == 1  # nothing more when it starts


def test_two_people_on_one_request_are_one_email_to_the_owner(client, db_session, world, dev_mail):
    data = form(world, owner_object_id=oid(world.bee))
    from tests.mailbox_forms import card_post

    data["kind"] = "full_access"
    first = card_post(client, f"/tickets/{world.ticket.number}/mailbox/set-up", {**data, "confirmed": "1"})
    assert first.status_code == 200
    assert len(changes_of(db_session, world.ticket)) == 1
    assert len(owner_mails(db_session, BEE)) == 1


def test_an_owner_who_is_the_requester_is_not_emailed_the_set_up(client, db_session, world, dev_mail):
    assert setup(client, world).status_code == 200  # no picked owner: the requester's own mailbox
    assert owner_mails(db_session, REQUESTER) == []
    other = request_ticket(db_session, world.team, requester=REQUESTER)
    here = SimpleNamespace(**{**vars(world), "ticket": other})
    assert setup(client, here, owner_object_id=oid(world.alex), target_object_id=oid(world.bee)).status_code == 200  # picked, but is them
    assert owner_mails(db_session, REQUESTER) == []


def test_a_picked_owner_cannot_be_the_target(client, db_session, world):
    response = setup(client, world, owner_object_id=oid(world.jane))  # Jane is both the owner and "forward to"
    assert response.status_code == 400 and "cannot go to the person whose mailbox it is" in response.text
    assert changes_of(db_session, world.ticket) == []


def test_a_picked_owner_is_fetched_again_and_the_block_list_applies(client, db_session, world):
    set_setting(db_session, MAILBOX_TARGET_BLOCKLIST, BEE)
    db_session.commit()
    assert setup(client, world, owner_object_id=oid(world.bee)).status_code == 400
    assert setup(client, world, owner_object_id="local-999999").status_code == 400  # a made-up id
    assert setup(client, world, owner_object_id="not-an-id").status_code == 400
    assert changes_of(db_session, world.ticket) == []


def test_a_name_typed_in_the_picker_but_not_chosen_is_refused_not_ignored(client, db_session, world):
    response = setup(client, world, owner_email="bee@example.com")  # typed, no id: the mailbox must not silently stay the requester's
    assert response.status_code == 400 and "Choose the mailbox owner from the search results" in response.text
    assert changes_of(db_session, world.ticket) == []


def test_a_picked_owner_does_not_resolve_for_a_person_who_is_gone(client, db_session, world):
    world.bee.is_active = False
    db_session.add(world.bee)
    db_session.commit()
    response = setup(client, world, owner_object_id=oid(world.bee))
    assert response.status_code == 400 and "switched off" in response.text
    assert changes_of(db_session, world.ticket) == []


def test_the_overlap_and_loop_checks_apply_to_the_picked_owner(client, db_session, world):
    make(db_session, request_ticket(db_session, world.team, requester=BEE), owner=BEE, target=JANE)  # Bee's mail already goes to Jane in that time
    again = setup(client, world, owner_object_id=oid(world.bee))
    assert again.status_code == 400 and "already being forwarded" in again.text

def test_a_loop_through_the_picked_owner_is_refused(client, db_session, world):
    make(db_session, request_ticket(db_session, world.team, requester=JANE), owner=JANE, target=BEE)  # Jane's mail already goes to Bee
    looped = setup(client, world, owner_object_id=oid(world.bee))  # forwarding Bee's mail to Jane would send it round
    assert looped.status_code == 400 and "loop" in looped.text


def test_access_still_needs_the_confirmation_for_a_picked_owner_and_names_them(client, db_session, world, monkeypatch):
    real = people_directory.resolve

    def with_job(session, user, object_id, **kwargs):
        person = real(session, user, object_id, **kwargs)
        return dataclasses.replace(person, job_title="Finance Manager", department="Finance") if person.mail == BEE else person

    monkeypatch.setattr(agent_mailbox, "resolve", with_job)
    data = form(world, kind="full_access", owner_object_id=oid(world.bee))
    check = client.post(f"/tickets/{world.ticket.number}/mailbox/set-up", data={k: v for k, v in data.items() if k != "confirmed"})
    assert check.status_code == 200 and 'id="mb-check"' in check.text
    assert "Bee Owner" in check.text and "Finance Manager, Finance" in check.text and "not the requester" in check.text
    assert "read all mail already in Bee Owner&#39;s mailbox" in check.text
    assert changes_of(db_session, world.ticket) == []  # a check only
    # a confirmation counts only for the owner it was shown for
    stale = agent_mailbox.fingerprint(agent_mailbox.form_from_lists({"kind": ["full_access"], "target_object_id": [oid(world.jane)]}))
    refused = client.post(
        f"/tickets/{world.ticket.number}/mailbox/set-up", data={**data, "confirmed": "1", "confirm_token": stale},
    )
    assert changes_of(db_session, world.ticket) == [] and refused.status_code in (200, 400)


# ---- Decision 3: the owner's own page, Stop now and Cancel -----------------------------------------------------------------------


def test_the_owner_sees_the_change_on_their_page_and_not_the_ticket(client, db_session, world):
    make(db_session, world.ticket)
    login_as(client, BEE)
    page = client.get("/portal/mailbox-access")
    assert page.status_code == 200
    assert "Asked for by Alex Owner" in page.text and "Jane Friend" in page.text and "Cancel" in page.text
    assert client.get(f"/portal/{world.ticket.number}").status_code in (403, 404)  # not the requester: no request page
    home = client.get("/portal")
    assert "/portal/mailbox-access" in home.text


def test_someone_with_nothing_on_their_mailbox_sees_an_empty_page_and_no_home_note(client, db_session, world):
    make(db_session, world.ticket)
    login_as(client, JANE)  # the person given it, not the owner
    assert "Asked for by" not in client.get("/portal/mailbox-access").text
    assert "/portal/mailbox-access" not in client.get("/portal").text


def test_the_owner_can_cancel_before_it_starts_and_the_requester_is_told(client, db_session, world, dev_mail):
    change = make(db_session, world.ticket)
    login_as(client, BEE)
    response = client.post(f"/portal/mailbox-access/{world.ticket.number}/cancel", follow_redirects=False)
    assert response.status_code == 303
    change = reload(db_session, change)
    assert change.state == "cancelled"
    [event] = events_of(db_session, world.ticket, "mailbox_change_cancelled")
    assert event.actor_email == BEE and "mailbox owner" in event.detail
    assert any(a.actor_email == BEE and a.action == "cancelled" and "mailbox owner" in a.detail for a in db_session.exec(select(AuditLog)).all())
    db_session.refresh(world.ticket)
    assert world.ticket.status == TicketStatus.RESOLVED
    texts = [m.body or "" for m in db_session.exec(select(Message).where(Message.ticket_id == world.ticket.id)).all()]
    assert any("Bee Owner, the owner of the mailbox, has cancelled your request" in t for t in texts)


def test_the_owner_can_stop_a_change_that_is_on_and_the_worker_removes_it(client, db_session, world, dev_mail, fake_exchange):
    change = make(db_session, world.ticket)
    run(db_session, change.starts_at + timedelta(minutes=1))
    assert reload(db_session, change).state == "active"
    login_as(client, BEE)
    assert "Stop forwarding now" in client.get("/portal/mailbox-access").text
    assert client.post(f"/portal/mailbox-access/{world.ticket.number}/stop", follow_redirects=False).status_code == 303
    change = reload(db_session, change)
    assert change.ends_at <= now()
    [event] = events_of(db_session, world.ticket, "mailbox_change_stopped_early")
    assert event.actor_email == BEE and "mailbox owner" in event.detail
    run(db_session, now() + timedelta(minutes=1))
    assert reload(db_session, change).state == "ended" and not fake_exchange.holds(change)


def test_stop_and_cancel_are_refused_in_the_wrong_state(client, db_session, world):
    scheduled = make(db_session, world.ticket)
    login_as(client, BEE)
    client.post(f"/portal/mailbox-access/{world.ticket.number}/stop")  # nothing is on: redrawn, nothing changed
    assert reload(db_session, scheduled).state == "scheduled" and not events_of(db_session, world.ticket, "mailbox_change_stopped_early")


def test_a_person_who_is_not_the_owner_cannot_stop_or_cancel(client, db_session, world):
    change = make(db_session, world.ticket)
    for who in (JANE, REQUESTER, "stranger@example.com"):  # the person given it, the requester, anyone else
        login_as(client, who)
        assert client.post(f"/portal/mailbox-access/{world.ticket.number}/cancel", follow_redirects=False).status_code == 404
        assert client.post(f"/portal/mailbox-access/{world.ticket.number}/stop", follow_redirects=False).status_code == 404
    assert reload(db_session, change).state == "scheduled"


def test_the_page_shows_nothing_of_the_request_beyond_the_change_and_who_asked(client, db_session, world):
    make(db_session, world.ticket)
    login_as(client, BEE)
    page = client.get("/portal/mailbox-access").text
    assert "Forwarding" in page and world.ticket.subject not in page and f'href="/portal/{world.ticket.number}"' not in page


def test_a_requester_cannot_use_the_owner_routes_for_their_own_request(client, db_session, world):
    own = request_ticket(db_session, world.team, requester=BEE)
    change = make(db_session, own, owner=BEE)
    login_as(client, BEE)  # asked for it on their own mailbox: the request page has the buttons
    assert client.post(f"/portal/mailbox-access/{own.number}/cancel", follow_redirects=False).status_code == 404
    assert reload(db_session, change).state == "scheduled"


def test_a_request_waiting_for_approval_has_nothing_for_the_owner_to_stop(client, db_session, world):
    change = make(db_session, world.ticket)
    world.ticket.status = TicketStatus.AWAITING_APPROVAL
    db_session.add(world.ticket)
    db_session.commit()
    login_as(client, BEE)
    assert "Asked for by" not in client.get("/portal/mailbox-access").text
    assert client.post(f"/portal/mailbox-access/{world.ticket.number}/cancel", follow_redirects=False).status_code == 404
    assert reload(db_session, change).state == "scheduled"


def test_a_request_that_is_partly_someone_elses_mailbox_is_not_actable_by_either_owner(client, db_session, world):
    make(db_session, world.ticket, owner=BEE)
    mixed = make(db_session, world.ticket, owner=JANE, target=BEE)
    login_as(client, BEE)
    assert client.post(f"/portal/mailbox-access/{world.ticket.number}/cancel", follow_redirects=False).status_code == 404
    assert reload(db_session, mixed).state == "scheduled"


def test_several_changes_on_one_request_stop_together(client, db_session, world, dev_mail):
    first = make(db_session, world.ticket, kind="full_access")
    second = make(db_session, world.ticket, kind="send_as")
    run(db_session, first.starts_at + timedelta(minutes=1))
    login_as(client, BEE)
    assert client.post(f"/portal/mailbox-access/{world.ticket.number}/stop", follow_redirects=False).status_code == 303
    first, second = reload(db_session, first, second)
    assert first.ends_at <= now() and second.ends_at <= now()
    assert len(events_of(db_session, world.ticket, "mailbox_change_stopped_early")) == 2


# ---- Decision 2: told at set-up, on every path ----------------------------------------------------------------------------------


def test_the_summary_email_says_how_to_stop_and_links_the_owner_page(client, db_session, world, dev_mail):
    changes = [make(db_session, world.ticket)]
    mailbox_changes.tell_owners_set_up(db_session, world.ticket, changes)
    db_session.commit()
    [told] = owner_mails(db_session, BEE)
    assert "Stop now" in told.body and "ask IT Support to stop it" in told.body and "/portal/mailbox-access" in told.body
    mailbox_changes.tell_owners_set_up(db_session, world.ticket, changes)  # a second call for the same request sends nothing more
    db_session.commit()
    assert len(owner_mails(db_session, BEE)) == 1
