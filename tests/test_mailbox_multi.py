"""Several changes on one portal mailbox form (#397; tracker #305): a table of rows, the check page, rows grouped into requests by
(mailbox owner, From, To), the checks across the rows of one form, a request that resolves only when all its changes have started, the
owner's one summary email, and Cancel and Stop acting on the whole request. The fixtures and helpers are those of the #311 tests."""

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app import portal_mailbox
from app.mailbox_executor import FakeExecutor, set_executor
from app.models import MailboxChange, RelatedTicket, Ticket, TicketApproval, TicketStatus
from app.people_directory import Person
from app.portal_mailbox import RowSpec, Times, group_rows
from app.request_types import TypeDefaults, create_request_type
from tests.mailbox_forms import rows_data
from tests.test_mailbox_on_behalf import (  # noqa: F401  (fixtures and helpers)
    BEE, BEE_OID, NOBODY, NOBODY_OID, answer, approval_of, fake_exchange, mail_to, run, ticket_now, world,
)
from tests.test_portal_mailbox import FRIEND_OID, OWNER, directory, later, person, raw_user, signed_in  # noqa: F401
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)

ANDY_OID, HODHAN_OID = "oid-andy", "oid-hodhan"
JANE = "jane@example.com"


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
        defaults=TypeDefaults(world.team.id, world.category.id, "low", "low"), mailbox_action="full_access",
    )
    db_session.commit()
    db_session.refresh(kind)
    return kind


def day(days, hour=9):
    moment = (datetime.now(timezone.utc) + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return f"{moment:%Y-%m-%d}", f"{moment:%H:%M}"


def row(oid, name, start=1, end=2, access="full_access", **extra):
    """One row of the form: a person, from `start` days ahead to `end` days ahead (09:00 to 17:00), and the access."""
    start_date, _ = day(start)
    end_date, _ = day(end, 17)
    data = {
        "whose": "mine", "owner_object_id": "", "owner_name": "", "target_object_id": oid, "target_name": name, "keep_copy": "1",
        "start_mode": "later", "start_date": start_date, "start_time": "09:00", "end_date": end_date, "end_time": "17:00", "access": access,
    }
    data.update(extra)
    return data


def check(client, kind, rows):
    return client.post("/portal/mailbox-change", data=rows_data(rows, request_type_id=kind.id), follow_redirects=False)


def confirm(client, kind, rows):
    """Both steps: the check (whose token the page carries), then Confirm with it."""
    first = check(client, kind, rows)
    found = re.search(r'name="confirm_token" value="([0-9a-f]+)"', first.text)
    if first.status_code != 200 or not found:
        return first  # a refusal at the check
    return client.post(
        "/portal/mailbox-change", data=rows_data(rows, request_type_id=kind.id, confirm="1", confirm_token=found.group(1)), follow_redirects=False,
    )


def tickets(db_session):
    db_session.expire_all()
    return db_session.exec(select(Ticket).order_by(Ticket.id)).all()


def changes_all(db_session):
    db_session.expire_all()
    return db_session.exec(select(MailboxChange).order_by(MailboxChange.id)).all()


# ---- Grouping ------------------------------------------------------------------------------------------------------------------


def spec(number, owner, person_, start, end):
    base = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
    return RowSpec(
        number=number, owner=owner, own=False, person=person_, kinds=["full_access"],
        times=Times(base + timedelta(days=start), base + timedelta(days=end), False),
    )


ALEX = Person("oid-alex", "Alex Owner", "alex@example.com")
BEE_P = Person("oid-bee", "Bee Owner", "bee@example.com")
ANDY = Person("oid-andy", "Andy Lee", "andy@example.com")
HODHAN = Person("oid-hodhan", "Hodhan Ali", "hodhan@example.com")


def test_three_windows_are_three_requests():
    groups = group_rows([spec(1, ALEX, HODHAN, 3, 5), spec(2, ALEX, ANDY, 0, 1), spec(3, ALEX, ANDY, 6, 8)])
    assert [[r.number for r in g.rows] for g in groups] == [[1], [2], [3]]


def test_two_people_in_one_window_are_one_request_with_two_rows():
    groups = group_rows([spec(1, ALEX, HODHAN, 3, 5), spec(2, ALEX, ANDY, 3, 5)])
    assert len(groups) == 1 and [r.person.name for r in groups[0].rows] == ["Hodhan Ali", "Andy Lee"]


def test_two_owners_in_one_window_are_two_requests():
    groups = group_rows([spec(1, ALEX, ANDY, 3, 5), spec(2, BEE_P, ANDY, 3, 5)])
    assert len(groups) == 2 and [g.owner.name for g in groups] == ["Alex Owner", "Bee Owner"]


def test_a_window_that_differs_by_one_end_or_one_start_is_another_request():
    assert len(group_rows([spec(1, ALEX, ANDY, 3, 5), spec(2, ALEX, HODHAN, 3, 6)])) == 2
    assert len(group_rows([spec(1, ALEX, ANDY, 3, 5), spec(2, ALEX, HODHAN, 2, 5)])) == 2
    assert len(group_rows([spec(1, ALEX, ANDY, 3, 5), spec(2, ALEX, HODHAN, 3, 5)])) == 1


# ---- The check page ------------------------------------------------------------------------------------------------------------


def test_the_check_page_lists_the_requests_and_changes_nothing(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    rows = [row(HODHAN_OID, "Hodhan Ali", 2, 3), row(ANDY_OID, "Andy Lee", 5, 6), row(ANDY_OID, "Andy Lee", 8, 9)]
    page = check(client, own_access, rows)
    assert page.status_code == 200 and "This will set up 3 requests" in page.text
    assert "Hodhan Ali" in page.text and page.text.count("Andy Lee: Full access") == 2 and "Nothing has been set up yet" in page.text
    assert 'name="confirm" value="1"' in page.text and 'id="mb-back"' in page.text
    assert not tickets(db_session) and not changes_all(db_session)  # a check writes nothing
    assert page.text.split("<template")[0].count('name="target_object_id"') == 3  # Back: the rows are kept as they were typed


def test_two_people_in_one_window_are_one_request_on_the_check_page(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    page = check(client, own_access, [row(HODHAN_OID, "Hodhan Ali"), row(ANDY_OID, "Andy Lee")])
    assert "This will set up 1 request<" in page.text


# ---- Confirm: the requests --------------------------------------------------------------------------------------------------


def test_confirm_makes_one_self_triaged_request_for_each_window_linked_to_each_other(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    rows = [row(HODHAN_OID, "Hodhan Ali", 2, 3), row(ANDY_OID, "Andy Lee", 5, 6), row(ANDY_OID, "Andy Lee", 8, 9)]
    response = confirm(client, own_access, rows)
    assert response.status_code == 303 and response.headers["location"].startswith("/portal/mailbox-requests?numbers=")
    made = tickets(db_session)
    assert len(made) == 3 and all(t.triaged_at is not None and t.status == TicketStatus.SCHEDULED for t in made)
    assert [len([c for c in changes_all(db_session) if c.ticket_id == t.id]) for t in made] == [1, 1, 1]
    pairs = {(r.ticket_id, r.related_ticket_id) for r in db_session.exec(select(RelatedTicket)).all()}
    assert pairs == {(made[1].id, made[0].id), (made[2].id, made[0].id), (made[2].id, made[1].id)}  # every pair, each way once
    page = client.get(response.headers["location"])
    assert page.status_code == 200 and "Set up as 3 requests" in page.text and all(t.reference in page.text for t in made)
    home = client.get("/portal").text
    assert "set up as 3 requests" in home
    assert "set up together with this request" in client.get(f"/portal/{made[0].number}").text


def test_two_people_in_one_window_make_one_request_with_two_changes(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    response = confirm(client, own_access, [row(HODHAN_OID, "Hodhan Ali"), row(ANDY_OID, "Andy Lee")])
    (ticket,) = tickets(db_session)
    assert response.status_code == 303 and response.headers["location"] == f"/portal/{ticket.number}"
    assert sorted(c.target_address for c in changes_all(db_session)) == ["andy@example.com", "hodhan@example.com"]
    assert "Hodhan Ali and Andy Lee" in ticket.subject


def test_two_owners_in_one_window_are_two_requests_each_with_its_own_approval(client, db_session, world, people):
    signed_in(client, db_session)
    other = {"whose": "other", "owner_object_id": BEE_OID, "owner_name": "Bee Owner"}
    nobody = {"whose": "other", "owner_object_id": NOBODY_OID, "owner_name": "No Body"}
    rows = [row(ANDY_OID, "Andy Lee", **other), row(ANDY_OID, "Andy Lee", **nobody)]
    assert confirm(client, world.access, rows).status_code == 303
    made = tickets(db_session)
    assert len(made) == 2 and all(t.status == TicketStatus.AWAITING_APPROVAL for t in made)
    approvals = db_session.exec(select(TicketApproval)).all()
    assert len(approvals) == 2  # once for each request, so once for each owner
    assert {c.owner_address for c in changes_all(db_session)} == {BEE, NOBODY}


def test_more_than_ten_rows_are_refused_and_nothing_is_written(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    rows = [row(ANDY_OID, "Andy Lee", start=i, end=i) for i in range(1, 12)]
    response = confirm(client, own_access, rows)
    assert response.status_code == 400 and "at most 10 rows" in response.text
    assert not tickets(db_session) and not changes_all(db_session)
    ten = confirm(client, own_access, rows[:10])
    assert ten.status_code == 303 and len(tickets(db_session)) == 10  # exactly the limit is fine


# ---- The checks across the rows ---------------------------------------------------------------------------------------------


def test_the_same_access_for_the_same_person_overlapping_in_two_rows_is_refused(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    response = confirm(client, own_access, [row(ANDY_OID, "Andy Lee", 2, 5), row(ANDY_OID, "Andy Lee", 4, 7)])
    assert response.status_code == 400 and "Rows 1 and 2 both give Andy Lee Full access on your mailbox" in response.text
    assert not tickets(db_session) and not changes_all(db_session)


def test_rows_that_touch_but_do_not_overlap_are_fine_and_another_permission_or_person_is_not_an_overlap(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    rows = [
        row(ANDY_OID, "Andy Lee", 2, 3),
        row(ANDY_OID, "Andy Lee", 3, 4, end_time="17:00", start_time="17:00"),  # starts exactly when the first one ends
        row(ANDY_OID, "Andy Lee", 2, 3, access="send_as"),  # another permission, the same time
        row(HODHAN_OID, "Hodhan Ali", 2, 3),  # another person, the same time
    ]
    rows[1]["start_time"] = "17:00"
    assert confirm(client, own_access, rows).status_code == 303


def test_two_forwarding_rows_for_the_same_mailbox_overlapping_are_refused(client, db_session, world, people):
    signed_in(client, db_session)
    rows = [row(ANDY_OID, "Andy Lee", 2, 5), row(HODHAN_OID, "Hodhan Ali", 4, 7)]
    response = confirm(client, world.no_group, rows)
    assert response.status_code == 400 and "Rows 1 and 2 both forward your mail" in response.text
    assert not tickets(db_session)
    assert confirm(client, world.no_group, [row(ANDY_OID, "Andy Lee", 2, 3), row(HODHAN_OID, "Hodhan Ali", 4, 5)]).status_code == 303


def test_two_rows_that_forward_each_others_mail_back_are_a_loop(client, db_session, world, people):
    signed_in(client, db_session)
    bee = {"whose": "other", "owner_object_id": BEE_OID, "owner_name": "Bee Owner"}
    jane = {"whose": "other", "owner_object_id": FRIEND_OID, "owner_name": "Jane Friend"}
    # Row 1: Bee's mail to Jane. Row 2: Jane's mail to Bee, at an overlapping time.
    rows = [row(FRIEND_OID, "Jane Friend", 2, 4, **bee), row(BEE_OID, "Bee Owner", 3, 5, **jane)]
    response = confirm(client, world.forwarding, rows)
    assert response.status_code == 400 and "would create a loop" in response.text and "Rows 1 and 2" in response.text
    assert not tickets(db_session)
    rows[1] = row(BEE_OID, "Bee Owner", 5, 6, **jane)  # not at the same time
    assert confirm(client, world.forwarding, rows).status_code == 303


def test_every_existing_check_applies_to_every_row(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    good = row(ANDY_OID, "Andy Lee", 2, 3)
    for bad, words in (
        (row("oid-nobody-here", "Ghost", 2, 3), "could not"),  # a person the directory does not know
        (row(ANDY_OID, "Andy Lee", 2, 3, end_date=""), "always has an end"),
        (row(ANDY_OID, "Andy Lee", 2, 3, access=""), "Choose Full access, Send As, or both"),
        (row(ANDY_OID, "Andy Lee", 2, 3, end_time="09:10"), "15-minute steps"),
    ):
        response = confirm(client, own_access, [good, bad])
        assert response.status_code == 400 and "Row 2:" in response.text, words
        assert not tickets(db_session) and not changes_all(db_session)


def test_a_refused_person_is_forgotten_in_their_own_row_only(client, db_session, world, own_access, people, directory):
    signed_in(client, db_session)
    directory["oid-off"] = raw_user("oid-off", "Dee Off", "dee@example.com", enabled=False)
    response = confirm(client, own_access, [row(ANDY_OID, "Andy Lee"), row("oid-off", "Dee Off")])
    assert response.status_code == 400 and "switched off" in response.text and "Row 2:" in response.text
    assert response.text.count(f'value="{ANDY_OID}"') == 1 and 'value="oid-off"' not in response.text


def test_the_server_insists_on_the_confirmation_whatever_the_page_did(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    for field in ({}, {"confirm": "0"}, {"confirmed": "1"}):
        data = rows_data([row(ANDY_OID, "Andy Lee")], request_type_id=own_access.id, **field)
        response = client.post("/portal/mailbox-change", data=data, follow_redirects=False)
        assert response.status_code == 200 and 'id="mb-check"' in response.text
    assert not tickets(db_session)


# ---- A request resolves when all its changes have started -----------------------------------------------------------------


def started_request(client, db_session, own_access):
    """Two people in one window starting now: one request, two changes."""
    signed_in(client, db_session)
    start_date, _ = day(0)
    rows = [row(ANDY_OID, "Andy Lee", start_mode="now"), row(HODHAN_OID, "Hodhan Ali", start_mode="now")]
    assert confirm(client, own_access, rows).status_code == 303
    (ticket,) = tickets(db_session)
    return ticket, changes_all(db_session)


def test_a_request_resolves_only_when_every_one_of_its_changes_has_started(client, db_session, world, own_access, people):
    executor = FakeExecutor()
    set_executor(executor)
    ticket, (first, second) = started_request(client, db_session, own_access)
    executor.script("apply", "retryable", error="try later")  # the first apply does not go through yet
    at = first.starts_at + timedelta(minutes=1)
    assert run(db_session, at) == 2
    db_session.expire_all()
    states = {c.target_address: c.state for c in changes_all(db_session)}
    assert sorted(states.values()) == ["active", "scheduled"] or "applying" in states.values()
    assert ticket_now(db_session, ticket).status != TicketStatus.RESOLVED  # one has started, the other has not
    assert run(db_session, at + timedelta(days=1)) == 1
    assert {c.state for c in changes_all(db_session)} == {"active"}
    assert ticket_now(db_session, ticket).status == TicketStatus.RESOLVED


def test_one_change_that_fails_to_start_reopens_only_its_own_request(client, db_session, world, own_access, people):
    executor = FakeExecutor()
    set_executor(executor)
    signed_in(client, db_session)
    rows = [row(ANDY_OID, "Andy Lee", start_mode="now", end=2), row(HODHAN_OID, "Hodhan Ali", start_mode="now", end=3)]  # two windows: two requests
    assert confirm(client, own_access, rows).status_code == 303
    first, second = tickets(db_session)
    executor.script("apply", "permanent", error="denied")
    changes = changes_all(db_session)
    assert run(db_session, changes[0].starts_at + timedelta(minutes=1)) == 2
    assert ticket_now(db_session, first).status == TicketStatus.OPEN  # back in the team's queue
    assert ticket_now(db_session, second).status == TicketStatus.RESOLVED  # the other request carried on


# ---- The owner's one email -----------------------------------------------------------------------------------------------


def test_the_owner_gets_one_summary_with_every_change_and_each_person_their_own_start_and_end(client, db_session, world, people, dev_mail):
    signed_in(client, db_session)
    person(db_session, JANE, "Jane Friend")
    person(db_session, "andy@example.com", "Andy Lee")
    other = {"whose": "other", "owner_object_id": BEE_OID, "owner_name": "Bee Owner", "start_mode": "now"}
    rows = [row(ANDY_OID, "Andy Lee", end=2, **other), row(FRIEND_OID, "Jane Friend", end=2, **other)]
    assert confirm(client, world.access, rows).status_code == 303
    (ticket,) = tickets(db_session)
    assert not mail_to(db_session, BEE)  # nothing until it is approved and set up
    answer(db_session, ticket, BEE, "approved", "")
    (summary,) = mail_to(db_session, BEE)
    assert summary.subject == "Changes have been set up on your mailbox"
    assert "Andy Lee: Full access" in summary.body and "Jane Friend: Full access" in summary.body and "you approved it" in summary.body
    first = changes_all(db_session)[0]
    assert run(db_session, first.starts_at + timedelta(minutes=1)) == 2
    assert run(db_session, first.ends_at + timedelta(minutes=1)) == 2
    assert len(mail_to(db_session, BEE)) == 1  # no email for a start or an end
    assert len(mail_to(db_session, JANE)) == 2 and len(mail_to(db_session, "andy@example.com")) == 2


# ---- Cancel and Stop act on the whole request ----------------------------------------------------------------------------


def test_cancelling_a_request_before_the_start_cancels_every_change_as_one_action(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    assert confirm(client, own_access, [row(ANDY_OID, "Andy Lee", 2, 3), row(HODHAN_OID, "Hodhan Ali", 2, 3)]).status_code == 303
    (ticket,) = tickets(db_session)
    page = client.get(f"/portal/{ticket.number}").text
    assert page.count(f'action="/portal/{ticket.number}/mailbox/cancel"') == 1 and "Cancel this request" in page
    assert client.post(f"/portal/{ticket.number}/mailbox/cancel", follow_redirects=False).status_code == 303
    assert {c.state for c in changes_all(db_session)} == {"cancelled"}
    assert ticket_now(db_session, ticket).status == TicketStatus.RESOLVED
    assert "You cancelled this request before it started" in ticket_now(db_session, ticket).resolution_notes


# ---- Review follow-ups -------------------------------------------------------------------------------------------------------


def test_a_confirmation_counts_only_for_the_rows_it_was_shown_for(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    shown = [row(ANDY_OID, "Andy Lee")]
    first = check(client, own_access, shown)
    token = re.search(r'name="confirm_token" value="([0-9a-f]+)"', first.text).group(1)
    changed = [row(ANDY_OID, "Andy Lee", access="both")]  # the access was changed after the check
    response = client.post(
        "/portal/mailbox-change", data=rows_data(changed, request_type_id=own_access.id, confirm="1", confirm_token=token), follow_redirects=False,
    )
    assert response.status_code == 200 and 'id="mb-check"' in response.text and "Send As" in response.text  # the check again, with the new warning
    assert not tickets(db_session) and not changes_all(db_session)
    forged = client.post(
        "/portal/mailbox-change", data=rows_data(shown, request_type_id=own_access.id, confirm="1", confirm_token="forged"), follow_redirects=False,
    )
    assert forged.status_code == 200 and not tickets(db_session)


def test_the_approval_summary_names_every_person_on_the_request(client, db_session, world, people):
    signed_in(client, db_session)
    other = {"whose": "other", "owner_object_id": BEE_OID, "owner_name": "Bee Owner"}
    assert confirm(client, world.access, [row(ANDY_OID, "Andy Lee", **other), row(HODHAN_OID, "Hodhan Ali", **other)]).status_code == 303
    (ticket,) = tickets(db_session)
    summary = portal_mailbox.approval_summary(db_session, ticket)
    assert "andy@example.com" in summary and "hodhan@example.com" in summary and "told once, when it is set up" in summary


def test_a_junk_change_id_is_refused_and_does_not_cancel_the_request(client, db_session, world, own_access, people):
    signed_in(client, db_session)
    assert confirm(client, own_access, [row(ANDY_OID, "Andy Lee", 2, 3)]).status_code == 303
    (ticket,) = tickets(db_session)
    assert client.post(f"/portal/{ticket.number}/mailbox/cancel", data={"change_id": "abc"}, follow_redirects=False).status_code in (400, 404)
    assert {c.state for c in changes_all(db_session)} == {"scheduled"}
