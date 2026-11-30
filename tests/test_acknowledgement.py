"""4B-3: the acknowledgement email. A ticket opened by a person's email gets one content-free receipt,
before triage, counted toward the automatic-email cap and sent as automatic mail; mail that is not from a
person (automatic, our own, a flood, a never-follow address) gets none."""

from datetime import datetime, timezone

import pytest

from app import email_templates as et
from app import mail, outbox
from app.config import settings
from app.inbound import IGNORED_AUTOMATIC, IGNORED_FLOOD, IGNORED_NEVER_FOLLOW, IGNORED_OWN, REPLY_ADDED, TICKET_CREATED, ingest_mail
from app.models import NeverFollowAddress, OutboundEmail, Ticket, TicketStatus
from app.settings_store import AUTOMATIC_EMAIL_CAP, INBOUND_MAX_PER_SENDER_HOUR, set_setting
from tests.test_inbound_mail import MAILBOX, tickets
from tests.test_inbound_mail import mail as incoming
from tests.test_outbound_mail import dev_mail, rows  # noqa: F401  (dev_mail is a fixture)


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", MAILBOX)


def acks(db_session):
    return rows(db_session, outbox.ACKNOWLEDGEMENT)


def test_an_emailed_ticket_gets_one_receipt_before_triage(db_session, dev_mail):
    assert ingest_mail(db_session, incoming("m1")).outcome == TICKET_CREATED
    db_session.commit()
    [ticket] = tickets(db_session)
    [row] = acks(db_session)
    assert row.ticket_id == ticket.id and row.to_address == "jo@example.com"

    assert mail.deliver_mail(db_session) == (1, 0)  # goes although the ticket is not triaged
    [row] = acks(db_session)
    assert row.sent_at is not None
    assert row.body.endswith(f"\n\nThis issue has been logged as {ticket.reference} with IT. We'll be in touch.")  # after the header
    assert row.subject == f"[{ticket.reference}] Printer jam"  # the requester's own subject, so a reply finds the ticket


def test_the_receipt_has_no_ticket_content_and_is_automatic_mail(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1", body="My password is hunter2"))
    db_session.commit()
    built = []
    mail.deliver_mail(db_session, send=built.append)
    [sent] = built
    assert sent.automatic and sent.cc == []  # automatic: X-Auto-Response-Suppress goes with it
    assert "hunter2" not in sent.body and "Printer jam" not in sent.body


def test_a_reply_on_a_ticket_and_a_second_attempt_never_add_a_second_receipt(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    [ticket] = tickets(db_session)
    assert ingest_mail(db_session, incoming("m2", subject=f"Re: [{ticket.reference}] Printer jam")).outcome == REPLY_ADDED
    assert outbox.queue_acknowledgement(db_session, ticket) is None  # once per ticket, whoever asks
    db_session.commit()
    assert len(acks(db_session)) == 1


def test_mail_that_is_not_from_a_person_gets_no_receipt(db_session, dev_mail):
    assert ingest_mail(db_session, incoming("a", headers={"auto-submitted": "auto-replied"})).outcome == IGNORED_AUTOMATIC
    assert ingest_mail(db_session, incoming("b", headers={"x-auto-response-suppress": "All"})).outcome == IGNORED_AUTOMATIC
    assert ingest_mail(db_session, incoming("c", sender=MAILBOX)).outcome == IGNORED_OWN
    set_setting(db_session, INBOUND_MAX_PER_SENDER_HOUR, "1")
    assert ingest_mail(db_session, incoming("d", sender="kim@example.com")).outcome == TICKET_CREATED
    assert ingest_mail(db_session, incoming("e", sender="kim@example.com")).outcome == IGNORED_FLOOD
    db_session.commit()
    assert [r.to_address for r in acks(db_session)] == ["kim@example.com"]  # only the real first mail


def test_a_never_follow_address_is_ignored_and_not_answered(db_session, dev_mail):
    db_session.add(NeverFollowAddress(email="it-all@example.com", added_by="admin@example.com"))
    db_session.commit()
    assert ingest_mail(db_session, incoming("m1", sender="it-all@example.com")).outcome == IGNORED_NEVER_FOLLOW
    db_session.commit()
    assert tickets(db_session) == [] and acks(db_session) == []


def test_nothing_is_queued_with_mail_sending_off(db_session, monkeypatch):
    monkeypatch.setattr(settings, "mail_sending", "off")
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    assert acks(db_session) == []


def test_the_receipt_counts_toward_the_cap_and_is_held_not_lost(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    [ticket] = tickets(db_session)
    set_setting(db_session, AUTOMATIC_EMAIL_CAP, "1")
    db_session.add(OutboundEmail(
        kind=outbox.NOTICE, ticket_id=ticket.id, to_address="jo@example.com", sent_at=datetime.now(timezone.utc),
    ))
    db_session.commit()
    assert mail.deliver_mail(db_session) == (0, 0)
    [row] = acks(db_session)
    assert row.sent_at is None and row.attempts == 0 and row.next_attempt_at is not None


def test_the_admin_wording_is_used_and_cannot_carry_ticket_content(db_session, dev_mail):
    defn = et.definition("acknowledgement")
    assert not defn.subject_editable
    with pytest.raises(et.TemplateError):
        et.validate(defn, None, "Thanks about {subject}")
    et.save_template(db_session, "acknowledgement", None, "Got it: {reference}.", "admin@example.com")
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    mail.deliver_mail(db_session)
    [ticket] = tickets(db_session)
    assert acks(db_session)[0].body.endswith(f"\n\nGot it: {ticket.reference}.")


def test_the_receipt_is_never_sent_to_the_shared_mailbox_itself(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    row = acks(db_session)[0]
    row.to_address = MAILBOX
    db_session.add(row)
    db_session.commit()
    assert mail.deliver_mail(db_session) == (0, 1)
    assert "loop" in acks(db_session)[0].last_error


def test_a_receipt_that_waited_until_the_ticket_was_resolved_is_not_sent(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    [ticket] = tickets(db_session)
    db_session.get(Ticket, ticket.id).status = TicketStatus.RESOLVED
    db_session.commit()
    assert mail.deliver_mail(db_session) == (0, 1)
    assert "resolved or closed" in acks(db_session)[0].last_error


# ---- #375: the followers added from the opening email are copied ------------------------------------------------


def test_colleagues_on_the_opening_email_are_copied_and_the_row_keeps_them(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1", to=[MAILBOX, "amy@example.com"], cc=["bob@example.com", MAILBOX]))
    db_session.commit()
    [row] = acks(db_session)
    assert row.to_address == "jo@example.com" and row.cc == "amy@example.com, bob@example.com"  # decided when queued
    built = []
    mail.deliver_mail(db_session, send=built.append)
    [sent] = built
    assert sent.to == "jo@example.com" and sent.cc == ["amy@example.com", "bob@example.com"] and sent.automatic


def test_an_internal_forward_with_nothing_typed_copies_the_forwarder(db_session, dev_mail):
    from tests.test_forward_mail import OUTLOOK_BLOCK, forward, person

    person(db_session, "owen@corp.example", "Owen Owner")
    ticket = forward(db_session, OUTLOOK_BLOCK)
    [row] = acks(db_session)
    assert row.ticket_id == ticket.id and row.to_address == "sam@outside.example" and row.cc == "owen@corp.example"


def test_a_later_follower_and_an_internal_follower_are_not_copied(db_session, dev_mail):
    from app.followers import add_follower
    from app.models import User, UserRole

    agent = User(email="agent@corp.example", display_name="Agent", role=UserRole.AGENT)
    db_session.add(agent)
    ingest_mail(db_session, incoming("m1", to=[MAILBOX, "amy@example.com"]))
    db_session.commit()
    [ticket] = tickets(db_session)
    add_follower(db_session, ticket, "late@example.com", "x@corp.example")
    add_follower(db_session, ticket, agent.email, "x@corp.example", internal_user=agent)
    db_session.commit()
    built = []
    mail.deliver_mail(db_session, send=built.append)
    assert built[0].cc == ["amy@example.com"]


def test_a_ticket_with_no_followers_has_no_cc_and_the_requester_is_never_copied(db_session, dev_mail):
    ingest_mail(db_session, incoming("m1", to=[MAILBOX, "jo@example.com"]))
    db_session.commit()
    [row] = acks(db_session)
    assert row.cc is None
    [ticket] = tickets(db_session)
    db_session.delete(row)
    db_session.commit()
    assert outbox.queue_acknowledgement(db_session, ticket, cc=["JO@example.com", "amy@example.com", "amy@example.com"]).cc == "amy@example.com"


def test_the_default_wording_is_new_and_an_edited_template_is_left_alone(db_session, dev_mail):
    assert et.definition("acknowledgement").body_default.startswith("This issue has been logged as {reference} with IT")
    et.save_template(db_session, "acknowledgement", None, "Your issue has been logged as {reference} with IT.", "admin@example.com")
    ingest_mail(db_session, incoming("m1"))
    db_session.commit()
    mail.deliver_mail(db_session)
    [ticket] = tickets(db_session)
    assert acks(db_session)[0].body.endswith(f"Your issue has been logged as {ticket.reference} with IT.")
