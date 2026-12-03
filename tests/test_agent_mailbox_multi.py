"""Several changes on the agent's Set up mailbox change card (#397; tracker #305): a table of rows, the check, rows grouped into requests by
(mailbox owner, From, To); one request puts the changes on the ticket, several split the ticket into parts, each holding one request's
changes with the agent's note recorded on each; the checks across the rows; the owner's one summary. The fixtures and helpers are those
of the #364 tests (tests/test_agent_mailbox.py)."""

from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app import agent_mailbox
from app.models import AuditLog, MailboxChange, Ticket, TicketStatus, TicketType
from app.outbox import MAILBOX_CHANGE
from tests.mailbox_forms import CARD_FIELDS, rows_data
from tests.test_agent_mailbox import (  # noqa: F401  (fixtures and helpers)
    BEE, JANE, NOTE, REQUESTER, changes_of, events_of, fake_exchange, nothing_made, oid, world,
)
from tests.test_mailbox_changes import mails, reload, run
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)


def day(days, hour=9):
    moment = (datetime.now(timezone.utc) + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return f"{moment:%Y-%m-%d}"


def row(owner, person, start, end, kind="full_access", **extra):
    data = {
        "kind": kind, "target_object_id": oid(person), "target_name": "",
        "start_mode": "later", "start_date": day(start), "start_time": "09:00", "end_date": day(end, 17), "end_time": "17:00",
    }
    data.update(extra)
    return data


def post_rows(client, world, rows, confirmed=False, note=NOTE, token=""):
    extra = {"confirmed": "1", "confirm_token": token} if confirmed else {}
    return client.post(
        f"/tickets/{world.ticket.number}/mailbox/set-up", data=rows_data(rows, CARD_FIELDS, note=note, **extra),
    )


def token_of(rows, note=NOTE):
    form = agent_mailbox.form_from_lists(rows_data(rows, CARD_FIELDS), note=note)
    return agent_mailbox.fingerprint(form)


def confirm_rows(client, world, rows, note=NOTE):
    return post_rows(client, world, rows, confirmed=True, note=note, token=token_of(rows, note))


def give_the_ticket_a_category(db_session, world):
    """A triaged ticket has a category, impact and urgency: its parts take them."""
    from tests.conftest import create_category

    category = create_category(db_session, world.team, "Mailbox")
    world.ticket.category_id, world.ticket.impact, world.ticket.urgency = category.id, "low", "low"
    db_session.add(world.ticket)
    db_session.commit()


def parts_of(db_session, ticket):
    db_session.expire_all()
    return db_session.exec(select(Ticket).where(Ticket.split_from_id == ticket.id).order_by(Ticket.id)).all()


# ---- The check -----------------------------------------------------------------------------------------------------------------


def test_the_check_lists_the_requests_and_writes_nothing(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 5, 6), row(world.alex, world.jane, 8, 9)]
    page = post_rows(client, world, rows)
    assert page.status_code == 200 and "This will set up 3 requests" in page.text and "this ticket is split into 3 parts" in page.text
    assert page.text.count("Full access") >= 3 and 'name="confirmed" value="1"' in page.text and 'id="mb-back"' in page.text
    assert nothing_made(db_session, world.ticket) and not parts_of(db_session, world.ticket)


# ---- One request: the ticket itself ----------------------------------------------------------------------------------------------


def test_two_people_in_one_window_are_one_request_on_the_ticket_itself_with_no_split(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 2, 3)]
    assert "This will set up 1 request<" in post_rows(client, world, rows).text
    assert confirm_rows(client, world, rows).status_code == 200
    made = changes_of(db_session, world.ticket)
    assert sorted(c.target_address for c in made) == [BEE, JANE] and not parts_of(db_session, world.ticket)
    assert len(events_of(db_session, world.ticket, agent_mailbox.EVENT_CONFIRMED)) == 1


# ---- Several requests: the ticket is split -----------------------------------------------------------------------------------------


def test_three_windows_split_the_ticket_into_three_parts_each_with_its_changes_and_the_note(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    world.ticket.request_type_id = None
    db_session.add(world.ticket)
    db_session.commit()
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 5, 6), row(world.alex, world.jane, 8, 9)]
    assert confirm_rows(client, world, rows).status_code == 200
    parts = parts_of(db_session, world.ticket)
    assert len(parts) == 3
    for part, expected in zip(parts, ([JANE], [BEE], [JANE])):
        assert part.type == TicketType.SERVICE_REQUEST and part.triaged_at is not None and part.requester_email == REQUESTER
        assert part.status == TicketStatus.SCHEDULED and part.category_id == world.ticket.category_id
        assert [c.target_address for c in changes_of(db_session, part)] == expected
        (event,) = events_of(db_session, part, agent_mailbox.EVENT_CONFIRMED)
        assert event.detail == NOTE  # the agent's note is recorded on every part
        assert db_session.exec(select(AuditLog).where(AuditLog.entity_id == part.id, AuditLog.action == agent_mailbox.AUDIT_ACTION)).one().detail == NOTE
    assert not changes_of(db_session, world.ticket)  # the original keeps the email, not the changes
    assert reload(db_session, world.ticket).status == TicketStatus.SCHEDULED  # its status follows its parts


def test_the_parts_run_on_their_own_and_the_ticket_is_refused_the_card_again(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 5, 6)]
    assert confirm_rows(client, world, rows).status_code == 200
    first, second = parts_of(db_session, world.ticket)
    (change,) = changes_of(db_session, first)
    assert run(db_session, change.starts_at + timedelta(minutes=1)) == 1
    assert reload(db_session, first).status == TicketStatus.RESOLVED and reload(db_session, second).status == TicketStatus.SCHEDULED
    again = post_rows(client, world, [row(world.alex, world.jane, 12, 13)])  # the original holds nothing itself: its parts do
    assert again.status_code == 400 and "cannot be set up on this ticket" in again.text and not changes_of(db_session, world.ticket)


def test_a_ticket_with_a_live_change_is_refused_for_several_requests_too(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    assert confirm_rows(client, world, [row(world.alex, world.jane, 2, 3)]).status_code == 200
    rows = [row(world.alex, world.jane, 5, 6), row(world.alex, world.bee, 8, 9)]
    response = confirm_rows(client, world, rows)
    assert response.status_code == 400 and "cannot be set up on this ticket" in response.text
    assert not parts_of(db_session, world.ticket) and len(changes_of(db_session, world.ticket)) == 1


# ---- The owner's one summary -------------------------------------------------------------------------------------------------------


def test_the_mailbox_is_the_requesters_so_the_card_sends_no_owner_summary_and_each_part_resolves_on_its_own(client, db_session, world, dev_mail):
    give_the_ticket_a_category(db_session, world)
    rows = [row(None, world.jane, 2, 3), row(None, world.bee, 5, 6), row(None, world.jane, 8, 9)]
    assert confirm_rows(client, world, rows).status_code == 200
    assert not [m for m in mails(db_session, MAILBOX_CHANGE) if m.to_address == REQUESTER]  # the requester owns it: told by the ticket's notes
    assert {c.owner_address for part in parts_of(db_session, world.ticket) for c in changes_of(db_session, part)} == {REQUESTER}
    for part in parts_of(db_session, world.ticket):
        (change,) = changes_of(db_session, part)
        run(db_session, change.starts_at + timedelta(minutes=1))
        assert reload(db_session, part).status == TicketStatus.RESOLVED


def test_a_posted_owner_is_ignored_and_the_person_is_required(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    first = row(None, world.jane, 2, 3, owner_object_id=oid(world.bee), owner_name="Bee Owner")
    assert confirm_rows(client, world, [first]).status_code == 200
    assert {c.owner_address for c in changes_of(db_session, world.ticket)} == {REQUESTER}


def test_an_empty_person_is_refused_by_change_for_each_kind(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(None, world.jane, 2, 3, kind="forwarding"), row(None, world.jane, 5, 6, kind="forwarding", target_object_id="")]
    response = post_rows(client, world, rows)
    assert response.status_code == 400 and "Change 2: Choose who to forward to" in response.text and nothing_made(db_session, world.ticket)
    rows = [row(None, world.jane, 2, 3, kind="full_access"), row(None, world.jane, 5, 6, kind="full_access", target_object_id="")]
    response = post_rows(client, world, rows)
    assert response.status_code == 400 and "Change 2: Choose who gets access" in response.text


# ---- Every check applies to every row -------------------------------------------------------------------------------------------


def test_overlapping_rows_of_the_same_form_are_refused_and_nothing_is_made(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    same = [row(world.alex, world.jane, 2, 5), row(world.alex, world.jane, 4, 7)]
    response = confirm_rows(client, world, same)
    assert response.status_code == 400 and "Changes 1 and 2 both give Jane Friend Full access" in response.text
    forwarding = [row(world.alex, world.jane, 2, 5, kind="forwarding"), row(world.alex, world.jane, 4, 7, kind="forwarding")]
    response = confirm_rows(client, world, forwarding)
    assert response.status_code == 400 and "Changes 1 and 2 both forward Alex Owner's mail to Jane Friend" in __import__('html').unescape(response.text)
    assert nothing_made(db_session, world.ticket) and not parts_of(db_session, world.ticket)
    touching = [row(world.alex, world.jane, 2, 3, kind="forwarding"), row(world.alex, world.bee, 3, 4, kind="forwarding", start_time="17:00")]
    touching[0]["end_time"] = "17:00"
    assert confirm_rows(client, world, touching).status_code == 200  # the second starts exactly when the first ends


def test_overlapping_forwards_to_different_people_on_one_mailbox_are_accepted(client, db_session, world):
    """One inbox rule for each change (#403): two people at once is fine; the same window makes one request, one change for each."""
    give_the_ticket_a_category(db_session, world)
    both = [row(world.alex, world.jane, 2, 5, kind="forwarding"), row(world.alex, world.bee, 2, 5, kind="forwarding")]
    assert confirm_rows(client, world, both).status_code == 200
    db_session.expire_all()
    changes = db_session.exec(select(MailboxChange).order_by(MailboxChange.id)).all()
    assert [c.target_address for c in changes] == ["jane@example.com", "bee@example.com"] and all(c.keep_copy for c in changes)


def test_the_note_is_required_and_every_row_has_its_checks(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.alex, 5, 6)]  # the owner is also the person
    response = post_rows(client, world, rows)
    assert response.status_code == 400 and "Change 2:" in response.text and "cannot go to the person whose mailbox it is" in response.text
    assert post_rows(client, world, [row(world.alex, world.jane, 2, 3)], note="").status_code == 400
    assert nothing_made(db_session, world.ticket)


def test_more_than_ten_rows_are_refused(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(world.alex, world.jane, 2 * i, 2 * i + 1) for i in range(1, 12)]
    response = post_rows(client, world, rows)
    assert response.status_code == 400 and "at most 10 changes" in response.text
    assert nothing_made(db_session, world.ticket)


def test_a_confirmation_counts_only_for_the_rows_it_was_shown_for(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    shown = [row(world.alex, world.jane, 2, 3)]
    token = token_of(shown)
    changed = shown + [row(world.alex, world.bee, 5, 6)]  # a row was added after the check
    response = post_rows(client, world, changed, confirmed=True, token=token)
    assert response.status_code == 200 and 'id="mb-check"' in response.text  # the check again, not the changes
    assert nothing_made(db_session, world.ticket) and not parts_of(db_session, world.ticket)


# ---- Review follow-ups -------------------------------------------------------------------------------------------------------


def test_more_requests_than_the_sub_ticket_limit_are_refused_at_the_check(client, db_session, world):
    from app.settings_store import MAX_SUB_TICKETS, set_setting

    give_the_ticket_a_category(db_session, world)
    set_setting(db_session, MAX_SUB_TICKETS, "2")
    db_session.commit()
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 5, 6), row(world.alex, world.jane, 8, 9)]
    response = post_rows(client, world, rows)  # the check itself says so
    assert response.status_code == 400 and "at most 2 sub-tickets" in response.text
    assert nothing_made(db_session, world.ticket) and not parts_of(db_session, world.ticket)


def test_a_ticket_without_a_category_cannot_be_split_and_the_check_says_so(client, db_session, world):
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 5, 6)]
    response = post_rows(client, world, rows)
    assert response.status_code == 400 and "no category, impact and urgency" in response.text and nothing_made(db_session, world.ticket)


# ---- One kind of change on a card ---------------------------------------------------------------------------------------------


def test_forwarding_and_access_rows_cannot_be_mixed_on_one_card(client, db_session, world):
    give_the_ticket_a_category(db_session, world)
    rows = [row(world.alex, world.jane, 2, 3, kind="forwarding"), row(world.alex, world.bee, 5, 6, kind="full_access")]
    response = post_rows(client, world, rows)
    assert response.status_code == 400 and "one kind of change" in response.text and nothing_made(db_session, world.ticket)


def test_the_tickets_kind_of_request_decides_the_kind_on_the_card(client, db_session, world):
    from app.request_types import TypeDefaults, create_request_type
    from tests.conftest import create_category

    category = create_category(db_session, world.team, "Mailbox kinds")
    defaults = TypeDefaults(world.team.id, category.id, "low", "low")
    forwarding = create_request_type(db_session, "Forward my mail", "", None, 71, defaults=defaults, mailbox_action="forwarding")
    access = create_request_type(db_session, "Mailbox access", "", None, 72, defaults=defaults, mailbox_action="full_access")
    db_session.commit()
    give_the_ticket_a_category(db_session, world)
    world.ticket.request_type_id = forwarding.id
    db_session.add(world.ticket)
    db_session.commit()
    card = client.get(f"/tickets/{world.ticket.number}?action=mailbox").text  # no question: the type says forwarding
    assert "Keep a copy" not in card and "IT Support forwarding" in card and "Give access to" not in card and "What kind of change is this?" not in card
    refused = post_rows(client, world, [row(world.alex, world.jane, 2, 3, kind="full_access")])
    assert refused.status_code == 400 and "This request is for forwarding" in refused.text and nothing_made(db_session, world.ticket)
    world.ticket.request_type_id = access.id
    db_session.add(world.ticket)
    db_session.commit()
    card = client.get(f"/tickets/{world.ticket.number}?action=mailbox").text
    assert "Give access to" in card and "Keep a copy" not in card
    refused = post_rows(client, world, [row(world.alex, world.jane, 2, 3, kind="forwarding")])
    assert refused.status_code == 400 and "This request is for mailbox access" in refused.text
    assert post_rows(client, world, [row(world.alex, world.jane, 2, 3, kind="both")]).status_code == 200  # the check
