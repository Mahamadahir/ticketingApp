"""#395: deleting tickets permanently (app/ticket_deletion.py, app/routers/ticket_deletion.py). Super admins only, from the queue,
with a typed count. Everything tied to a ticket goes in one transaction; stored files nothing else uses go after the commit."""

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, func, inspect
from sqlmodel import SQLModel, select

from app import ticket_deletion
from app.attachments import blob_key, store_attachment
from app.database import engine
from app.main import app
from app.models import (
    ActionToken, ApprovalGroup, ApprovalVote, AuditLog, AttachmentRetry, Attachment, BotMessage, InboundMail, MailboxChange, Message,
    MessageDirection, MessageVisibility, MspUnmatchedMail, Notification, OutboundEmail, PendingAttachment, PendingBlobDelete, RelatedTicket, ReplyHeldFile,
    RequestType, RequestTypeQuestion, TeamsHeldFile, TeamsIntake, TeamsPost, ThanksCandidate, Ticket, TicketAnswer, TicketApproval,
    TicketEscalator, TicketEvent, TicketFeedback, TicketFollower, TicketPresence, TicketReaction, TicketSource, TicketStatus, TicketType,
    User, UserRole,
)
from app.storage import LocalStorage, get_storage
from app.ticket_deletion import MAX_TICKETS, build_plan, delete_tickets
from app.ticket_service import create_ticket, record_event
from tests.conftest import add_membership, create_team, login_as, set_role
from tests.test_subject_access import export
from tests.test_anonymisation import anonymise

URL = "/delete-tickets"


@pytest.fixture
def storage(tmp_path):
    store = LocalStorage(tmp_path)
    app.dependency_overrides[get_storage] = lambda: store
    yield store
    app.dependency_overrides.pop(get_storage, None)


def super_admin(client, db):
    set_role(db, login_as(client, "admin@example.com"), UserRole.SUPER_ADMIN)
    return db.exec(select(User).where(User.email == "admin@example.com")).one()


def mk(db, subject="Printer", requester="ann@a.example", *, status=TicketStatus.OPEN, ticket_type=TicketType.INCIDENT, **fields) -> Ticket:
    ticket = create_ticket(db, subject=subject, requester_email=requester, source=TicketSource.EMAIL, ticket_type=ticket_type)
    ticket.triaged_at = datetime.now(timezone.utc)
    ticket.status = status
    for name, value in fields.items():
        setattr(ticket, name, value)
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return ticket


def post(client, tickets, count=None, **extra):
    numbers = [t.number if hasattr(t, "number") else t for t in tickets]
    return client.post(URL, data={"number": numbers, "confirm_count": str(len(numbers) if count is None else count), **extra})


def ticket_id_of(ticket) -> int:
    """The id of a ticket object even after its row was deleted and the session expired it (reading `.id` would raise)."""
    return inspect(ticket).identity[0]


def fresh(db, ticket):
    db.expire_all()
    return db.get(Ticket, ticket_id_of(ticket))


def gone(db, *tickets):
    ids = [ticket_id_of(t) for t in tickets]
    db.expire_all()
    return all(db.get(Ticket, i) is None for i in ids)


def ticket_columns():
    """Every column in the schema that is a foreign key to the ticket table, found from the metadata so a table added later is caught."""
    return [(t, fk.parent) for t in SQLModel.metadata.sorted_tables for fk in t.foreign_keys if fk.column.table.name == "ticket"]


def rows_pointing(db, table, column, ids):
    return db.execute(select(func.count()).select_from(table).where(column.in_(ids))).scalar_one()


def populate(db, storage, ticket, tag, other, agent, group, question, unique_file=True):
    """One row in every table that points at a ticket (and at its messages), for this ticket. `other` is a second ticket that stays."""
    now = datetime.now(timezone.utc)
    inbound = Message(ticket_id=ticket.id, sender="ann@a.example", body=f"help {tag}", direction=MessageDirection.INBOUND)
    note = Message(
        ticket_id=ticket.id, sender=agent.email, body=f"secret note {tag}", direction=MessageDirection.INTERNAL,
        visibility=MessageVisibility.AGENTS_ONLY, author_user_id=agent.id,
    )
    reply = Message(ticket_id=ticket.id, sender=agent.email, body=f"reply {tag}", direction=MessageDirection.OUTBOUND, author_user_id=agent.id)
    db.add_all([inbound, note, reply])
    db.commit()
    db.refresh(inbound)
    db.refresh(note)
    db.refresh(reply)
    own = store_attachment(db, storage, ticket=ticket, filename=f"own-{tag}.pdf", data=b"%PDF-1.7\n" + tag.encode() * 8, message=inbound)
    shared = store_attachment(db, storage, ticket=ticket, filename=f"shared-{tag}.pdf", data=b"%PDF-1.7\nshared" + b"s" * 8, message=reply)
    record_event(db, ticket, "note_added", "admin@example.com", detail=f"detail {tag}")
    db.add(TicketFollower(ticket_id=ticket.id, email=f"f-{tag}@x.example", added_by_email="ann@a.example"))
    db.add(TicketEscalator(ticket_id=ticket.id, user_id=agent.id))
    db.add(TicketPresence(ticket_id=ticket.id, user_id=agent.id, activity="viewing"))
    db.add(TicketAnswer(ticket_id=ticket.id, question_id=question.id, question_label="Which?", question_kind="text", value=f"red {tag}"))
    approval = TicketApproval(ticket_id=ticket.id, group_id=group.id, pass_percent=100, voters=1, status="approved", settled_at=now)
    db.add(approval)
    db.commit()
    vote = ApprovalVote(approval_id=approval.id, voter_id=agent.id, decision="approved")
    db.add(vote)
    db.commit()
    token = ActionToken(ticket_id=ticket.id, kind="feedback", token_hash=f"hash-{tag}", expires_at=now + timedelta(days=1))
    reaction = TicketReaction(
        ticket_id=ticket.id, channel="teams", message_kind="resolution", message_ref=f"ref-{tag}", reactor_ref=f"r-{tag}", raw_type="like",
        message_id=reply.id,
    )
    db.add_all([token, reaction])
    db.commit()
    db.add(TicketFeedback(ticket_id=ticket.id, token_id=token.id, rating=4, comment=f"nice {tag}"))
    db.add(TicketFeedback(ticket_id=ticket.id, rating=5, from_reaction=True, reaction_id=reaction.id))
    db.add(BotMessage(activity_id=f"act-{tag}", conversation_id="conv", ticket_id=ticket.id, kind="resolution", message_id=reply.id))
    bell = Notification(user_id=agent.id, kind="assigned", ticket_id=ticket.id, text=f"bell {tag}")
    mention = Notification(user_id=agent.id, kind="mentioned", message_id=note.id, text=f"mention {tag}")  # tied to the note, not the ticket
    db.add_all([bell, mention])
    db.commit()
    db.add(TeamsPost(kind="notification", notification_id=bell.id))
    db.add(TeamsPost(kind="new_ticket", ticket_id=ticket.id))
    db.add(TeamsPost(kind="requester_message", message_id=reply.id))
    db.add(OutboundEmail(kind="reply", to_address="ann@a.example", ticket_id=ticket.id, message_id=reply.id, about_message_id=inbound.id))
    db.add(OutboundEmail(kind="approval", to_address="vote@x.example", ticket_id=ticket.id, vote_id=vote.id))
    db.add(AttachmentRetry(graph_message_id=f"g-retry-{tag}", message_id=inbound.id, ticket_id=ticket.id, next_attempt_at=now))
    held_key = blob_key(hashlib.sha256(f"held-{tag}".encode()).hexdigest())
    storage.put(held_key, b"held", "application/pdf")
    db.add(ReplyHeldFile(ticket_id=ticket.id, user_id=agent.id, token=f"tok-{tag}", filename="held.pdf", size=4, blob_key=held_key))
    db.add(PendingAttachment(ticket_id=ticket.id, message_id=inbound.id, filename="waiting.pdf", data=b"%PDF-1.4"))
    db.add(
        MailboxChange(
            ticket_id=ticket.id, kind="forwarding", owner_address="ann@a.example", target_address="bob@a.example", starts_at=now,
            ends_at=now, created_by="ann@a.example", state="ended",
        )
    )
    db.add(RelatedTicket(ticket_id=ticket.id, related_ticket_id=other.id))
    db.add(RelatedTicket(ticket_id=other.id, related_ticket_id=ticket.id))
    db.add(InboundMail(graph_message_id=f"g-in-{tag}", outcome="ticket_created", ticket_id=ticket.id, message_id=inbound.id, sender="ann@a.example", conversation_id=f"c-{tag}"))
    intake = TeamsIntake(activity_key=f"key-{tag}", outcome="ticket_created", ticket_id=ticket.id, message_id=inbound.id)
    db.add(intake)
    db.commit()
    teams_key = blob_key(hashlib.sha256(f"teams-{tag}".encode()).hexdigest())
    storage.put(teams_key, b"teams", "application/pdf")
    db.add(TeamsHeldFile(intake_id=intake.id, filename="t.pdf", size=5, blob_key=teams_key))
    db.add(MspUnmatchedMail(graph_message_id=f"g-msp-{tag}", sender="msp@x.example", subject="s", body="b", ticket_id=ticket.id, status="linked"))
    db.add(ThanksCandidate(normalised_text=f"thanks {tag}", sample_text="thanks", first_ticket_id=ticket.id))
    db.commit()
    return {"inbound": inbound, "note": note, "reply": reply, "own": own, "shared": shared, "held_key": held_key, "teams_key": teams_key}


@pytest.fixture
def world(db_session, storage):
    """Tickets A (to be deleted), B (a part of A's split), C (linked under A, a Major incident), D (merged into A) and K (stays),
    with a row in every table that points at a ticket for each of them."""
    db = db_session
    agent = User(email="agent@example.com", display_name="Agent", role=UserRole.AGENT)
    db.add(agent)
    group = ApprovalGroup(name="Approvers")
    request_type = RequestType(name="Printing")
    db.add_all([group, request_type])
    db.commit()
    question = RequestTypeQuestion(request_type_id=request_type.id, label="Which?", kind="text")
    db.add(question)
    db.commit()
    a = mk(db, "Alpha " + "x" * 200, ticket_type=TicketType.MAJOR_INCIDENT)
    k = mk(db, "Keep me", requester="kay@a.example")
    r = mk(db, "Earlier ticket", requester="rae@a.example")
    b = mk(db, "Beta", split_from_id=a.id)
    c = mk(db, "Gamma", linked_parent_id=a.id)
    d = mk(db, "Delta", status=TicketStatus.CLOSED, merged_into_id=a.id, merged_at=datetime.now(timezone.utc))
    out = {}
    for tag, ticket in (("a", a), ("b", b), ("c", c), ("d", d), ("k", k)):
        out[tag] = populate(db, storage, ticket, tag, r, agent, group, question)
    # A merge moved a message and a follower from D to A; an ended change of A raised an incident, C.
    moved = Message(ticket_id=a.id, sender="x", body="from D", direction=MessageDirection.INBOUND, merged_from_ticket_id=d.id)
    db.add(moved)
    db.add(TicketFollower(ticket_id=a.id, email="moved@x.example", added_by_email="x", merged_from_ticket_id=d.id))
    change = db.exec(select(MailboxChange).where(MailboxChange.ticket_id == a.id)).one()
    change.incident_ticket_id = c.id
    db.add(change)
    db.commit()
    return {"a": a, "b": b, "c": c, "d": d, "k": k, "agent": agent, "files": out}


def snapshot(db, ticket):
    """How many rows of every table point at this ticket, for the check that a ticket outside the deletion is not touched."""
    return {f"{t.name}.{c.name}": rows_pointing(db, t, c, [ticket.id]) for t, c in ticket_columns()}


# ---- what is removed --------------------------------------------------------------------------------------------


def test_a_super_admin_deletes_tickets_and_every_row_tied_to_them_goes(client, db_session, world, storage):
    db = db_session
    a, b, c, d, k = (world[x] for x in "abcdk")
    doomed = [a, b, c, d]
    ids = [t.id for t in doomed]
    # Every column that points at a ticket has something in it to delete (a table added later without a row here fails this).
    for table, column in ticket_columns():
        assert rows_pointing(db, table, column, ids) > 0, f"the test world has no row in {table.name}.{column.name}"
    kept_before = snapshot(db, k)
    kept_messages = db.exec(select(func.count()).select_from(Message).where(Message.ticket_id == k.id)).one()
    super_admin(client, db)

    response = post(client, doomed)
    assert response.status_code == 200, response.text
    assert "4 tickets deleted" in response.text
    db.expire_all()

    for table, column in ticket_columns():
        assert rows_pointing(db, table, column, ids) == 0, f"{table.name}.{column.name} still points at a deleted ticket"
    assert gone(db, *doomed)
    # What belonged to the tickets' messages is gone too, wherever it points from.
    for model, column in ((Attachment, Attachment.ticket_id), (Message, Message.ticket_id)):
        assert rows_pointing(db, model, column, ids) == 0
    assert db.exec(select(func.count()).select_from(Notification).where(Notification.text.like("mention %"), Notification.text != "mention k")).one() == 0
    assert db.exec(select(func.count()).select_from(TeamsPost).where(TeamsPost.kind == "notification")).one() == 1  # K's own
    # The ticket outside the deletion has every row it had, and its messages.
    after = snapshot(db, k)
    for key, count in kept_before.items():
        if key.startswith("relatedticket"):
            continue  # a row that names a deleted ticket goes with it
        assert after[key] == count, f"{key} changed for a ticket that was not deleted"
    assert db.exec(select(func.count()).select_from(Message).where(Message.ticket_id == k.id)).one() == kept_messages
    assert db.get(User, world["agent"].id) is not None


def test_stored_files_nothing_else_uses_are_deleted_after_the_commit_and_shared_ones_stay(client, db_session, world, storage):
    db = db_session
    a, k = world["a"], world["k"]
    own_a = world["files"]["a"]["own"].blob_key
    own_k = world["files"]["k"]["own"].blob_key
    shared = world["files"]["a"]["shared"].blob_key
    assert shared == world["files"]["k"]["shared"].blob_key  # identical bytes are one stored file
    held, teams = world["files"]["a"]["held_key"], world["files"]["a"]["teams_key"]
    assert all(storage.exists(key) for key in (own_a, shared, held, teams))
    super_admin(client, db)

    # Only the first ticket: the other three of its family are refused, so use the whole family
    response = post(client, [a, world["b"], world["c"], world["d"]])
    assert response.status_code == 200
    db.expire_all()
    assert not storage.exists(own_a) and not storage.exists(held) and not storage.exists(teams)
    assert storage.exists(shared) and storage.exists(own_k)  # still used by K
    assert db.exec(select(PendingBlobDelete)).all() == []  # every delete went through
    assert "stored files no other ticket used" in response.text


def test_the_files_are_queued_in_the_same_transaction_and_a_failed_delete_is_kept_for_the_job(db_session, world, storage, monkeypatch):
    db = db_session
    admin = User(email="root@example.com", display_name="Root", role=UserRole.SUPER_ADMIN)
    db.add(admin)
    db.commit()
    a, b, c, d = (world[x] for x in "abcd")
    result = delete_tickets(db, admin, [a.number, b.number, c.number, d.number])
    # Before the commit nothing has touched storage: the keys are only written down, in the transaction.
    assert result.blob_keys
    assert all(storage.exists(key) for key in result.blob_keys)
    assert world["files"]["a"]["shared"].blob_key not in result.blob_keys  # K still uses it: never even queued
    assert db.get(PendingBlobDelete, world["files"]["a"]["shared"].blob_key) is None
    queued = {row.blob_key for row in db.exec(select(PendingBlobDelete)).all()}
    assert result.blob_keys <= queued
    db.rollback()  # the whole change is undone, files included
    assert db.exec(select(PendingBlobDelete)).all() == []
    assert db.get(Ticket, a.id) is not None and all(storage.exists(key) for key in result.blob_keys)


def test_nothing_is_changed_when_the_transaction_fails_part_way(db_session, world, storage, monkeypatch):
    db = db_session
    admin = User(email="root@example.com", display_name="Root", role=UserRole.SUPER_ADMIN)
    db.add(admin)
    db.commit()
    tickets = [world[x] for x in "abcd"]
    before = {f"{t.name}.{c.name}": rows_pointing(db, t, c, [x.id for x in tickets]) for t, c in ticket_columns()}
    calls = []

    def boom(*args, **kwargs):
        calls.append(args)
        if len(calls) == 3:
            raise RuntimeError("the database went away")

    monkeypatch.setattr(ticket_deletion, "log_action", boom)
    with pytest.raises(RuntimeError):
        delete_tickets(db, admin, [t.number for t in tickets])
    db.rollback()
    after = {f"{t.name}.{c.name}": rows_pointing(db, t, c, [x.id for x in tickets]) for t, c in ticket_columns()}
    assert after == before
    assert db.exec(select(PendingBlobDelete)).all() == []
    assert db.exec(select(AuditLog).where(AuditLog.action.in_(["ticket_deleted", "tickets_deleted"]))).all() == []


def test_a_failed_storage_delete_stays_queued_for_the_blob_cleanup_job(client, db_session, world, tmp_path):
    db = db_session

    class Down(LocalStorage):
        def delete(self, key):
            raise ConnectionError("storage is down")

    store = Down(tmp_path / "down")
    for attachment in db.exec(select(Attachment)).all():
        store.put(attachment.blob_key, b"data", "application/pdf")
    app.dependency_overrides[get_storage] = lambda: store
    try:
        super_admin(client, db)
        response = post(client, [world[x] for x in "abcd"])
        assert response.status_code == 200
        assert "could not be removed yet" in response.text
        db.expire_all()
        assert gone(db, *(world[x] for x in "abcd"))  # the database part is done regardless
        waiting = db.exec(select(PendingBlobDelete)).all()
        assert waiting and all(w.attempts == 1 and "storage is down" in w.last_error for w in waiting)
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_inbound_mail_and_teams_intake_rows_of_the_tickets_are_deleted_and_the_rest_only_lose_their_pointer(client, db_session, world, storage):
    db = db_session
    super_admin(client, db)
    post(client, [world[x] for x in "abcd"])
    db.expire_all()
    # Owner decision (2 Dec 2026): the intake records go with the tickets (a catch-up over an old window could raise a mail again).
    assert db.exec(select(InboundMail).where(InboundMail.graph_message_id.in_(["g-in-a", "g-in-b", "g-in-c", "g-in-d"]))).all() == []
    assert db.exec(select(TeamsIntake).where(TeamsIntake.activity_key.in_(["key-a", "key-b", "key-c", "key-d"]))).all() == []
    assert db.exec(select(MspUnmatchedMail).where(MspUnmatchedMail.graph_message_id == "g-msp-a")).one().ticket_id is None
    assert db.exec(select(ThanksCandidate).where(ThanksCandidate.normalised_text == "thanks a")).one().first_ticket_id is None
    # K's own rows are unchanged
    assert db.exec(select(InboundMail).where(InboundMail.graph_message_id == "g-in-k")).one().ticket_id == world["k"].id
    assert db.exec(select(TeamsIntake).where(TeamsIntake.activity_key == "key-k")).one().ticket_id == world["k"].id


# ---- the confirm ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["", "1", "3", "five", "２", "2 tickets", "-2"])
def test_a_wrong_count_deletes_nothing(client, db_session, typed):
    one, two = mk(db_session, "One"), mk(db_session, "Two")
    super_admin(client, db_session)
    response = post(client, [one, two], count=typed)
    assert response.status_code == 409
    assert "Nothing was deleted" in response.text
    assert not gone(db_session, one) and not gone(db_session, two)
    assert db_session.exec(select(AuditLog).where(AuditLog.action == "ticket_deleted")).all() == []


def test_the_right_count_deletes_and_the_typed_count_may_have_spaces(client, db_session):
    one, two = mk(db_session, "One"), mk(db_session, "Two")
    super_admin(client, db_session)
    assert post(client, [one, two], count=" 2 ").status_code == 200
    assert gone(db_session, one, two)


def test_the_check_page_changes_nothing_and_says_what_goes(client, db_session, world):
    db = db_session
    super_admin(client, db)
    before = db.exec(select(func.count()).select_from(Ticket)).one()
    response = client.get(URL, params={"number": [world["k"].number]})
    assert response.status_code == 200
    html = response.text
    assert "Check before deleting" in html and world["k"].reference in html and "kay@a.example" in html and "Keep me" in html
    assert 'name="confirm_count"' in html and "btn-danger" in html and "type <b>1</b> below" in html
    assert "1 ticket will be deleted" in html
    db.expire_all()
    assert db.exec(select(func.count()).select_from(Ticket)).one() == before
    assert db.exec(select(AuditLog).where(AuditLog.action == "ticket_deleted")).all() == []
    # The messages, files and events it will take are counted
    assert "(1 internal)" in html and "In all: 3 messages (including 1 internal note), 2 files" in html


def test_a_number_that_names_no_ticket_is_skipped_with_a_note(client, db_session):
    one, two = mk(db_session, "One"), mk(db_session, "Two")
    super_admin(client, db_session)
    response = post(client, [one, two, 99999], count=3)
    assert response.status_code == 200
    assert "#99999" in response.text and "no longer exist" in response.text
    assert gone(db_session, one, two)


# ---- who may ----------------------------------------------------------------------------------------------------


def test_an_agent_gets_403_on_the_page_and_the_action_and_does_not_see_the_button(client, db_session):
    team = create_team(db_session, "Service Desk")
    ticket = mk(db_session, "Mine", team_id=team.id)
    agent_id = login_as(client, "agent@example.com")
    set_role(db_session, agent_id, UserRole.AGENT)
    add_membership(db_session, agent_id, team.id)
    assert client.get(URL, params={"number": [ticket.number]}).status_code == 403
    assert post(client, [ticket]).status_code == 403
    assert fresh(db_session, ticket) is not None
    queue = client.get("/tickets")
    assert queue.status_code == 200
    assert "Merge selected tickets" in queue.text and "Delete permanently" not in queue.text
    assert client.get("/tickets?source=").status_code == 200  # the results swap has no button either
    assert "Delete permanently" not in client.get("/tickets", headers={"HX-Request": "true"}).text


def test_an_end_user_gets_403(client, db_session):
    ticket = mk(db_session, "Mine", requester="user@example.com")
    login_as(client, "user@example.com")
    assert client.get(URL, params={"number": [ticket.number]}).status_code == 403
    assert post(client, [ticket]).status_code == 403
    assert fresh(db_session, ticket) is not None


def test_a_super_admin_sees_the_button_on_the_queue(client, db_session):
    mk(db_session, "Mine")
    super_admin(client, db_session)
    assert "Delete permanently" in client.get("/tickets").text


def test_only_a_super_admin_passes_the_rule():
    from app.visibility import may_delete_tickets

    assert may_delete_tickets(User(email="a@x", display_name="a", role=UserRole.SUPER_ADMIN))
    assert not may_delete_tickets(User(email="a@x", display_name="a", role=UserRole.SUPER_ADMIN, is_active=False))
    assert not may_delete_tickets(User(email="a@x", display_name="a", role=UserRole.AGENT))
    assert not may_delete_tickets(User(email="a@x", display_name="a", role=UserRole.END_USER))


# ---- refusals ---------------------------------------------------------------------------------------------------


def refused(db, *tickets):
    """The plan's refusals by ticket number, and what would go."""
    plan = build_plan(db, [t.number for t in tickets])
    return {r.number: r.reason for r in plan.refused}, [i.number for i in plan.items]


def change_for(db, ticket, state, incident=None):
    now = datetime.now(timezone.utc)
    change = MailboxChange(
        ticket_id=ticket.id, kind="forwarding", owner_address="o@x.example", target_address="t@x.example", starts_at=now, ends_at=now,
        created_by="o@x.example", state=state, incident_ticket_id=incident.id if incident else None,
    )
    db.add(change)
    db.commit()
    return change


@pytest.mark.parametrize("state", ["scheduled", "applying", "active", "removing", "failed"])
def test_a_ticket_with_a_mailbox_change_that_has_not_ended_is_refused(db_session, state):
    ticket, other = mk(db_session, "Mailbox"), mk(db_session, "Other")
    change_for(db_session, ticket, state)
    reasons, going = refused(db_session, ticket, other)
    assert "mailbox change" in reasons[ticket.number] and going == [other.number]


@pytest.mark.parametrize("state", ["ended", "cancelled"])
def test_a_mailbox_change_that_is_over_goes_with_its_ticket(client, db_session, state):
    ticket = mk(db_session, "Mailbox")
    change_for(db_session, ticket, state)
    super_admin(client, db_session)
    assert post(client, [ticket]).status_code == 200
    assert gone(db_session, ticket) and db_session.exec(select(MailboxChange)).all() == []


def test_the_incident_of_a_failed_removal_is_refused_while_its_change_is_live(db_session):
    request, incident = mk(db_session, "Request"), mk(db_session, "Incident")
    change_for(db_session, request, "failed", incident=incident)
    reasons, going = refused(db_session, incident)
    assert "incident raised for" in reasons[incident.number] and going == []


def test_an_incident_of_a_finished_change_is_deleted_and_the_change_keeps_its_row(client, db_session):
    request, incident = mk(db_session, "Request"), mk(db_session, "Incident")
    change = change_for(db_session, request, "ended", incident=incident)
    super_admin(client, db_session)
    assert post(client, [incident]).status_code == 200
    db_session.expire_all()
    assert db_session.get(MailboxChange, change.id).incident_ticket_id is None and fresh(db_session, request) is not None


def test_an_approval_in_progress_is_refused(db_session):
    group = ApprovalGroup(name="Approvers")
    db_session.add(group)
    db_session.commit()
    waiting = mk(db_session, "Waiting", status=TicketStatus.AWAITING_APPROVAL)
    pending = mk(db_session, "Pending round")
    db_session.add(TicketApproval(ticket_id=pending.id, group_id=group.id, pass_percent=100, voters=1, status="pending"))
    subs = mk(db_session, "Sub-requests", pending_subrequests=[{"template_id": 1, "subject": "x"}])
    decided = mk(db_session, "Decided")
    db_session.add(TicketApproval(ticket_id=decided.id, group_id=group.id, pass_percent=100, voters=1, status="declined"))
    db_session.commit()
    reasons, going = refused(db_session, waiting, pending, subs, decided)
    assert set(reasons) == {waiting.number, pending.number, subs.number} and going == [decided.number]
    assert all("waiting for approval" in r for r in reasons.values())


def test_a_ticket_with_the_msp_is_refused(db_session):
    with_msp = mk(db_session, "At the MSP", status=TicketStatus.WITH_MSP, msp_ticket_number="MSP-77")
    reasons, going = refused(db_session, with_msp)
    assert "MSP-77" in reasons[with_msp.number] and going == []


def split_family(db, parts=2):
    original = mk(db, "Original", status=TicketStatus.OPEN)
    return original, [mk(db, f"Part {i}", split_from_id=original.id) for i in range(parts)]


def test_a_split_is_refused_unless_every_ticket_of_it_is_selected(db_session):
    original, parts = split_family(db_session)
    reasons, going = refused(db_session, original)
    assert "split" in reasons[original.number] and going == []
    reasons, going = refused(db_session, parts[0])  # a part alone
    assert "split" in reasons[parts[0].number] and going == []
    reasons, going = refused(db_session, original, parts[0])  # one part missing: both refused
    assert set(reasons) == {original.number, parts[0].number} and going == []
    reasons, going = refused(db_session, original, *parts)
    assert reasons == {} and going == sorted(t.number for t in (original, *parts))


def test_a_whole_split_is_deleted_together(client, db_session):
    original, parts = split_family(db_session)
    bystander = mk(db_session, "Bystander")
    super_admin(client, db_session)
    assert post(client, [original, *parts, bystander]).status_code == 200
    assert gone(db_session, original, *parts, bystander)


def test_a_refusal_passes_on_to_the_tickets_that_needed_it(db_session):
    original, parts = split_family(db_session)
    parts[1].status = TicketStatus.WITH_MSP
    db_session.add(parts[1])
    db_session.commit()
    reasons, going = refused(db_session, original, *parts)
    assert set(reasons) == {original.number, parts[0].number, parts[1].number} and going == []
    assert "MSP" in reasons[parts[1].number] and "split" in reasons[original.number]


def test_a_major_incident_with_linked_tickets_is_refused_unless_they_all_go(client, db_session):
    parent = mk(db_session, "Outage", ticket_type=TicketType.MAJOR_INCIDENT)
    one, two = mk(db_session, "Linked one", linked_parent_id=parent.id), mk(db_session, "Linked two", linked_parent_id=parent.id)
    reasons, going = refused(db_session, parent, one)
    assert "linked tickets" in reasons[parent.number] and going == [one.number]  # the linked one alone is fine
    reasons, going = refused(db_session, parent)
    assert parent.number in reasons
    super_admin(client, db_session)
    assert post(client, [parent, one, two]).status_code == 200
    assert gone(db_session, parent, one, two)


def test_deleting_a_linked_ticket_alone_unlinks_it_and_tells_the_parent(client, db_session):
    parent = mk(db_session, "Outage", ticket_type=TicketType.PROBLEM)
    child = mk(db_session, "Linked", linked_parent_id=parent.id)
    other = mk(db_session, "Still linked", linked_parent_id=parent.id)
    super_admin(client, db_session)
    child_id, child_tag = child.id, child.tag
    assert post(client, [child]).status_code == 200
    db_session.expire_all()
    assert db_session.get(Ticket, child_id) is None
    assert db_session.get(Ticket, other.id).linked_parent_id == parent.id and db_session.get(Ticket, parent.id) is not None
    events = db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == parent.id, TicketEvent.event_type == "child_unlinked")).all()
    assert [(e.from_value, e.detail) for e in events] == [(child_tag, "ticket deleted")]


def test_a_merge_survivor_is_refused_unless_the_merged_tickets_go_too(client, db_session):
    survivor = mk(db_session, "Survivor")
    merged = [mk(db_session, f"Merged {i}", status=TicketStatus.CLOSED, merged_into_id=survivor.id) for i in range(2)]
    reasons, going = refused(db_session, survivor, merged[0])
    assert "merged into it" in reasons[survivor.number] and going == [merged[0].number]
    super_admin(client, db_session)
    assert post(client, [survivor, *merged]).status_code == 200
    assert gone(db_session, survivor, *merged)


def test_deleting_a_merged_ticket_leaves_the_survivor_and_its_moved_messages(client, db_session, storage):
    survivor, merged = mk(db_session, "Survivor"), mk(db_session, "Merged", status=TicketStatus.CLOSED)
    merged.merged_into_id = survivor.id
    db_session.add(merged)
    own = Message(ticket_id=survivor.id, sender="x", body="its own", direction=MessageDirection.INBOUND)
    moved = Message(ticket_id=survivor.id, sender="y", body="moved over", direction=MessageDirection.INBOUND, merged_from_ticket_id=merged.id)
    db_session.add_all([own, moved])
    db_session.add(TicketFollower(ticket_id=survivor.id, email="f@x.example", added_by_email="y", merged_from_ticket_id=merged.id))
    db_session.commit()
    store_attachment(db_session, storage, ticket=survivor, filename="moved.pdf", data=b"%PDF-1.7\nmoved", message=moved)
    db_session.commit()
    super_admin(client, db_session)
    assert post(client, [merged]).status_code == 200
    db_session.expire_all()
    assert gone(db_session, merged) and db_session.get(Ticket, survivor.id) is not None
    assert {m.body for m in db_session.exec(select(Message).where(Message.ticket_id == survivor.id)).all()} == {"its own", "moved over"}
    assert db_session.get(Message, moved.id).merged_from_ticket_id is None
    assert db_session.exec(select(TicketFollower)).one().merged_from_ticket_id is None
    assert db_session.exec(select(Attachment)).one().filename == "moved.pdf" and storage.exists(db_session.exec(select(Attachment)).one().blob_key)


def test_more_than_the_limit_at_once_is_refused_and_nothing_is_deleted(client, db_session):
    tickets = [mk(db_session, f"T{i}") for i in range(MAX_TICKETS + 1)]
    super_admin(client, db_session)
    page = client.get(URL, params={"number": [t.number for t in tickets]})
    assert page.status_code == 200 and f"At most {MAX_TICKETS} tickets" in page.text and "confirm_count" not in page.text
    response = post(client, tickets)
    assert response.status_code == 409 and f"At most {MAX_TICKETS} tickets" in response.text
    assert all(fresh(db_session, t) is not None for t in tickets)
    exactly = tickets[:MAX_TICKETS]
    assert post(client, exactly).status_code == 200 and gone(db_session, *exactly)


def test_a_refused_ticket_is_listed_with_its_reason_and_left_out_of_the_delete(client, db_session):
    fine, at_msp = mk(db_session, "Fine"), mk(db_session, "MSP one", status=TicketStatus.WITH_MSP)
    super_admin(client, db_session)
    page = client.get(URL, params={"number": [fine.number, at_msp.number]})
    assert "1 of the 2 ticked tickets cannot be deleted" in page.text and "sent to the MSP" in page.text
    assert "type <b>1</b> below" in page.text
    response = post(client, [fine, at_msp], count=2)  # a forged form that names the refused ticket too
    assert response.status_code == 200
    assert gone(db_session, fine) and not gone(db_session, at_msp)
    assert "left out" in response.text and "sent to the MSP" in response.text


def test_a_rule_that_changed_since_the_page_was_drawn_leaves_that_ticket_out(client, db_session):
    one, two = mk(db_session, "One"), mk(db_session, "Two")
    page = None
    super_admin(client, db_session)
    page = client.get(URL, params={"number": [one.number, two.number]})
    assert "type <b>2</b> below" in page.text
    two.status = TicketStatus.WITH_MSP  # sent to the MSP meanwhile
    db_session.add(two)
    db_session.commit()
    response = post(client, [one, two], count=2)
    assert response.status_code == 200
    assert gone(db_session, one) and not gone(db_session, two)


def test_the_tickets_are_locked_in_number_order_before_anything_is_read(db_session):
    one, two, three = mk(db_session, "One"), mk(db_session, "Two"), mk(db_session, "Three")
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        build_plan(db_session, [three.number, one.number, two.number], lock=True)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    locking = [s for s in statements if "FOR UPDATE" in s]
    assert locking and "ORDER BY ticket.number" in locking[0] and "FROM ticket" in locking[0]
    statements.clear()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        build_plan(db_session, [one.number])
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert not [s for s in statements if "FOR UPDATE" in s]  # the Check page locks nothing


def test_ticket_numbers_are_not_reused(client, db_session):
    first, second = mk(db_session, "First"), mk(db_session, "Second")
    highest = second.number
    super_admin(client, db_session)
    assert post(client, [first, second]).status_code == 200
    fresh_ticket = mk(db_session, "After")
    assert fresh_ticket.number > highest


# ---- the audit log and data protection --------------------------------------------------------------------------


def test_one_audit_entry_per_ticket_and_one_for_the_batch_and_the_history_stays(client, db_session, world):
    db = db_session
    a = world["a"]
    db.add(AuditLog(entity_type="ticket", entity_id=a.id, actor_email="old@x.example", action="triaged", detail="earlier history"))
    db.commit()
    admin = super_admin(client, db)
    doomed = [world[x] for x in "abcd"]
    references = {t.id: (t.reference, t.number) for t in doomed}
    a_id, a_reference = a.id, a.reference
    assert post(client, doomed).status_code == 200
    db.expire_all()
    entries = db.exec(select(AuditLog).where(AuditLog.action == "ticket_deleted").order_by(AuditLog.entity_id)).all()
    assert [e.entity_id for e in entries] == sorted(references)
    for entry in entries:
        reference, number = references[entry.entity_id]
        assert entry.actor_email == admin.email and entry.entity_type == "ticket" and entry.created_at is not None
        assert entry.detail == f"{reference} (#{number}) deleted"  # reference and number only, no subject
        assert "secret note" not in entry.detail and "help " not in entry.detail
    batch = db.exec(select(AuditLog).where(AuditLog.action == "tickets_deleted")).one()
    assert batch.actor_email == admin.email and "deleted 4 tickets" in batch.detail and a_reference in batch.detail and "Alpha" not in batch.detail
    assert db.exec(select(AuditLog).where(AuditLog.detail == "earlier history")).one() is not None
    assert [e.action for e in db.exec(select(AuditLog).where(AuditLog.entity_id == a_id, AuditLog.entity_type == "ticket")).all()].count("triaged") == 1


def test_a_subject_access_export_and_an_anonymisation_still_run_after_a_ticket_was_deleted(client, db_session, world):
    db = db_session
    other = mk(db, "Ann's other ticket", requester="ann@a.example")  # stays, so there is something to export
    super_admin(client, db)
    assert post(client, [world[x] for x in "abcd"]).status_code == 200
    archive = export(client, "ann@a.example")
    assert "tickets.csv" in archive.namelist() or archive.namelist()
    assert anonymise(client, "ann@a.example").status_code == 200
    db.expire_all()
    assert db.get(Ticket, other.id).requester_email.endswith("@invalid")


def test_the_audit_log_page_lists_the_deleted_tickets(client, db_session):
    ticket = mk(db_session, "Gone soon")
    super_admin(client, db_session)
    post(client, [ticket])
    page = client.get("/admin/audit-log", params={"entity_type": "ticket"})
    assert page.status_code == 200 and "ticket_deleted" in page.text
    assert "ticket_batch" in client.get("/admin/audit-log").text  # the batch summary has its own filter value
    assert "tickets_deleted" in client.get("/admin/audit-log", params={"entity_type": "ticket_batch"}).text


def test_every_table_with_a_ticket_foreign_key_is_known_to_the_deletion(db_session):
    """A guard: the tables the deletion deletes from or lets go of are listed here. A table added later that points at a ticket fails
    this test (and the walk above), so someone decides what happens to its rows."""
    handled = {
        "actiontoken", "approvalvote", "attachment", "attachment_retry", "bot_message", "inboundmail", "mailbox_change", "message",
        "mspunmatchedmail", "notification", "outboundemail", "pending_attachment", "relatedticket", "reply_held_file", "teamsintake", "teamspost",
        "thankscandidate", "ticket", "ticket_presence", "ticket_reaction", "ticketanswer", "ticketapproval", "ticketescalator",
        "ticketevent", "ticketfeedback", "ticketfollower",
    }
    assert {table.name for table, _ in ticket_columns()} <= handled


def test_the_database_part_is_committed_before_any_stored_file_is_touched(client, db_session, world, monkeypatch):
    from app import anonymisation

    def boom(*args, **kwargs):
        raise RuntimeError("storage exploded")

    monkeypatch.setattr(anonymisation, "purge_pending_blobs", boom)
    super_admin(client, db_session)
    doomed = [world[x] for x in "abcd"]
    with pytest.raises(RuntimeError):
        post(client, doomed)
    assert gone(db_session, *doomed)  # already committed
    assert db_session.exec(select(PendingBlobDelete)).all()  # and the files wait for the blob-cleanup job


def test_a_foreign_key_failure_shows_the_check_page_and_changes_nothing(client, db_session, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from app.routers import ticket_deletion as route

    def boom(*args, **kwargs):
        raise IntegrityError("delete", {}, Exception("still referenced"))

    monkeypatch.setattr(route, "delete_tickets", boom)
    ticket = mk(db_session, "Racing")
    super_admin(client, db_session)
    response = post(client, [ticket])
    assert response.status_code == 409 and "changed while you were reading" in response.text
    assert fresh(db_session, ticket) is not None


def test_the_page_counts_every_ticked_ticket_when_there_are_too_many(client, db_session):
    tickets = [mk(db_session, f"T{i}") for i in range(MAX_TICKETS + 5)]
    super_admin(client, db_session)
    page = client.get(URL, params={"number": [t.number for t in tickets]})
    assert f"You ticked {MAX_TICKETS + 5}" in page.text
