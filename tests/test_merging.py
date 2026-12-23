"""#381: merging duplicate tickets (app/merging.py, app/routers/merging.py). The survivor gains the others' messages, files and
followers; the merged tickets close as "Merged into ...", read-only, their numbers still working; their requesters follow the
survivor and are emailed (a setting). Refusals are decided in one place."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select

from app import inbound, merging
from app.attachments import store_attachment
from app.config import settings
from app.database import engine
from app.inbound import REPLY_ADDED, ingest_mail
from app.merging import MergeError, build_plan, merge_tickets, refusal
from app.messages import add_note, record_inbound
from app.models import (
    MembershipLevel, Attachment, AuditLog, Message, MessageDirection, OutboundEmail, RelatedTicket, Ticket, TicketEvent, TicketFollower, TicketStatus,
    TicketType, User, UserRole,
)
from app.outbox import MERGE_NOTICE
from app.settings_store import MERGE_EMAIL_ENABLED, set_setting
from app.storage import LocalStorage
from app.ticket_service import create_ticket
from app.models import TicketSource
from app.visibility import access_context
from tests.conftest import add_membership, create_category, create_team, login_as, set_role
from tests.test_inbound_mail import mail
from tests.test_triage import agent

PDF = b"%PDF-1.7\n" + b"x" * 32


def make(db_session, team, subject, requester, *, triage=True, client=None, category=None):
    """A ticket made the way intake makes one; triaged through the page when asked (the agent must be signed in)."""
    ticket = create_ticket(
        db_session, subject=subject, requester_email=requester, source=TicketSource.EMAIL, team_id=team.id if team else None,
    )
    db_session.commit()
    if triage:
        response = client.post(
            f"/tickets/{ticket.number}/triage",
            data={"ticket_type": "incident", "impact": "low", "urgency": "low", "category_id": category.id},
        )
        assert response.status_code == 200
    db_session.refresh(ticket)
    return ticket


@pytest.fixture(autouse=True)
def mail_on(monkeypatch):
    """The outbox only queues mail when sending is not off."""
    monkeypatch.setattr(settings, "mail_sending", "dev")


def world(client, db_session, count=3):
    """A Service Desk agent (signed in) and `count` triaged tickets from different requesters, oldest first."""
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Hardware")
    agent_id = agent(client, db_session, member_of=[team])
    names = ["priya@example.com", "tom@example.com", "aisha@example.com", "dee@example.com"]
    tickets = [make(db_session, team, f"Outlook crash {i}", names[i], client=client, category=category) for i in range(count)]
    return tickets, team, db_session.get(User, agent_id)


def levels(db_session, user):
    db_session.expire_all()
    return access_context(db_session, db_session.get(User, user.id))


def do_merge(db_session, user, survivor, *sources, **kwargs):
    result = merge_tickets(db_session, db_session.get(User, user.id), levels(db_session, user), survivor.number, [s.number for s in sources], **kwargs)
    db_session.commit()
    return result


def fresh(db_session, ticket):
    db_session.expire_all()
    return db_session.get(Ticket, ticket.id)


def event_types(db_session, ticket):
    db_session.expire_all()
    return [e.event_type for e in db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id).order_by(TicketEvent.id)).all()]


# ---- What a merge does ---------------------------------------------------------------------------------------


def test_the_messages_move_to_the_survivor_keeping_their_date_and_remembering_where_they_came_from(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    first = record_inbound(db_session, other, sender="tom@example.com", body="It crashes on PDFs", channel="email")
    first.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    db_session.add(first)
    note = add_note(db_session, other, user, "Same laptop build as Priya")
    db_session.commit()

    do_merge(db_session, user, keep, other)

    db_session.expire_all()
    moved = db_session.get(Message, first.id)
    assert (moved.ticket_id, moved.merged_from_ticket_id, moved.body) == (keep.id, other.id, "It crashes on PDFs")
    assert moved.created_at < datetime.now(timezone.utc) - timedelta(days=1)  # true time order: the date is untouched
    assert (db_session.get(Message, note.id).ticket_id, db_session.get(Message, note.id).direction) == (keep.id, MessageDirection.INTERNAL)
    own = db_session.exec(select(Message).where(Message.ticket_id == keep.id, Message.merged_from_ticket_id.is_(None))).all()
    assert all(m.merged_from_ticket_id is None for m in own)  # the survivor's own messages are not tagged


def test_files_move_with_their_messages_and_the_blob_is_not_copied(client, db_session, tmp_path):
    (keep, other, _), _, user = world(client, db_session)
    message = record_inbound(db_session, other, sender="tom@example.com", body="Screenshot", channel="email")
    stored = store_attachment(db_session, LocalStorage(str(tmp_path)), ticket=other, filename="crash.pdf", data=PDF, message=message)
    db_session.commit()
    key = stored.blob_key

    result = do_merge(db_session, user, keep, other)

    db_session.expire_all()
    moved = db_session.get(Attachment, stored.id)
    assert (moved.ticket_id, moved.message_id, moved.blob_key) == (keep.id, message.id, key)
    assert result.files == 1 and len(db_session.exec(select(Attachment)).all()) == 1


def test_the_merged_ticket_is_closed_points_at_the_survivor_and_both_sides_record_it(client, db_session):
    (keep, other, _), _, user = world(client, db_session)

    do_merge(db_session, user, keep, other)

    other, keep = fresh(db_session, other), fresh(db_session, keep)
    assert (other.status, other.merged_into_id, other.merged_by_id) == (TicketStatus.CLOSED, keep.id, user.id)
    assert other.closed_at is not None and other.merged_at is not None
    assert keep.status != TicketStatus.CLOSED and keep.merged_into_id is None
    assert "merged_into" in event_types(db_session, other) and "merged_in" in event_types(db_session, keep)
    actions = [(a.entity_id, a.action) for a in db_session.exec(select(AuditLog).where(AuditLog.action == "ticket_merged")).all()]
    assert (other.id, "ticket_merged") in actions and (keep.id, "ticket_merged") in actions
    # Closed by the merge, not by a person closing it: no status change to Closed, so no closing email or feedback request
    closing = [e for e in db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == other.id, TicketEvent.event_type == "status_changed")).all() if e.to_value == "closed"]
    assert closing == []
    assert not db_session.exec(select(OutboundEmail).where(OutboundEmail.ticket_id == other.id, OutboundEmail.kind == "resolution")).all()


def test_the_survivor_keeps_its_own_subject_requester_team_assignee_and_priority(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    before = (keep.subject, keep.requester_email, keep.team_id, keep.assigned_agent_id, keep.priority, keep.status)

    do_merge(db_session, user, keep, other)

    keep = fresh(db_session, keep)
    assert (keep.subject, keep.requester_email, keep.team_id, keep.assigned_agent_id, keep.priority, keep.status) == before


def test_followers_move_and_the_requesters_become_followers_marked_as_added_by_merge(client, db_session):
    (keep, other, third), _, user = world(client, db_session)
    db_session.add(TicketFollower(ticket_id=other.id, email="dee@example.com", added_by_email="tom@example.com"))
    db_session.commit()

    result = do_merge(db_session, user, keep, other, third)

    db_session.expire_all()
    followers = {f.email: f for f in db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == keep.id)).all()}
    assert set(followers) == {"dee@example.com", "tom@example.com", "aisha@example.com"}
    assert all(f.merged_from_ticket_id for f in followers.values())
    assert followers["dee@example.com"].merged_from_ticket_id == other.id  # moved
    assert followers["tom@example.com"].merged_from_ticket_id == other.id  # the requester
    assert result.followers == 3
    assert not db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == other.id)).all()


def test_unticking_the_requester_follow_leaves_them_off_but_still_moves_the_followers(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    db_session.add(TicketFollower(ticket_id=other.id, email="dee@example.com", added_by_email="tom@example.com"))
    db_session.commit()

    do_merge(db_session, user, keep, other, add_requesters=False)

    db_session.expire_all()
    emails = {f.email for f in db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == keep.id)).all()}
    assert emails == {"dee@example.com"}


def test_a_follower_the_survivor_already_has_is_not_added_twice_and_the_survivors_own_requester_is_never_a_follower(client, db_session):
    (keep, other, _), team, user = world(client, db_session)
    same = make(db_session, team, "Same person", "priya@example.com", triage=False)
    db_session.add(TicketFollower(ticket_id=keep.id, email="dee@example.com", added_by_email="x@example.com"))
    db_session.add(TicketFollower(ticket_id=other.id, email="dee@example.com", added_by_email="x@example.com"))
    db_session.commit()

    do_merge(db_session, user, keep, other, same)

    db_session.expire_all()
    emails = [f.email for f in db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == keep.id)).all()]
    assert sorted(emails) == ["dee@example.com", "tom@example.com"]  # priya is the requester of keep


def test_merging_a_survivor_that_already_has_merged_tickets_repoints_them_so_there_are_no_chains(client, db_session):
    (first, second, third), _, user = world(client, db_session)
    do_merge(db_session, user, second, third)
    assert fresh(db_session, third).merged_into_id == second.id

    do_merge(db_session, user, first, second)

    assert fresh(db_session, third).merged_into_id == first.id
    assert fresh(db_session, second).merged_into_id == first.id
    # the message that moved twice still says where it was first written
    moved = db_session.exec(select(Message).where(Message.merged_from_ticket_id.is_not(None))).all()
    assert all(m.ticket_id == first.id for m in moved)


def test_the_merged_tickets_assignee_hears_of_it_unless_they_also_work_the_survivor(client, db_session):
    (keep, other, third), _, user = world(client, db_session)
    other_agent = login_as(client, "second@example.com", "Second Agent")
    set_role(db_session, other_agent, UserRole.AGENT)
    login_as(client, "agent@example.com")
    for ticket in (other, third):
        db_session.refresh(ticket)
    other.assigned_agent_id, third.assigned_agent_id = other_agent, user.id
    keep.assigned_agent_id = user.id
    db_session.add_all([other, third, keep])
    db_session.commit()
    from app.models import Notification

    do_merge(db_session, user, keep, other, third)

    rows = db_session.exec(select(Notification).where(Notification.kind == "ticket_merged")).all()
    assert [(n.user_id, n.ticket_id) for n in rows] == [(other_agent, keep.id)]


# ---- The email ---------------------------------------------------------------------------------------------


def queued(db_session):
    db_session.expire_all()
    return db_session.exec(select(OutboundEmail).where(OutboundEmail.kind == MERGE_NOTICE)).all()


def test_each_requester_is_emailed_once_about_their_own_ticket_and_never_the_survivors_requester(client, db_session):
    (keep, other, third), _, user = world(client, db_session)

    result = do_merge(db_session, user, keep, other, third)

    rows = queued(db_session)
    assert sorted(r.to_address for r in rows) == ["aisha@example.com", "tom@example.com"]
    assert result.emailed == 2
    row = next(r for r in rows if r.to_address == "tom@example.com")
    message = db_session.get(Message, row.message_id)
    assert row.ticket_id == other.id and message.ticket_id == other.id  # on the merged ticket, under its own reference
    assert keep.reference in message.body and other.reference in message.body and keep.subject in message.body
    assert "priya@example.com" not in {r.to_address for r in rows}


def test_a_merged_ticket_of_the_survivors_own_requester_is_not_emailed(client, db_session):
    (keep, _, _), team, user = world(client, db_session)
    again = make(db_session, team, "Priya again", "Priya@Example.com", triage=False)

    result = do_merge(db_session, user, keep, again)

    assert queued(db_session) == [] and result.emailed == 0


def test_two_merged_tickets_of_one_requester_make_one_email_naming_both(client, db_session):
    (keep, other, _), team, user = world(client, db_session)
    again = make(db_session, team, "Tom again", "tom@example.com", triage=False)

    do_merge(db_session, user, keep, other, again)

    [row] = queued(db_session)
    body = db_session.get(Message, row.message_id).body
    assert row.to_address == "tom@example.com" and other.reference in body and again.reference in body


def test_with_the_setting_off_the_merge_happens_and_nobody_is_emailed(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    set_setting(db_session, MERGE_EMAIL_ENABLED, "off")
    db_session.commit()

    result = do_merge(db_session, user, keep, other)

    assert queued(db_session) == [] and result.emailed == 0
    assert fresh(db_session, other).merged_into_id == keep.id


def test_the_email_goes_even_when_the_merged_ticket_was_never_triaged(client, db_session):
    (keep, _, _), team, user = world(client, db_session)
    raw = make(db_session, team, "outlook crash", "leila@example.com", triage=False)

    do_merge(db_session, user, keep, raw)

    [row] = queued(db_session)
    assert row.to_address == "leila@example.com"
    from app.mail import BUILDERS
    from app.models import OutboundEmail as Row

    built = BUILDERS[MERGE_NOTICE](db_session, db_session.get(Row, row.id))
    assert built.subject.startswith(f"[{raw.reference}]") and keep.reference in built.body


def test_the_notice_wording_is_the_admin_template(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    from app.email_templates import save_template

    save_template(db_session, "merge_notice", "[{reference}] {subject}", "Folded into {survivor_reference}.", "a@example.com")
    db_session.commit()

    do_merge(db_session, user, keep, other)

    [row] = queued(db_session)
    assert db_session.get(Message, row.message_id).body == f"Folded into {keep.reference}."


def test_mail_queued_about_a_moved_message_follows_it_and_sent_mail_stays_on_the_merged_ticket(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    from app.messages import email_requester

    waiting = email_requester(db_session, other, db_session.get(User, user.id), "We are looking at it")
    db_session.commit()
    pending = db_session.exec(select(OutboundEmail).where(OutboundEmail.message_id == waiting.id)).one()
    sent = OutboundEmail(kind="reply", ticket_id=other.id, message_id=None, to_address="tom@example.com", sent_at=datetime.now(timezone.utc))
    db_session.add(sent)
    db_session.commit()

    do_merge(db_session, user, keep, other)

    db_session.expire_all()
    assert db_session.get(OutboundEmail, pending.id).ticket_id == keep.id  # the sender builds it from the survivor's messages
    assert db_session.get(OutboundEmail, sent.id).ticket_id == other.id  # history stays where it was
    from app.mail import BUILDERS

    built = BUILDERS["reply"](db_session, db_session.get(OutboundEmail, pending.id))
    assert "We are looking at it" in built.body


def test_the_merge_notice_threads_into_the_conversation_the_requester_already_had(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    ingest_mail(db_session, mail(message_id="orig", sender="tom@example.com", subject=f"[{other.reference}] Outlook crash 1", body="It crashes"))
    db_session.commit()
    do_merge(db_session, user, keep, other)
    [row] = queued(db_session)
    from app.mail_threading import reply_target

    # the mail Tom sent now sits on the survivor, but it is still the conversation the notice belongs in
    assert reply_target(db_session, db_session.get(OutboundEmail, row.id), ["tom@example.com"]) == "orig"


def test_followers_beyond_the_limit_are_not_moved_and_the_survivors_requester_by_any_address_is_never_a_follower(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    from app.followers import MAX_EXTERNAL_FOLLOWERS

    for n in range(MAX_EXTERNAL_FOLLOWERS):
        db_session.add(TicketFollower(ticket_id=keep.id, email=f"keep{n}@example.com", added_by_email="x@example.com"))
    db_session.add(TicketFollower(ticket_id=other.id, email="extra@example.com", added_by_email="x@example.com"))
    db_session.commit()

    do_merge(db_session, user, keep, other, add_requesters=False)

    db_session.expire_all()
    emails = {f.email for f in db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == keep.id)).all()}
    assert "extra@example.com" not in emails and len(emails) == MAX_EXTERNAL_FOLLOWERS


def test_a_number_too_big_to_be_a_ticket_number_changes_nothing_and_does_not_break_the_page(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)

    assert client.get(f"/tickets/{keep.number}?merged=99999999999999999999&mailed=1&followed=1").status_code == 200
    assert client.get("/merge", params={"number": [keep.number, 99999999999999999999]}).status_code == 200
    assert client.get("/merge", params={"number": [keep.number, other.number], "survivor": 99999999999999999999}).status_code == 200
    assert client.post("/merge", data={"number": [other.number], "survivor": 99999999999999999999}, follow_redirects=False).status_code == 303
    assert client.get(f"/tickets/{other.number}/merge-into", params={"into": "99999999999999999999"}).status_code == 200


def test_a_refusal_names_the_ticket_it_was_merged_into_only_when_the_viewer_can_open_it(client, db_session):
    (keep, other, _), team, user = world(client, db_session)
    do_merge(db_session, user, keep, other)
    mine = db_session.get(User, user.id)
    named = refusal(db_session, mine, levels(db_session, mine), fresh(db_session, other))
    assert keep.reference in named.reason and named.use_instead.id == keep.id

    # the kept ticket moves to a team this agent is not in: it is no longer theirs to open, so it is not named
    network = create_team(db_session, "Network")
    kept = fresh(db_session, keep)
    kept.team_id = network.id
    db_session.add(kept)
    db_session.commit()
    hidden = refusal(db_session, mine, levels(db_session, mine), fresh(db_session, other))
    assert keep.reference not in hidden.reason and hidden.use_instead is None
    assert "already merged into another ticket" in hidden.reason


def test_the_notice_after_a_merge_does_not_list_a_merged_ticket_the_viewer_cannot_open(client, db_session):
    (keep, other, third), team, user = world(client, db_session)
    do_merge(db_session, user, keep, other, third)
    network = create_team(db_session, "Network")
    hidden = fresh(db_session, other)
    hidden.team_id = network.id
    db_session.add(hidden)
    db_session.commit()

    page = client.get(f"/tickets/{keep.number}?merged={other.number},{third.number}&mailed=2&followed=2").text

    assert third.reference in page.split('id="merge-notice"')[1].split("</div>")[0]
    assert other.reference not in page.split('id="merge-notice"')[1].split("</div>")[0]


# ---- Merging into a part of a split ---------------------------------------------------------------------------------


def split_world(client, db_session):
    """An original split into two parts (Priya's), and two plain tickets (Tom's, Aisha's)."""
    from tests.test_splitting import split, subs_of

    (original, plain, other), team, user = world(client, db_session)
    assert split(client, original, ("Replace keyboard", "The E key sticks"), ("Install Office", "")).status_code == 200
    part, second = subs_of(db_session, original)
    return original, part, second, plain, other, user


def test_a_plain_ticket_can_be_merged_into_a_part_and_the_parts_thread_shows_what_moved(client, db_session):
    original, part, second, plain, _, user = split_world(client, db_session)
    said = record_inbound(db_session, plain, sender="tom@example.com", body="Mine does it too", channel="email")
    db_session.commit()
    status_before = (fresh(db_session, original).status, fresh(db_session, part).status)

    result = do_merge(db_session, user, part, plain)

    db_session.expire_all()
    moved = db_session.get(Message, said.id)
    assert (moved.ticket_id, moved.merged_from_ticket_id) == (part.id, plain.id)
    assert (fresh(db_session, original).status, fresh(db_session, part).status) == status_before  # the original's derived status is untouched
    assert fresh(db_session, plain).merged_into_id == part.id and result.survivor.id == part.id
    page = client.get(f"/tickets/{part.number}").text
    assert "Mine does it too" in page and f'From <a href="/tickets/{plain.number}">{plain.reference}</a>' in page
    # the family's one conversation: the moved message also shows on the original, as a part's messages do
    from app.messages import requester_visible_messages

    assert said.id in {m.id for m in requester_visible_messages(db_session, fresh(db_session, original))}
    assert fresh(db_session, second).merged_into_id is None


def test_the_notice_and_a_reply_to_it_work_for_a_merge_into_a_part(client, db_session):
    original, part, _, plain, _, user = split_world(client, db_session)
    do_merge(db_session, user, part, plain)

    [row] = queued(db_session)
    assert row.ticket_id == plain.id and row.to_address == "tom@example.com"
    body = db_session.get(Message, row.message_id).body
    assert part.reference in body and part.subject in body
    from app.mail import BUILDERS

    built = BUILDERS[MERGE_NOTICE](db_session, db_session.get(OutboundEmail, row.id))
    assert built.subject.startswith(f"[{plain.reference}]")  # the merged ticket's own thread, not the original's
    result = ingest_mail(db_session, mail(message_id="r9", sender="tom@example.com", subject=f"RE: {built.subject}", body="Thanks"))
    db_session.commit()
    assert result.outcome == REPLY_ADDED and result.ticket.id == part.id


def test_a_part_can_only_be_the_ticket_that_is_kept(client, db_session):
    original, part, second, plain, _, user = split_world(client, db_session)
    me = db_session.get(User, user.id)

    with pytest.raises(MergeError) as away:
        merge_tickets(db_session, me, levels(db_session, user), plain.number, [part.number])
    assert "it can only be the ticket that is kept" in str(away.value) and "can only be the ticket that is kept" in str(away.value)
    assert "can only be the ticket that is kept" in reason(db_session, user, part)
    assert reason(db_session, user, part, keep=True) is None
    db_session.rollback()
    assert fresh(db_session, part).merged_into_id is None


def test_nothing_can_be_merged_into_an_original_that_has_parts_and_it_cannot_be_merged_away(client, db_session):
    original, part, _, plain, _, user = split_world(client, db_session)
    me = db_session.get(User, user.id)

    assert "so nothing can be merged into it" in reason(db_session, user, original, keep=True)
    assert "Merge into one of its parts instead" in reason(db_session, user, original, keep=True)
    assert "it can only be the ticket that is kept" in reason(db_session, user, original)
    for survivor, source in ((original, plain), (plain, original)):
        with pytest.raises(MergeError):
            merge_tickets(db_session, me, levels(db_session, user), survivor.number, [source.number])
        db_session.rollback()
    assert fresh(db_session, plain).merged_into_id is None and fresh(db_session, original).merged_into_id is None


def test_two_tickets_in_a_split_cannot_be_merged_together_even_as_survivor_and_source(client, db_session):
    original, part, second, plain, _, user = split_world(client, db_session)
    me = db_session.get(User, user.id)

    with pytest.raises(MergeError):
        merge_tickets(db_session, me, levels(db_session, user), part.number, [second.number])
    db_session.rollback()
    with pytest.raises(MergeError):
        merge_tickets(db_session, me, levels(db_session, user), part.number, [original.number])
    db_session.rollback()
    assert fresh(db_session, second).merged_into_id is None


def test_in_the_queue_a_part_ticked_with_plain_tickets_is_the_survivor_and_the_other_radios_are_disabled(client, db_session):
    original, part, _, plain, other, user = split_world(client, db_session)

    page = client.get("/merge", params={"number": [plain.number, part.number, other.number]}).text

    assert f"Merge 3 tickets into {part.reference}" in page and "Part of a split: kept" in page
    assert f'value="{part.number}" checked' in page and "Suggested" not in page
    assert page.count(" disabled") >= 2 and "a ticket in a split cannot be merged away" in page
    # asking for a plain ticket as the survivor makes no difference
    again = client.get("/merge", params={"number": [plain.number, part.number], "survivor": plain.number}).text
    assert f"Merge 2 tickets into {part.reference}" in again


def test_in_the_queue_two_tickets_in_a_split_are_refused_with_a_reason_and_the_rest_carry_on(client, db_session):
    original, part, second, plain, other, user = split_world(client, db_session)

    page = client.get("/merge", params={"number": [part.number, second.number, plain.number, other.number]}).text

    assert "more than one of the ticked tickets is" in page
    assert f"Merge 2 tickets into" in page and part.reference in page.split("more than one")[0] + page.split("more than one")[1]
    assert 'id="merge-left-out"' in page


def test_the_merge_into_card_works_into_a_part_and_is_refused_from_a_part(client, db_session):
    original, part, second, plain, other, user = split_world(client, db_session)

    into_part = client.get("/merge", params={"number": [plain.number], "into": str(part.number)}).text
    assert f"Merge 2 tickets into {part.reference}" in into_part
    from_part = client.get("/merge", params={"number": [part.number], "into": str(plain.number)}).text
    assert "can only be the ticket that is kept" in from_part and "Merge 2 tickets" not in from_part
    assert 'id="merge-form"' not in from_part

    assert part.reference in client.get(f"/tickets/{plain.number}/merge-into", params={"into": str(part.number)}).text
    assert "Found" in client.get(f"/tickets/{plain.number}/merge-into", params={"into": str(part.number)}).text
    assert "so nothing can be merged into it" in client.get(f"/tickets/{plain.number}/merge-into", params={"into": str(original.number)}).text
    card = client.get(f"/tickets/{part.number}?action=merge").text
    assert "it can only be the ticket that is kept" in card and 'name="into"' not in card


def test_typing_a_ticket_number_the_agent_cannot_open_never_confirms_it_exists(client, db_session):
    (keep, other, _), team, user = world(client, db_session)
    network = create_team(db_session, "Network")
    hidden = fresh(db_session, other)
    hidden.team_id = network.id
    db_session.add(hidden)
    db_session.commit()

    same = client.get("/merge", params={"number": [other.number], "into": str(other.number)}).text
    gone = client.get("/merge", params={"number": [keep.number], "into": "99999"}).text
    card = client.get(f"/tickets/{keep.number}/merge-into", params={"into": str(other.number)}).text

    assert "cannot be merged into itself" not in same and f"There is no ticket {other.number} that you can open" in same
    assert f"There is no ticket {other.number} that you can open" in card and "Found" not in card
    assert "There is no ticket" in gone


def test_a_reply_in_the_portal_to_a_merged_ticket_is_kept_even_when_the_person_cannot_be_made_a_follower(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    from app.followers import MAX_EXTERNAL_FOLLOWERS

    for n in range(MAX_EXTERNAL_FOLLOWERS):
        db_session.add(TicketFollower(ticket_id=keep.id, email=f"keep{n}@example.com", added_by_email="x@example.com"))
    db_session.commit()
    do_merge(db_session, user, keep, other, add_requesters=False)
    login_as(client, "tom@example.com", "Tom Brennan")

    response = client.post(f"/portal/{other.number}/comment", data={"body": "any news?"})

    assert response.status_code == 200
    db_session.expire_all()
    reply = db_session.exec(select(Message).where(Message.body == "any news?")).one()
    assert (reply.ticket_id, reply.merged_from_ticket_id) == (keep.id, other.id)


def test_anonymising_a_requester_also_deletes_the_files_a_merge_moved_off_their_ticket(client, db_session, tmp_path):
    (keep, other, _), _, user = world(client, db_session)
    sent = add_note(db_session, other, db_session.get(User, user.id), "attached the config")
    stored = store_attachment(db_session, LocalStorage(str(tmp_path)), ticket=other, filename="vpn-config.pdf", data=PDF, message=sent)
    db_session.commit()
    do_merge(db_session, user, keep, other)
    from app import anonymisation
    from app.person_data import find_person

    anonymisation.anonymise(db_session, find_person(db_session, "tom@example.com"), db_session.get(User, user.id), n=1, close_open=True)
    db_session.commit()

    db_session.expire_all()
    assert db_session.get(Attachment, stored.id) is None


# ---- What is refused ----------------------------------------------------------------------------------------


def reason(db_session, user, ticket, keep=False):
    found = refusal(db_session, db_session.get(User, user.id), levels(db_session, user), fresh(db_session, ticket), keep=keep)
    return found.reason if found else None


def test_a_finished_ticket_is_refused_on_either_side_with_the_right_wording(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    other.status = TicketStatus.RESOLVED
    db_session.add(other)
    db_session.commit()

    assert "Finished tickets cannot be merged" in reason(db_session, user, other)
    assert "so nothing can be merged into it" in reason(db_session, user, other, keep=True)
    with pytest.raises(MergeError):
        merge_tickets(db_session, db_session.get(User, user.id), levels(db_session, user), keep.number, [other.number])
    assert fresh(db_session, other).merged_into_id is None


def test_a_major_incident_with_linked_tickets_is_refused_but_one_without_links_is_not(client, db_session):
    (keep, major, child), _, user = world(client, db_session)
    major.type = TicketType.MAJOR_INCIDENT
    child.linked_parent_id = major.id
    db_session.add_all([major, child])
    db_session.commit()

    assert "is a Major incident with 1 linked ticket" in reason(db_session, user, major)
    assert "Unlink them first" in reason(db_session, user, major)
    child.linked_parent_id = None
    db_session.add(child)
    db_session.commit()
    assert reason(db_session, user, major) is None


def test_tickets_in_a_split_are_refused_whether_the_original_or_a_part(client, db_session):
    (keep, original, _), _, user = world(client, db_session)
    from tests.test_splitting import split, subs_of

    assert split(client, original, ("One", ""), ("Two", "")).status_code == 200
    part, _ = subs_of(db_session, original)

    assert "is part of a split" in reason(db_session, user, part)  # as a ticket to merge away; it can still be kept
    assert "was split into 2 tickets" in reason(db_session, user, original)


def test_a_ticket_already_merged_points_to_where_it_went(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    do_merge(db_session, user, keep, other)

    text = reason(db_session, user, other)

    assert f"already merged into {keep.reference}" in text and f"Enter {keep.reference} instead" in text


def test_a_ticket_at_the_msp_or_waiting_for_approval_is_refused(client, db_session):
    (keep, at_msp, waiting), _, user = world(client, db_session)
    at_msp.status, at_msp.msp_ticket_number = TicketStatus.WITH_MSP, "MSP-55021"
    waiting.status = TicketStatus.AWAITING_APPROVAL
    db_session.add_all([at_msp, waiting])
    db_session.commit()

    assert "sent to the MSP (their ticket MSP-55021)" in reason(db_session, user, at_msp)
    assert "Take it back from the MSP first" in reason(db_session, user, at_msp)
    assert "waiting for approval" in reason(db_session, user, waiting)


def test_a_ticket_the_agent_cannot_work_is_refused_and_one_they_cannot_open_is_not_found(client, db_session):
    (keep, mine, _), team, user = world(client, db_session)
    network = create_team(db_session, "Network")
    category = create_category(db_session, network, "Net")
    theirs = create_ticket(db_session, subject="Firewall", requester_email="x@example.com", source=TicketSource.EMAIL, team_id=network.id)
    theirs.triaged_at = datetime.now(timezone.utc)
    theirs.status, theirs.category_id = TicketStatus.OPEN, category.id
    db_session.add(theirs)
    db_session.commit()

    add_membership(db_session, user.id, network.id, MembershipLevel.VIEWER)
    assert reason(db_session, user, theirs) == "You cannot work on " + theirs.reference + ". It belongs to the Network team."
    # an agent with no team at all cannot open a triaged ticket: the answer does not confirm it exists
    loner = login_as(client, "loner@example.com", "Loner")
    set_role(db_session, loner, UserRole.AGENT)
    found = refusal(db_session, db_session.get(User, loner), levels(db_session, db_session.get(User, loner)), fresh(db_session, mine))
    assert found.reason == f"There is no ticket {mine.number} that you can open. Check the number." and found.reference is None


def test_confirming_with_a_refused_ticket_changes_nothing_and_says_why(client, db_session):
    (keep, other, third), _, user = world(client, db_session)
    third.status = TicketStatus.RESOLVED
    db_session.add(third)
    db_session.commit()
    record_inbound(db_session, other, sender="tom@example.com", body="hello", channel="email")
    db_session.commit()

    response = client.post("/merge", data={"number": [keep.number, other.number, third.number], "survivor": keep.number, "add_followers": "1"})

    assert response.status_code == 409
    assert "Nothing was merged" in response.text and "Finished tickets cannot be merged" in response.text
    assert fresh(db_session, other).merged_into_id is None and queued(db_session) == []
    assert db_session.exec(select(Message).where(Message.merged_from_ticket_id.is_not(None))).all() == []


# ---- The pages --------------------------------------------------------------------------------------------


def test_the_queue_offers_merge_next_to_resolve(client, db_session):
    world(client, db_session)

    page = client.get("/tickets").text

    assert 'formaction="/merge"' in page and "Merge selected tickets" in page


def test_the_merge_page_lists_the_choices_suggests_the_oldest_triaged_and_previews_what_moves(client, db_session):
    (keep, other, third), _, user = world(client, db_session)
    record_inbound(db_session, other, sender="tom@example.com", body="hello", channel="email")
    db_session.commit()

    page = client.get("/merge", params={"number": [keep.number, other.number, third.number]}).text

    assert "Merge 3 tickets" in page and "Suggested: oldest triaged" in page
    assert f"Merge 3 tickets into {keep.reference}" in page
    assert "Merged into" in page and "Email to Tom" in page
    assert queued(db_session) == []  # a preview changes nothing
    assert fresh(db_session, other).merged_into_id is None


def test_changing_the_survivor_redraws_only_the_preview(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)

    partial = client.get(
        "/merge", params={"number": [keep.number, other.number], "survivor": other.number, "followers_set": "1"}, headers={"HX-Request": "true", "HX-Target": "merge-preview"},
    ).text

    assert f"Merge 2 tickets into {other.reference}" in partial and "<h1" not in partial


def test_the_preview_warns_when_a_merged_ticket_has_a_higher_priority_and_says_the_requesters_will_see_the_conversation(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)
    other.priority, keep.priority = "p2", "p4"
    db_session.add_all([other, keep])
    db_session.commit()

    page = client.get("/merge", params={"number": [keep.number, other.number]}).text

    assert "Merging does not change the priority" in page
    assert "can read" in page and "including what" in page  # the consequence of the follower tick is stated


def test_an_untriaged_survivor_stays_in_new_and_the_page_says_so(client, db_session):
    (keep, other, _), team, user = world(client, db_session)
    raw_one = make(db_session, team, "outlook crash", "leila@example.com", triage=False)
    raw_two = make(db_session, team, "outlook not working", "sam@example.com", triage=False)

    page = client.get("/merge", params={"number": [raw_one.number, raw_two.number]}).text
    assert "stays in New" in page and "Needs triage" in page

    do_merge(db_session, user, raw_one, raw_two)
    assert fresh(db_session, raw_one).status == TicketStatus.NEW and fresh(db_session, raw_one).triaged_at is None
    assert fresh(db_session, raw_two).merged_into_id == raw_one.id  # merged without ever being triaged


def test_one_ticked_ticket_asks_for_the_number_to_merge_into(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)

    page = client.get("/merge", params={"number": [other.number]}).text

    assert f"Merge {other.reference} into another ticket" in page and 'name="into"' in page
    assert "Merge 1 tickets" not in page


def test_nothing_mergeable_has_no_confirm_button(client, db_session):
    (keep, major, _), _, user = world(client, db_session)
    major.type = TicketType.MAJOR_INCIDENT
    db_session.add(major)
    child = make(db_session, None, "x", "z@example.com", triage=False)
    child.linked_parent_id = major.id
    db_session.add(child)
    db_session.commit()

    page = client.get("/merge", params={"number": [major.number, 9999]}).text

    assert "None of the 2 ticked tickets can be merged" in page and "Major incident with 1 linked ticket" in page
    assert "There is no ticket 9999" in page
    assert 'id="merge-form"' not in page and "Merge 2 tickets" not in page and "Back to the queue" in page


def test_some_refused_leaves_them_out_and_lists_each_with_its_reason(client, db_session):
    (keep, other, finished), _, _ = world(client, db_session)
    finished.status = TicketStatus.RESOLVED
    db_session.add(finished)
    db_session.commit()

    page = client.get("/merge", params={"number": [keep.number, other.number, finished.number]}).text

    assert "1 of the 3 ticked ticket" in page and "left out" in page and "Finished tickets cannot be merged" in page
    assert f"Merge 2 tickets into {keep.reference}" in page


def test_confirm_goes_to_the_survivor_which_says_what_happened_and_tags_the_moved_messages(client, db_session):
    (keep, other, third), _, _ = world(client, db_session)
    record_inbound(db_session, other, sender="tom@example.com", body="Screenshot attached", channel="email")
    db_session.commit()

    response = client.post(
        "/merge", data={"number": [keep.number, other.number, third.number], "survivor": keep.number, "add_followers": "1"}, follow_redirects=False,
    )

    assert response.status_code == 303 and response.headers["location"].startswith(f"/tickets/{keep.number}?merged=")
    page = client.get(response.headers["location"]).text
    assert "into this ticket." in page and "2 requesters emailed" in page and "added by merge" in page.lower()
    assert f'From <a href="/tickets/{other.number}">{other.reference}</a>' in page
    assert "Merged into this ticket (2)" in page and "Screenshot attached" in page


def test_the_notice_after_a_merge_only_names_tickets_that_really_were_merged_into_this_one(client, db_session):
    (keep, other, third), _, _ = world(client, db_session)

    page = client.get(f"/tickets/{keep.number}?merged={third.number}&mailed=7&followed=9").text

    assert "id=\"merge-notice\"" not in page  # third was never merged into keep: nothing is claimed


def test_the_merged_ticket_page_is_read_only_and_points_at_the_survivor(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)
    record_inbound(db_session, other, sender="tom@example.com", body="Still crashing today", channel="email")
    db_session.commit()
    client.post("/merge", data={"number": [keep.number, other.number], "survivor": keep.number})

    page = client.get(f"/tickets/{other.number}").text

    assert f"Merged into {keep.reference}" in page and f'href="/tickets/{keep.number}"' in page
    assert "Moved to" in page and "Still crashing today" in page
    assert 'id="tp-chips"' not in page  # no Reply to user, Add note, Resolve or Merge: nothing can be done on it
    assert client.post(f"/tickets/{other.number}/note", data={"body": "late note"}).status_code == 403
    assert client.post(f"/tickets/{other.number}/assign").status_code == 403
    assert not db_session.exec(select(Message).where(Message.body == "late note")).all()


def test_a_merged_ticket_that_was_never_triaged_cannot_be_triaged_claimed_or_noted(client, db_session):
    (keep, _, _), team, user = world(client, db_session)
    raw = make(db_session, team, "outlook crash", "leila@example.com", triage=False)
    do_merge(db_session, user, keep, raw)

    page = client.get(f"/tickets/{raw.number}").text

    assert "?action=triage" not in page and "Assign to me" not in page and "?action=note" not in page
    category = create_category(db_session, team, "Other things")
    triage = client.post(f"/tickets/{raw.number}/triage", data={"ticket_type": "incident", "impact": "low", "urgency": "low", "category_id": category.id})
    assert triage.status_code in (400, 403)
    assert client.post(f"/tickets/{raw.number}/note", data={"body": "late note"}).status_code == 403
    assert client.post(f"/tickets/{raw.number}/assign").status_code == 403
    after = fresh(db_session, raw)
    assert after.triaged_at is None and after.assigned_agent_id is None and after.status == TicketStatus.CLOSED


def test_team_activity_shows_the_merge_in_words(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    do_merge(db_session, user, keep, other)

    page = client.get("/tickets/activity").text

    assert f"Merged {other.tag} into this ticket" in page and f"Merged into {keep.tag}" in page


def test_the_merge_into_card_is_offered_on_an_open_ticket_and_not_on_a_merged_one(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)

    assert "Merge into..." in client.get(f"/tickets/{other.number}").text
    client.post("/merge", data={"number": [keep.number, other.number], "survivor": keep.number})
    assert "Merge into..." not in client.get(f"/tickets/{other.number}").text


def test_the_card_lookup_answers_with_the_ticket_or_the_refusal(client, db_session):
    (keep, other, finished), _, _ = world(client, db_session)
    finished.status = TicketStatus.RESOLVED
    db_session.add(finished)
    db_session.commit()

    def look(value):
        return client.get(f"/tickets/{other.number}/merge-into", params={"into": value}).text

    assert keep.reference in look(str(keep.number)) and "Found" in look(f"INC-{keep.number}")
    assert "cannot be merged into itself" in look(str(other.number))
    assert "so nothing can be merged into it" in look(str(finished.number))
    assert "There is no ticket" in look("99999")


def test_a_typed_number_opens_the_merge_page_with_that_ticket_as_the_one_to_keep(client, db_session):
    (keep, other, _), _, _ = world(client, db_session)

    page = client.get("/merge", params={"number": [other.number], "into": str(keep.number)}).text

    assert f"Merge 2 tickets into {keep.reference}" in page and f'value="{keep.number}" checked' in page


# ---- The merged ticket's old number keeps working ----------------------------------------------------------------------


def test_a_reply_by_email_to_the_old_number_lands_on_the_survivor_tagged_and_never_reopens_the_merged_ticket(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    do_merge(db_session, user, keep, other)

    result = ingest_mail(db_session, mail(message_id="r1", sender="tom@example.com", subject=f"RE: [{other.reference}] Outlook crash 1", body="Still broken"))
    db_session.commit()

    assert result.outcome == REPLY_ADDED and result.ticket.id == keep.id
    reply = db_session.exec(select(Message).where(Message.body == "Still broken")).one()
    assert (reply.ticket_id, reply.merged_from_ticket_id) == (keep.id, other.id)
    assert fresh(db_session, other).status == TicketStatus.CLOSED
    assert len(db_session.exec(select(Ticket)).all()) == 3  # a reply after closure would have opened a follow-on ticket


def test_the_requester_sees_merged_into_and_a_link_in_the_portal_and_a_reply_goes_to_the_survivor(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    do_merge(db_session, user, keep, other)
    login_as(client, "tom@example.com", "Tom Brennan")

    page = client.get(f"/portal/{other.number}").text

    assert f"Merged into {keep.reference}" in page and f'href="/portal/{keep.number}"' in page
    assert "We merged this request into" in page and 'id="reply"' not in page
    home = client.get("/portal", params={"tab": "finished"}).text
    assert f"Merged into {keep.reference}" in home

    # a reply sent on the old number (the form posts to it) goes to the survivor and never opens a new request
    response = client.post(f"/portal/{other.number}/comment", data={"body": "any news?"})
    assert response.status_code == 200
    db_session.expire_all()
    reply = db_session.exec(select(Message).where(Message.body == "any news?")).one()
    assert (reply.ticket_id, reply.merged_from_ticket_id) == (keep.id, other.id)
    assert len(db_session.exec(select(Ticket)).all()) == 3  # nothing new was opened


def test_a_requester_who_was_not_made_a_follower_still_cannot_read_the_survivor_but_is_told_where_to_reply(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    do_merge(db_session, user, keep, other, add_requesters=False)
    login_as(client, "tom@example.com", "Tom Brennan")

    page = client.get(f"/portal/{other.number}").text

    assert "We merged this request into another request" in page and f'href="/portal/{keep.number}"' not in page
    assert client.get(f"/portal/{keep.number}").status_code == 404


# ---- Reports and data protection ---------------------------------------------------------------------------------------


def test_merged_tickets_count_as_neither_met_nor_breached_in_the_sla_report(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    do_merge(db_session, user, keep, other)
    from app.report_kit import parse_filters
    from app.reports import sla_compliance

    now = datetime.now(timezone.utc)
    filters = parse_filters(db_session, db_session.get(User, user.id), {}, now)
    report = sla_compliance(db_session, db_session.get(User, user.id), levels(db_session, user), filters, now)

    notes = dict(report.notes)
    assert notes["Left out: merged tickets"] == "1"
    everything = report.rows[-1]
    assert everything[:2] == ["All", "All"] and everything[5] == 0 and everything[6] == 0  # the merged ticket is not a resolution met or breached


def test_the_subject_access_export_finds_a_persons_messages_on_the_ticket_a_merge_moved_them_to_and_nothing_else(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    mine = record_inbound(db_session, other, sender="tom@example.com", body="my own words", channel="email")
    note = add_note(db_session, keep, user, "internal note about priya")
    record_inbound(db_session, keep, sender="priya@example.com", body="priya private words", channel="email")
    db_session.commit()
    do_merge(db_session, user, keep, other, add_requesters=False)
    from app.person_data import find_person
    from app.subject_access import _ticket_roles, _tickets

    person = find_person(db_session, "tom@example.com")
    roles, _ = _ticket_roles(db_session, person)
    sections, internal, _, _ = _tickets(db_session, person, roles, 10_000_000)

    by_ref = {s["reference"]: s for s in sections}
    survivor = by_ref[keep.reference]
    assert "messages_moved_here" in survivor["roles"]
    assert [m["body"] for m in survivor["messages"]] == ["my own words"]  # not Priya's words
    assert not any("priya" in str(i) for i in internal)


def test_anonymising_a_requester_removes_what_they_wrote_even_after_a_merge_moved_it(client, db_session):
    (keep, other, _), _, user = world(client, db_session)
    mine = record_inbound(db_session, other, sender="tom@example.com", body="my own words", channel="email")
    db_session.commit()
    do_merge(db_session, user, keep, other)
    from app import anonymisation
    from app.person_data import find_person

    anonymisation.anonymise(db_session, find_person(db_session, "tom@example.com"), db_session.get(User, user.id), n=1, close_open=True)
    db_session.commit()

    db_session.expire_all()
    assert db_session.get(Message, mine.id).body != "my own words"
    assert not db_session.exec(select(TicketFollower).where(TicketFollower.email == "tom@example.com")).all()
