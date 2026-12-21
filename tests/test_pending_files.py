"""#551: files sent to the Teams bot on the public app are queued in the database and stored by the worker's `pending-files`
job; a file that cannot be stored never loses the message. Storage here is local disk or a fake that fails; nothing touches
Azure (the public app's missing storage role is an Azure-only check)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from app import intake, mail, pending_files, teams_intake, teams_pending
from app.config import settings
from app.database import engine
from app.intake import IncomingAttachment, store_files
from app.jobs import JOBS
from app.models import (
    Attachment, Message, MessageDirection, OutboundEmail, PendingAttachment, TeamsHeldFile, Ticket, TicketEvent, TicketStatus, User, UserRole,
)
from app.settings_store import INBOUND_MAX_ATTACHMENTS, set_setting
from app.storage import LocalStorage
from app.ticket_deletion import delete_tickets
from tests.test_teams_bot import activity, post, token  # noqa: F401
from tests.test_teams_followups import an_email_ticket, asking_with_a_file, two_tickets  # noqa: F401
from tests.test_teams_intake import (  # noqa: F401  (fixtures)
    OID, PDF, an_agent, ann, card_buttons, card_of, connector, dev_mail, downloads, file_info, isolate, last_text, messages_of, press, public,
    replies, say, tickets, triaged,
)
from tests.test_teams_bot import bot, metadata  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 40


class Refusing(LocalStorage):
    """Storage that refuses every write, as the public app's does (AuthorizationPermissionMismatch)."""

    def __init__(self, path, error=None):
        super().__init__(path)
        self.error = error or RuntimeError("AuthorizationPermissionMismatch")

    def put(self, *args, **kwargs):
        raise self.error


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(tmp_path / "blobs")


@pytest.fixture
def on_public(monkeypatch, tmp_path):
    """The bot running on the public app: any use of storage there fails the test, as it would fail in Azure."""
    monkeypatch.setattr(settings, "app_role", "public")

    def forbidden(*args, **kwargs):
        raise AssertionError("the public app touched storage")

    monkeypatch.setattr(intake, "get_storage", forbidden)
    monkeypatch.setattr(teams_pending, "get_storage", forbidden)


def a_message(db_session, status=TicketStatus.NEW):
    ticket = Ticket(subject="S", requester_email="ann@example.com")
    db_session.add(ticket)
    db_session.commit()
    message = Message(ticket_id=ticket.id, sender="ann@example.com", body="hi", direction=MessageDirection.INBOUND)
    db_session.add(message)
    db_session.commit()
    return ticket, message


def queued(db_session, message, name="a.pdf", data=PDF, **fields):
    row = PendingAttachment(ticket_id=message.ticket_id, message_id=message.id, filename=name, data=data, **fields)
    db_session.add(row)
    db_session.commit()
    return row


def skipped_events(db_session, ticket):
    db_session.expire_all()
    return db_session.exec(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == "attachment_skipped")).all()


# ---- Rule 1: a failed save never loses the message ------------------------------------------------------------


def test_a_storage_error_queues_the_file_and_names_nothing(db_session, tmp_path, storage):
    ticket, message = a_message(db_session)
    files = [IncomingAttachment("a.pdf", data=PDF), IncomingAttachment("b.pdf", data=PDF + b"b")]

    not_kept = store_files(db_session, Refusing(tmp_path), ticket, message, files)
    db_session.commit()

    assert not_kept == [] and skipped_events(db_session, ticket) == []
    assert [p.filename for p in db_session.exec(select(PendingAttachment).order_by(PendingAttachment.id)).all()] == ["a.pdf", "b.pdf"]
    assert db_session.get(Message, message.id) is not None and db_session.get(Ticket, ticket.id) is not None

    assert pending_files.store_pending(db_session, storage=storage) == 2  # the job stores them later
    assert sorted(a.filename for a in db_session.exec(select(Attachment)).all()) == ["a.pdf", "b.pdf"]


def test_if_queuing_fails_too_the_file_is_named_as_not_kept(db_session, tmp_path, monkeypatch):
    ticket, message = a_message(db_session)

    def boom(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(intake, "PendingAttachment", boom)
    not_kept = store_files(db_session, Refusing(tmp_path), ticket, message, [IncomingAttachment("a.pdf", data=PDF)])
    db_session.commit()
    assert not_kept == ["a.pdf (could not be stored)"]
    assert [e.detail for e in skipped_events(db_session, ticket)] == ["could not be stored"]


def test_one_file_failing_keeps_the_others(db_session, tmp_path):
    ticket, message = a_message(db_session)
    good = LocalStorage(tmp_path)
    calls = []
    original = good.put

    def flaky(key, data, content_type):
        calls.append(key)
        if len(calls) == 1:
            raise RuntimeError("503")
        return original(key, data, content_type)

    good.put = flaky
    not_kept = store_files(db_session, good, ticket, message, [IncomingAttachment("a.pdf", data=PDF), IncomingAttachment("b.pdf", data=PDF + b"b")])
    db_session.commit()
    assert not_kept == []
    assert [a.filename for a in db_session.exec(select(Attachment)).all()] == ["b.pdf"]
    assert [p.filename for p in db_session.exec(select(PendingAttachment)).all()] == ["a.pdf"]


def test_email_intake_with_a_storage_error_processes_the_mail_and_queues_the_file(db_session, tmp_path, storage, monkeypatch):
    from app.inbound import TICKET_CREATED, ingest_mail
    from tests.test_inbound_mail import MAILBOX, mail as incoming

    monkeypatch.setattr(settings, "graph_shared_mailbox", MAILBOX)
    result = ingest_mail(
        db_session, incoming("m1", sender="jo@example.com", to=[MAILBOX], subject="Printer"),
        attachments=[IncomingAttachment("a.pdf", data=PDF)], storage=Refusing(tmp_path),
    )
    db_session.commit()
    assert result.outcome == TICKET_CREATED
    [row] = db_session.exec(select(PendingAttachment)).all()
    assert row.filename == "a.pdf" and row.ticket_id == result.ticket.id
    pending_files.store_pending(db_session, storage=storage)
    [stored] = db_session.exec(select(Attachment)).all()
    assert stored.message_id == row.message_id


def test_a_teams_message_with_a_storage_error_is_kept_and_the_file_queued(public, connector, db_session, ann, downloads, tmp_path, monkeypatch, storage):
    monkeypatch.setattr(intake, "get_storage", lambda: Refusing(tmp_path))
    downloads.served["https://files.example.net/d/1"] = PDF
    say(public, "See the report", attachments=[file_info()])

    [ticket] = tickets(db_session)
    assert len(messages_of(db_session, ticket)) == 1
    assert "Not kept" not in last_text(connector)
    [row] = db_session.exec(select(PendingAttachment)).all()
    assert (row.ticket_id, row.filename) == (ticket.id, "report.pdf")
    pending_files.store_pending(db_session, storage=storage)
    assert [a.filename for a in db_session.exec(select(Attachment)).all()] == ["report.pdf"]


# ---- Rules 2 and 3: the public app queues ---------------------------------------------------------------------


def test_on_the_public_app_a_file_is_queued_not_written_and_the_bot_answers(public, connector, db_session, ann, downloads, on_public):
    downloads.served["https://files.example.net/d/1"] = PDF
    say(public, "See the report", attachments=[file_info()])

    [ticket] = tickets(db_session)
    [row] = db_session.exec(select(PendingAttachment)).all()
    assert (row.ticket_id, row.filename, row.data, row.attempts) == (ticket.id, "report.pdf", PDF, 0)
    assert row.message_id == messages_of(db_session, ticket)[0].id
    assert db_session.exec(select(Attachment)).all() == []
    assert "Not kept" not in last_text(connector)


def test_the_job_stores_a_queued_file_on_its_message_and_deletes_the_row(public, db_session, ann, downloads, on_public, storage):
    downloads.served["https://files.example.net/d/1"] = PDF
    say(public, "See the report", attachments=[file_info()])
    [ticket] = tickets(db_session)

    assert pending_files.store_pending(db_session, storage=storage) == 1

    db_session.expire_all()
    [stored] = db_session.exec(select(Attachment)).all()
    assert (stored.ticket_id, stored.filename, stored.content_type) == (ticket.id, "report.pdf", "application/pdf")
    assert stored.message_id == messages_of(db_session, ticket)[0].id and storage.read(stored.blob_key) == PDF
    assert db_session.exec(select(PendingAttachment)).all() == []


@pytest.mark.parametrize(
    "name, data, why",
    [("tool.exe", b"MZ\x90 run me", ".exe"), ("empty.pdf", b"", "empty"), ("big.pdf", PDF + b"x" * 200, "larger")],
)
def test_what_the_checks_refuse_is_refused_at_once_with_no_row(public, connector, db_session, ann, downloads, on_public, monkeypatch, name, data, why):
    monkeypatch.setattr(settings, "attachment_max_bytes", 100)
    downloads.served["https://files.example.net/d/1"] = data
    say(public, "A file", attachments=[file_info(name)])

    assert db_session.exec(select(PendingAttachment)).all() == []
    assert f"Not kept: {name}" in last_text(connector) and why in last_text(connector)
    [ticket] = tickets(db_session)
    assert len(skipped_events(db_session, ticket)) == 1


def test_files_over_the_count_limit_queue_only_those_within_it(public, db_session, ann, downloads, on_public):
    set_setting(db_session, INBOUND_MAX_ATTACHMENTS, "1")
    db_session.commit()
    downloads.served["https://files.example.net/d/1"] = PDF
    say(public, "Two", attachments=[file_info("a.pdf"), file_info("b.pdf", "https://files.example.net/d/2")])
    assert [p.filename for p in db_session.exec(select(PendingAttachment)).all()] == ["a.pdf"]


def test_the_message_and_its_queued_file_stand_or_fall_together(public, db_session, ann, downloads, on_public, monkeypatch):
    downloads.served["https://files.example.net/d/1"] = PDF

    def boom(*args, **kwargs):
        raise RuntimeError("after the files")

    monkeypatch.setattr(teams_intake, "queue_follower_updates", boom)
    an_email_ticket(db_session)
    say(public, "See the report", attachments=[file_info()])
    assert db_session.exec(select(PendingAttachment)).all() == []
    assert db_session.exec(select(Message)).all() == []


def test_a_file_held_for_the_choice_card_waits_in_the_database_and_is_queued_when_a_request_is_picked(public, connector, db_session, ann, downloads, on_public, storage):
    first, second = two_tickets(db_session)
    card = asking_with_a_file(public, connector, downloads, None)

    [held] = db_session.exec(select(TeamsHeldFile)).all()
    assert (held.filename, held.data, held.blob_key) == ("err.pdf", PDF, None)

    answer = press(public, card_buttons(card)[f"Add to {second.reference}"])

    assert f"Added to {second.reference}." in json.dumps(answer["value"])
    [row] = db_session.exec(select(PendingAttachment)).all()
    assert (row.ticket_id, row.filename, row.data) == (second.id, "err.pdf", PDF)
    assert row.message_id == messages_of(db_session, second)[0].id
    assert db_session.exec(select(TeamsHeldFile)).all() == [] and db_session.exec(select(Attachment)).all() == []
    pending_files.store_pending(db_session, storage=storage)
    assert [a.ticket_id for a in db_session.exec(select(Attachment)).all()] == [second.id]


def test_a_refused_held_file_is_named_and_not_queued(public, connector, db_session, ann, downloads, on_public):
    two_tickets(db_session)
    downloads.served["https://files.example.net/d/1"] = b"MZ run"
    say(public, "A tool", id="q1", attachments=[file_info("tool.exe")])
    card = card_of(connector)
    [held] = db_session.exec(select(TeamsHeldFile)).all()
    assert held.data is None and ".exe" in held.skipped
    press(public, card_buttons(card)["A new request"])
    assert db_session.exec(select(PendingAttachment)).all() == []


def test_not_this_one_moves_a_waiting_file_with_the_message(public, connector, db_session, ann, downloads, on_public, storage):
    downloads.served["https://files.example.net/d/1"] = PDF
    old = an_email_ticket(db_session)
    say(public, "My monitor flickers", id="m2", attachments=[file_info()])
    [row] = db_session.exec(select(PendingAttachment)).all()
    assert row.ticket_id == old.id

    press(public, card_buttons(card_of(connector))["Not this one? Start a new request"])

    new = tickets(db_session)[1]
    db_session.refresh(row)
    assert row.ticket_id == new.id
    pending_files.store_pending(db_session, storage=storage)
    [stored] = db_session.exec(select(Attachment)).all()
    assert stored.ticket_id == new.id


# ---- Rule 4: the job -----------------------------------------------------------------------------------------


def test_the_job_is_registered_every_15_seconds():
    [job] = [j for j in JOBS if j.name == "pending-files"]
    assert job.every_seconds == 15


def test_a_refused_file_leaves_an_event_and_the_row_goes(db_session, storage):
    ticket, message = a_message(db_session)
    queued(db_session, message, "tool.exe", b"MZ run me")
    assert pending_files.store_pending(db_session, storage=storage) == 1
    [event] = skipped_events(db_session, ticket)
    assert event.to_value == "tool.exe" and ".exe" in event.detail
    assert db_session.exec(select(PendingAttachment)).all() == []


def test_a_storage_failure_backs_off_one_two_four_minutes(db_session, tmp_path):
    ticket, message = a_message(db_session)
    row = queued(db_session, message)
    now = datetime.now(timezone.utc)
    broken = Refusing(tmp_path)
    for failures, minutes in ((1, 1), (2, 2), (3, 4), (4, 8)):
        pending_files.store_pending(db_session, now=now, storage=broken)
        db_session.refresh(row)
        assert row.attempts == failures and row.last_error == "RuntimeError"
        assert row.next_attempt_at == now + timedelta(minutes=minutes)
        assert pending_files.store_pending(db_session, now=now, storage=broken) == 0  # not due yet: not tried again
        db_session.refresh(row)
        assert row.attempts == failures
        now = row.next_attempt_at
    assert skipped_events(db_session, ticket) == []


def test_the_backoff_is_capped(db_session, tmp_path):
    _, message = a_message(db_session)
    row = queued(db_session, message, attempts=4)
    pending_files.store_pending(db_session, storage=Refusing(tmp_path))
    db_session.refresh(row)
    assert row.next_attempt_at - datetime.now(timezone.utc) <= timedelta(minutes=pending_files.MAX_BACKOFF_MINUTES)


def test_after_the_sixth_failure_it_gives_up(db_session, tmp_path):
    ticket, message = a_message(db_session)
    queued(db_session, message, attempts=pending_files.MAX_FAILURES - 1)
    assert pending_files.store_pending(db_session, storage=Refusing(tmp_path)) == 1
    [event] = skipped_events(db_session, ticket)
    assert (event.to_value, event.detail) == ("a.pdf", "could not be stored")
    assert db_session.exec(select(PendingAttachment)).all() == []


def test_a_row_a_day_old_gives_up_on_its_first_failure(db_session, tmp_path):
    ticket, message = a_message(db_session)
    queued(db_session, message, created_at=datetime.now(timezone.utc) - timedelta(hours=24, minutes=1))
    pending_files.store_pending(db_session, storage=Refusing(tmp_path))
    assert len(skipped_events(db_session, ticket)) == 1 and db_session.exec(select(PendingAttachment)).all() == []


def test_one_bad_row_does_not_block_the_rest(db_session, tmp_path):
    ticket, message = a_message(db_session)
    queued(db_session, message, "a.pdf")
    queued(db_session, message, "b.pdf", PDF + b"b")
    good = LocalStorage(tmp_path)
    original = good.put

    def first_fails(key, data, content_type):
        if data == PDF:
            raise RuntimeError("503")
        return original(key, data, content_type)

    good.put = first_fails
    pending_files.store_pending(db_session, storage=good)
    db_session.expire_all()
    assert [a.filename for a in db_session.exec(select(Attachment)).all()] == ["b.pdf"]
    [left] = db_session.exec(select(PendingAttachment)).all()
    assert (left.filename, left.attempts) == ("a.pdf", 1)


def test_a_row_another_worker_holds_is_skipped(db_session, storage):
    ticket, message = a_message(db_session)
    row = queued(db_session, message)
    other = Session(engine)
    try:
        other.exec(text("select id from pending_attachment where id = :i for update"), params={"i": row.id}).all()
        assert pending_files.store_pending(db_session, storage=storage) == 0
        assert db_session.exec(select(Attachment)).all() == []
    finally:
        other.rollback()
        other.close()
    assert pending_files.store_pending(db_session, storage=storage) == 1


def test_a_tiny_inline_picture_is_dropped_quietly(db_session, storage):
    ticket, message = a_message(db_session)
    queued(db_session, message, "logo.png", PNG, is_inline=True)
    pending_files.store_pending(db_session, storage=storage)
    assert db_session.exec(select(Attachment)).all() == [] and db_session.exec(select(PendingAttachment)).all() == []
    assert skipped_events(db_session, ticket) == []


# ---- Rule 5: mail waits for its files -------------------------------------------------------------------------


def a_follower_update(db_session):
    ticket, message = a_message(db_session)
    ticket.triaged_at, ticket.status = ticket.created_at, TicketStatus.OPEN
    db_session.add(ticket)
    db_session.add(OutboundEmail(kind="follower_update", ticket_id=ticket.id, about_message_id=message.id, to_address="ann@example.com"))
    db_session.commit()
    return ticket, message


def sent(db_session):
    db_session.expire_all()
    return [r for r in db_session.exec(select(OutboundEmail)).all() if r.sent_at is not None]


def test_mail_about_a_message_with_pending_files_is_held_then_sent(db_session, dev_mail, storage, monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", "itsupport@example.com")
    ticket, message = a_follower_update(db_session)
    row = queued(db_session, message)

    assert mail.deliver_mail(db_session) == (0, 0)
    held = db_session.exec(select(OutboundEmail)).one()
    assert held.sent_at is None and held.attempts == 0 and held.last_error == mail.WAITING_FOR_FILES

    pending_files.store_pending(db_session, storage=storage)
    held.next_attempt_at = None
    db_session.add(held)
    db_session.commit()
    assert mail.deliver_mail(db_session)[0] == 1 and len(sent(db_session)) == 1


def test_mail_goes_without_the_files_after_ten_minutes(db_session, dev_mail, monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", "itsupport@example.com")
    ticket, message = a_follower_update(db_session)
    queued(db_session, message)
    row = db_session.exec(select(OutboundEmail)).one()
    row.created_at = datetime.now(timezone.utc) - mail.FILES_WAIT - timedelta(seconds=1)
    db_session.add(row)
    db_session.commit()
    assert mail.deliver_mail(db_session)[0] == 1


def test_mail_about_a_message_with_no_pending_files_is_not_held(db_session, dev_mail, monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", "itsupport@example.com")
    a_follower_update(db_session)
    assert mail.deliver_mail(db_session)[0] == 1


# ---- Rule 6: no bytes left behind ----------------------------------------------------------------------------


def test_deleting_a_ticket_deletes_its_pending_files(client, db_session):
    ticket, message = a_message(db_session)
    queued(db_session, message)
    admin = User(email="root@example.com", display_name="Root", role=UserRole.SUPER_ADMIN)
    db_session.add(admin)
    db_session.commit()
    delete_tickets(db_session, admin, [ticket.number])
    db_session.commit()
    assert db_session.exec(select(PendingAttachment)).all() == []


def test_anonymising_drops_pending_files_and_the_column_has_a_step(db_session):
    from app import anonymisation
    from app.person_data import COLUMNS

    ticket, message = a_message(db_session)
    other, other_message = a_message(db_session)
    queued(db_session, message)
    queued(db_session, other_message, "keep.pdf")
    assert pending_files.release_for_tickets(db_session, [ticket.id]) == 1
    assert [p.filename for p in db_session.exec(select(PendingAttachment)).all()] == ["keep.pdf"]
    assert COLUMNS["pending_attachment.filename"].anon == "delete" and "pending_attachment.filename" in anonymisation.STEPS


def test_a_caller_that_retries_on_its_own_sees_the_storage_error(db_session, tmp_path):
    ticket, message = a_message(db_session)
    with pytest.raises(RuntimeError):
        store_files(db_session, Refusing(tmp_path), ticket, message, [IncomingAttachment("a.pdf", data=PDF)], strict=True)
    assert skipped_events(db_session, ticket) == []
