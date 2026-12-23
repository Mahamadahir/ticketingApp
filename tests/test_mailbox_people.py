"""Several people on one portal mailbox request (#397; tracker #305): the people picker adds each person as a chip (at most ten), and one
window means ONE request with one change for each person and kind. Every check runs for each person; the owner gets one summary email;
Cancel and Stop act on the whole request. The fixtures and helpers are those of the #311 tests."""

import html
import re
from datetime import timedelta

import pytest
from sqlmodel import select

from app import portal_mailbox
from app.mailbox_executor import FakeExecutor, set_executor
from app.models import MailboxChange, Ticket, TicketApproval, TicketStatus
from app.request_types import TypeDefaults, create_request_type
from tests.test_mailbox_on_behalf import (  # noqa: F401  (fixtures and helpers)
    BEE, BEE_OID, answer, fake_exchange, mail_to, run, ticket_now, world,
)
from tests.test_portal_mailbox import FRIEND_OID, directory, later, now, person, raw_user, signed_in  # noqa: F401
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)

ANDY_OID, HODHAN_OID = "oid-andy", "oid-hodhan"


@pytest.fixture
def people(directory):
    directory[ANDY_OID] = raw_user(ANDY_OID, "Andy Lee", "andy@example.com")
    directory[HODHAN_OID] = raw_user(HODHAN_OID, "Hodhan Ali", "hodhan@example.com")
    return directory


@pytest.fixture
def own_access(db_session, world):
    """Full access / Send As with no approval group: the person's own mailbox only, so a request triages itself."""
    kind = create_request_type(
        db_session, "Give someone access to my mailbox", "", None, 60,
        defaults=TypeDefaults(world.team.id, world.category.id), mailbox_action="full_access",
    )
    db_session.commit()
    db_session.refresh(kind)
    return kind


def form(kind, oids, **extra):
    """The portal form as it posts: one `target_object_id` and `target_name` for each person chosen (a chip each)."""
    end_date, end_time = later(30)
    data = {
        "request_type_id": kind.id, "target_object_id": list(oids), "target_name": [f"Name of {o}" for o in oids],
        "start_mode": "now", "end_date": end_date, "end_time": end_time, "full_access": "on", "confirm_access": "1",
    }
    data.update(extra)
    return {k: v for k, v in data.items() if v is not None}


def post(client, kind, oids, **extra):
    return client.post("/portal/mailbox-change", data=form(kind, oids, **extra), follow_redirects=False)


def tickets(db_session):
    db_session.expire_all()
    return db_session.exec(select(Ticket).order_by(Ticket.id)).all()


def changes_all(db_session):
    db_session.expire_all()
    return db_session.exec(select(MailboxChange).order_by(MailboxChange.id)).all()


# ---- One window, one request, a change for each person ------------------------------------------------------------------------


def test_the_people_are_chips_each_with_its_own_hidden_fields_and_the_page_says_how_many(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    page = client.get(f"/portal/new?request_type_id={own_access.id}").text
    assert 'id="mb-chips"' in page and 'data-max="10"' in page and "Choose each person in turn" in page
    assert page.count('id="mb-table"') == 0 and "Add another" not in page  # the form is the single-window form again


def test_the_forwarding_form_offers_the_same_number_of_people_as_the_access_form(client, db_session, world, people):
    signed_in(client, db_session)
    page = client.get(f"/portal/new?request_type_id={world.no_group.id}").text
    assert 'id="mb-chips"' in page and 'data-max="10"' in page and "Choose each person in turn" in page and "one person at a time" not in page


def test_two_people_make_one_request_with_a_change_for_each(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    response = post(client, own_access, [ANDY_OID, HODHAN_OID])
    (ticket,) = tickets(db_session)
    assert response.status_code == 303 and response.headers["location"] == f"/portal/{ticket.number}"
    made = changes_all(db_session)
    assert sorted(c.target_address for c in made) == ["andy@example.com", "hodhan@example.com"]
    assert len({(c.starts_at, c.ends_at) for c in made}) == 1 and all(c.ticket_id == ticket.id for c in made)
    assert ticket.triaged_at is not None and ticket.status == TicketStatus.SCHEDULED
    assert "Andy Lee and Hodhan Ali" in ticket.subject


def test_two_people_and_both_permissions_make_four_changes(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    assert post(client, own_access, [ANDY_OID, HODHAN_OID], send_as="on").status_code == 303
    assert sorted((c.target_address, c.kind) for c in changes_all(db_session)) == [
        ("andy@example.com", "full_access"), ("andy@example.com", "send_as"),
        ("hodhan@example.com", "full_access"), ("hodhan@example.com", "send_as"),
    ]


def test_the_same_person_chosen_twice_is_refused(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    response = post(client, own_access, [ANDY_OID, ANDY_OID])
    assert response.status_code == 400 and "Person 1 and 2" not in response.text and "Persons" not in response.text
    assert "People 1 and 2 both give Andy Lee Full access" in html.unescape(response.text)
    assert not tickets(db_session)


def test_more_than_ten_people_are_refused_and_exactly_ten_are_fine(client, db_session, world, own_access, directory):
    signed_in(client, db_session)
    oids = []
    for i in range(11):
        directory[f"oid-p{i}"] = raw_user(f"oid-p{i}", f"Pat {i}", f"pat{i}@example.com")
        oids.append(f"oid-p{i}")
    response = post(client, own_access, oids)
    assert response.status_code == 400 and "at most 10 people" in response.text and not tickets(db_session)
    assert post(client, own_access, oids[:10]).status_code == 303
    assert len(changes_all(db_session)) == 10 and len(tickets(db_session)) == 1


def test_forwarding_to_two_different_people_is_accepted_one_inbox_rule_each_but_not_the_same_person_twice(client, db_session, world, people):
    signed_in(client, db_session)
    response = post(client, world.no_group, [ANDY_OID, ANDY_OID])
    assert response.status_code == 400 and "both forward your mail to Andy Lee" in html.unescape(response.text) and not tickets(db_session)
    assert post(client, world.no_group, [ANDY_OID, HODHAN_OID]).status_code == 303
    assert [c.target_address for c in changes_all(db_session)] == ["andy@example.com", "hodhan@example.com"]
    (ticket,) = tickets(db_session)
    assert all(c.ticket_id == ticket.id and c.kind == "forwarding" and c.keep_copy is True for c in changes_all(db_session))


def test_forwarding_someone_elses_mailbox_to_two_people_is_one_request_with_a_change_each(client, db_session, world, people):
    signed_in(client, db_session)
    person(db_session, "andy@example.com", "Andy Lee")
    other = {"whose": "other", "owner_object_id": BEE_OID, "owner_name": "Bee Owner"}
    assert post(client, world.forwarding, [ANDY_OID, HODHAN_OID], **other).status_code == 303
    (ticket,) = tickets(db_session)
    made = changes_all(db_session)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL and len(made) == 2
    assert all(c.ticket_id == ticket.id and c.kind == "forwarding" and c.keep_copy is True for c in made)


# ---- Every check runs for each person -------------------------------------------------------------------------------------------


def test_a_person_the_directory_refuses_is_named_by_position_and_their_chip_is_dropped(client, db_session, world, own_access, people, directory):
    signed_in(client, db_session)
    directory["oid-off"] = raw_user("oid-off", "Dee Off", "dee@example.com", enabled=False)
    response = post(client, own_access, [ANDY_OID, "oid-off"])
    assert response.status_code == 400 and "Person 2:" in response.text and "switched off" in response.text
    assert f'value="{ANDY_OID}"' in response.text and 'value="oid-off"' not in response.text  # the form keeps the first, asks again for the second
    assert not tickets(db_session) and not changes_all(db_session)


def test_an_overlap_with_an_existing_change_is_refused_for_the_person_it_concerns(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    assert post(client, own_access, [ANDY_OID]).status_code == 303
    response = post(client, own_access, [HODHAN_OID, ANDY_OID])
    assert response.status_code == 400 and "Person 2:" in response.text and "Andy Lee already has Full access on your mailbox" in html.unescape(response.text)
    assert len(tickets(db_session)) == 1


def test_the_warning_names_every_person_and_nothing_is_written_until_it_is_confirmed(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    response = post(client, own_access, [ANDY_OID, HODHAN_OID], confirm_access=None)
    text = html.unescape(response.text)
    assert response.status_code == 200 and 'id="mb-confirm-block"' in text
    assert "Person 1: Name of oid-andy will be able" in text or "Andy Lee will be able" in text
    assert not tickets(db_session) and not changes_all(db_session)


# ---- Someone else's mailbox: one approval, one summary -----------------------------------------------------------------------------


def test_two_people_on_someone_elses_mailbox_are_one_request_with_one_approval_and_the_owner_gets_one_summary(client, db_session, world, people, dev_mail):
    signed_in(client, db_session)
    person(db_session, "andy@example.com", "Andy Lee")
    other = {"whose": "other", "owner_object_id": BEE_OID, "owner_name": "Bee Owner"}
    assert post(client, world.access, [ANDY_OID, HODHAN_OID], **other).status_code == 303
    (ticket,) = tickets(db_session)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL and len(db_session.exec(select(TicketApproval)).all()) == 1
    summary_text = portal_mailbox.approval_summary(db_session, ticket)
    assert "Andy Lee" in summary_text and "hodhan@example.com" in summary_text and "told once, when it is set up" in summary_text
    assert not mail_to(db_session, BEE)
    answer(db_session, ticket, BEE, "approved", "")
    (summary,) = mail_to(db_session, BEE)
    assert "Andy Lee: Full access" in summary.body and "Hodhan Ali: Full access" in summary.body  # the name the person was chosen with (#536)
    first = changes_all(db_session)[0]
    assert run(db_session, first.starts_at + timedelta(minutes=1)) == 2
    assert run(db_session, first.ends_at + timedelta(minutes=1)) == 2
    assert len(mail_to(db_session, BEE)) == 1  # no email for a start or an end


# ---- The request: resolution, Cancel and Stop ---------------------------------------------------------------------------------------


def test_a_request_resolves_only_when_every_one_of_its_changes_has_started(client, db_session, world, own_access, people):
    executor = FakeExecutor()
    set_executor(executor)
    signed_in(client, db_session)
    assert post(client, own_access, [ANDY_OID, HODHAN_OID]).status_code == 303
    (ticket,) = tickets(db_session)
    first = changes_all(db_session)[0]
    executor.script("apply", "retryable", error="try later")  # the first apply does not go through yet
    at = first.starts_at + timedelta(minutes=1)
    assert run(db_session, at) == 2
    assert ticket_now(db_session, ticket).status != TicketStatus.RESOLVED  # one has started, the other has not
    assert run(db_session, at + timedelta(days=1)) == 1
    assert {c.state for c in changes_all(db_session)} == {"active"}
    assert ticket_now(db_session, ticket).status == TicketStatus.RESOLVED


def test_cancelling_before_the_start_cancels_every_change_as_one_action(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    start_date, _ = later(24 * 2)
    end_date, _ = later(24 * 3)
    data = form(own_access, [ANDY_OID, HODHAN_OID], start_mode="later", start_date=start_date, start_time="09:00", end_date=end_date, end_time="17:00")
    assert client.post("/portal/mailbox-change", data=data, follow_redirects=False).status_code == 303
    (ticket,) = tickets(db_session)
    page = client.get(f"/portal/{ticket.number}").text
    assert page.count(f'action="/portal/{ticket.number}/mailbox/cancel"') == 1 and "Cancel this request" in page
    assert client.post(f"/portal/{ticket.number}/mailbox/cancel", data={"change_id": "abc"}, follow_redirects=False).status_code in (400, 404)
    assert {c.state for c in changes_all(db_session)} == {"scheduled"}  # junk is refused, not read as "everything"
    assert client.post(f"/portal/{ticket.number}/mailbox/cancel", follow_redirects=False).status_code == 303
    assert {c.state for c in changes_all(db_session)} == {"cancelled"}
    assert ticket_now(db_session, ticket).status == TicketStatus.RESOLVED
    assert "You cancelled this request before it started" in ticket_now(db_session, ticket).resolution_notes
