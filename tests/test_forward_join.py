"""#380: a forward is never a reply. An empty forward of the same email joins the open ticket for it (by a fingerprint: the original
sender, the Sent date and time and the normalised subject), a forward with text is always a new ticket, follower updates never
carry a forward's text and are tidied, and an emailed message shows the person's display name. Graph is the simulated one from
test_inbound_mail; the directory is the local stand-in built from the users."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select

from app import email_templates, forwards, mail, outbox
from app.config import settings
from app.inbound import FORWARD_JOINED, REPLY_ADDED, TICKET_CREATED, process_message
from app.mail_display import mail_text
from app.mail_threading import reply_target
from app.models import RelatedTicket, TicketStatus
from app.settings_store import FORWARD_JOIN_EMAIL_ENABLED, REGISTRY, set_setting
from tests.test_forward_mail import INTERNAL, OUTLOOK_BLOCK, followers, person
from tests.test_inbound_mail import MAILBOX, FakeGraph, events_of, messages_of, open_ticket, tickets, triage_by_hand
from tests.test_outbound_mail import dev_mail, rows  # noqa: F401  (dev_mail is a fixture)


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", MAILBOX)


def forward_result(db_session, body, *, sender, message_id, subject="FW: Printer jam", conversation=None):
    graph = FakeGraph()
    graph.add(message_id, sender=sender, subject=subject, body=body, internetMessageHeaders=INTERNAL)
    if conversation:
        graph.messages[message_id]["conversationId"] = conversation
    result = process_message(db_session, message_id, graph)
    db_session.commit()
    return result


def two_forwarders(db_session):
    person(db_session, "owen@corp.example", "Owen Owner")
    person(db_session, "pia@corp.example", "Pia Prince")


# ---- Joining ----------------------------------------------------------------------------------------------------


def test_two_empty_forwards_of_the_same_email_make_one_ticket_and_the_second_forwarder_follows(db_session, dev_mail):
    two_forwarders(db_session)
    ticket = forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="a1").ticket
    triage_by_hand(db_session, ticket)
    second = forward_result(db_session, "\n" + OUTLOOK_BLOCK, sender="pia@corp.example", message_id="a2", subject="Fwd: printer  JAM")
    assert second.outcome == FORWARD_JOINED and second.ticket.id == ticket.id
    assert len(tickets(db_session)) == 1
    assert followers(db_session, ticket) == ["owen@corp.example", "pia@corp.example"]
    assert len(messages_of(db_session, ticket)) == 1  # nothing was recorded as a message
    [event] = events_of(db_session, ticket, "mail_forward_joined")
    assert event.detail == "Also forwarded by Pia Prince"
    assert rows(db_session, outbox.FOLLOWER_UPDATE) == []  # nothing relayed to anyone
    [logged] = rows(db_session, outbox.FORWARD_ALREADY_LOGGED)
    assert logged.to_address == "pia@corp.example"
    mail.deliver_mail(db_session)
    [logged] = rows(db_session, outbox.FORWARD_ALREADY_LOGGED)
    assert logged.sent_at is not None and ticket.reference in logged.body and "already logged" in logged.body
    db_session.refresh(ticket)
    assert ticket.status == TicketStatus.IN_PROGRESS  # the status did not change


def test_the_already_logged_email_follows_its_admin_switch(db_session, dev_mail):
    assert FORWARD_JOIN_EMAIL_ENABLED in REGISTRY and "forward_already_logged" in email_templates.REGISTRY
    two_forwarders(db_session)
    person(db_session, "quin@corp.example", "Quin Quick")
    forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="s1")
    set_setting(db_session, FORWARD_JOIN_EMAIL_ENABLED, "off")
    db_session.commit()
    off = forward_result(db_session, OUTLOOK_BLOCK, sender="pia@corp.example", message_id="s2")
    assert followers(db_session, off.ticket) == ["owen@corp.example", "pia@corp.example"]  # the join still happens
    assert events_of(db_session, off.ticket, "mail_forward_joined")
    assert rows(db_session, outbox.FORWARD_ALREADY_LOGGED) == []  # but nobody is emailed
    set_setting(db_session, FORWARD_JOIN_EMAIL_ENABLED, "on")
    db_session.commit()
    forward_result(db_session, OUTLOOK_BLOCK, sender="quin@corp.example", message_id="s3")
    assert [r.to_address for r in rows(db_session, outbox.FORWARD_ALREADY_LOGGED)] == ["quin@corp.example"]


def test_switching_it_off_after_queueing_stops_the_email(db_session, dev_mail):
    two_forwarders(db_session)
    forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="t1")
    forward_result(db_session, OUTLOOK_BLOCK, sender="pia@corp.example", message_id="t2")
    set_setting(db_session, FORWARD_JOIN_EMAIL_ENABLED, "off")
    db_session.commit()
    mail.deliver_mail(db_session)
    [row] = rows(db_session, outbox.FORWARD_ALREADY_LOGGED)
    assert row.sent_at is None


def test_the_already_logged_email_uses_its_template_and_replies_to_the_forward(db_session, dev_mail):
    two_forwarders(db_session)
    forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="r1")
    forward_result(db_session, OUTLOOK_BLOCK, sender="pia@corp.example", message_id="r2")
    [row] = rows(db_session, outbox.FORWARD_ALREADY_LOGGED)
    assert reply_target(db_session, row, ["pia@corp.example"]) == "r2"
    defn = email_templates.REGISTRY["forward_already_logged"]
    assert "{reference}" in defn.body_default and defn.sample["reference"]


def test_an_empty_forward_of_an_email_whose_ticket_is_resolved_opens_a_linked_new_ticket(db_session):
    two_forwarders(db_session)
    old = forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="c1").ticket
    old.status = TicketStatus.RESOLVED
    db_session.add(old)
    db_session.commit()
    new = forward_result(db_session, OUTLOOK_BLOCK, sender="pia@corp.example", message_id="c2")
    assert new.outcome == TICKET_CREATED and new.ticket.id != old.id and len(tickets(db_session)) == 2
    linked = db_session.exec(select(RelatedTicket).where(RelatedTicket.ticket_id == new.ticket.id, RelatedTicket.related_ticket_id == old.id)).first()
    assert linked is not None and events_of(db_session, new.ticket, "follows")
    assert followers(db_session, new.ticket) == ["pia@corp.example"]
    assert rows(db_session, outbox.FORWARD_ALREADY_LOGGED) == []


# ---- Something typed, and never a reply ---------------------------------------------------------------------------


def test_a_forward_with_text_in_the_same_conversation_is_a_new_ticket_and_tells_the_old_requester_nothing(db_session, dev_mail):
    person(db_session, "owen@corp.example", "Owen Owner")
    old = forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="x1", conversation="conv-same").ticket
    triage_by_hand(db_session, old)
    second = forward_result(
        db_session, "Can you look at this?\n\n" + OUTLOOK_BLOCK, sender="owen@corp.example", message_id="x2", conversation="conv-same"
    )
    assert second.outcome == TICKET_CREATED and second.ticket.id != old.id
    assert second.ticket.requester_email == "owen@corp.example"
    assert followers(db_session, second.ticket) == ["sam@outside.example"]
    assert len(messages_of(db_session, old)) == 1  # nothing was added to the old ticket
    assert rows(db_session, outbox.FOLLOWER_UPDATE) == []  # and nothing reached its requester
    assert rows(db_session, outbox.FORWARD_ALREADY_LOGGED) == []


def test_a_forward_with_text_never_joins_even_when_the_same_email_is_an_open_ticket(db_session):
    two_forwarders(db_session)
    first = forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="y1").ticket
    second = forward_result(db_session, "Please fix\n\n" + OUTLOOK_BLOCK, sender="pia@corp.example", message_id="y2")
    assert second.outcome == TICKET_CREATED and second.ticket.id != first.id and second.ticket.requester_email == "pia@corp.example"


def test_a_forward_from_the_requester_in_a_matching_thread_is_still_not_a_reply(db_session):
    person(db_session, "jo@example.com", "Jo")
    ticket = open_ticket(db_session)  # jo's own ticket, conversation conv-m1
    result = forward_result(
        db_session, "Fyi\n\n" + OUTLOOK_BLOCK, sender="jo@example.com", message_id="z1", subject=f"FW: [{ticket.reference}] Printer jam", conversation="conv-m1"
    )
    assert result.outcome == TICKET_CREATED and result.ticket.id != ticket.id


def test_a_forward_with_no_readable_sent_line_has_no_fingerprint_and_makes_a_new_ticket(db_session):
    two_forwarders(db_session)
    block = OUTLOOK_BLOCK.replace("Sent: 27 November 2026 09:00\n", "")
    one = forward_result(db_session, block, sender="owen@corp.example", message_id="n1")
    two = forward_result(db_session, block, sender="pia@corp.example", message_id="n2")
    assert one.outcome == two.outcome == TICKET_CREATED and one.ticket.id != two.ticket.id
    assert one.ticket.forward_fingerprint is None and two.ticket.forward_fingerprint is None


def test_an_ordinary_reply_still_joins_its_ticket(db_session):
    person(db_session, "jo@example.com", "Jo")
    ticket = open_ticket(db_session)
    graph = FakeGraph()
    graph.add("q1", sender="jo@example.com", subject=f"RE: [{ticket.reference}] Printer jam", body="Still stuck", internetMessageHeaders=INTERNAL)
    graph.messages["q1"]["conversationId"] = "conv-m1"
    assert process_message(db_session, "q1", graph).outcome == REPLY_ADDED


def test_forwarding_ones_own_mail_is_never_a_reply_either(db_session):
    person(db_session, "owen@corp.example", "Owen Owner")
    own = OUTLOOK_BLOCK.replace("Sam Outside <sam@outside.example>", "Owen Owner <owen@corp.example>")
    first = forward_result(db_session, own, sender="owen@corp.example", message_id="o1", conversation="conv-own")
    second = forward_result(db_session, "More\n\n" + own, sender="owen@corp.example", message_id="o2", conversation="conv-own")
    assert second.outcome == TICKET_CREATED and second.ticket.id != first.ticket.id


# ---- The fingerprint ----------------------------------------------------------------------------------------------


def test_the_fingerprint_is_stored_only_on_a_forward_ticket_and_the_same_for_the_same_email(db_session):
    two_forwarders(db_session)
    fwd = forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="p1").ticket
    plain = open_ticket(db_session, message_id="p2")
    assert fwd.forward_fingerprint and len(fwd.forward_fingerprint) == 64 and plain.forward_fingerprint is None
    parts = forwards.read_forward("FW: x", OUTLOOK_BLOCK)
    assert parts.sent == "27 November 2026 09:00" and parts.subject == "Printer jam"
    assert forwards.fingerprint_of("SAM@outside.example", parts) == fwd.forward_fingerprint
    assert forwards.fingerprint_of("other@outside.example", parts) != fwd.forward_fingerprint
    reworded = forwards.ForwardParts(above="", from_text="", sent="27 November 2026 09:00:44", subject="RE:  printer JAM")
    assert forwards.fingerprint_of("sam@outside.example", reworded) == fwd.forward_fingerprint
    later = forwards.ForwardParts(above="", from_text="", sent="27 November 2026 09:01", subject="Printer jam")
    assert forwards.fingerprint_of("sam@outside.example", later) != fwd.forward_fingerprint


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Monday, 30 November 2026 10:15", "2026-11-30T10:15"),
        ("November 30, 2026 3:05 PM", "2026-11-30T15:05"),
        ("Mon, 30 Nov 2026 at 10:15", "2026-11-30T10:15"),
        ("30/11/2026 09:00:12", "2026-11-30T09:00"),
        ("12:00 AM 1 December 2026", "2026-12-01T00:00"),
        ("30 November 2026", None),  # no time
        ("10:15", None),  # no date
        ("", None),
    ],
)
def test_reading_a_sent_line(text, expected):
    assert forwards.read_sent(text) == expected


# ---- Follower updates ---------------------------------------------------------------------------------------------


def test_the_text_passed_to_followers_is_tidied_like_the_ticket_page():
    text = "Hello\n[Vardags]\n[cid:image001.png@01D]\nCall me 01234 <tel:01234>\nsee the guide<https://example.com/guide> now\n<https://example.com/x>"
    assert mail_text(text) == "Hello\nCall me 01234 \nsee the guide (https://example.com/guide) now\nhttps://example.com/x"
    assert mail_text("[Vardags]") == "[Vardags]"  # never left empty
    assert mail_text("a <b@c.d> and <note:x>") == "a <b@c.d> and <note:x>"


def test_a_follower_update_has_no_picture_line_tel_part_or_bare_link(db_session, dev_mail):
    from tests.test_follower_updates import reply, updates, world

    ticket = world(db_session)
    reply(db_session, ticket, "u1", body="Thanks\n[Vardags]\nPhone 0123 <tel:0123>\nGuide<https://example.com/g>")
    assert mail.deliver_mail(db_session) == (2, 0)  # pat and sam
    for row in updates(db_session):
        assert "[Vardags]" not in row.body and "<tel:" not in row.body and "<https" not in row.body
        assert "Guide (https://example.com/g)" in row.body and "Phone 0123" in row.body


def test_the_message_a_forward_opened_a_ticket_with_is_never_relayed_to_followers(db_session, dev_mail):
    from app.outbox import queue_follower_update

    person(db_session, "owen@corp.example", "Owen Owner")
    ticket = forward_result(db_session, "Can you look?\n\n" + OUTLOOK_BLOCK, sender="owen@corp.example", message_id="u2").ticket
    triage_by_hand(db_session, ticket)
    first = messages_of(db_session, ticket)[0]
    queue_follower_update(db_session, ticket, first, "sam@outside.example")  # sam follows it
    db_session.commit()
    mail.deliver_mail(db_session)  # (the receipt to the forwarder goes too)
    [row] = rows(db_session, outbox.FOLLOWER_UPDATE)
    assert row.sent_at is None and "forwarded" in (row.last_error or "").lower()


def test_a_reply_that_quotes_a_header_block_is_still_relayed(db_session, dev_mail):
    from tests.test_follower_updates import reply, updates, world

    ticket = world(db_session)
    reply(db_session, ticket, "u3", body="Can you look?\n\n" + OUTLOOK_BLOCK)
    assert mail.deliver_mail(db_session) == (2, 0)
    assert all(row.sent_at is not None for row in updates(db_session))


def test_a_repeat_forward_by_a_follower_records_nothing_and_sends_no_second_email(db_session, dev_mail):
    two_forwarders(db_session)
    forward_result(db_session, OUTLOOK_BLOCK, sender="owen@corp.example", message_id="d1")
    forward_result(db_session, OUTLOOK_BLOCK, sender="pia@corp.example", message_id="d2")
    again = forward_result(db_session, OUTLOOK_BLOCK, sender="pia@corp.example", message_id="d3")
    assert again.outcome == FORWARD_JOINED
    assert len(events_of(db_session, again.ticket, "mail_forward_joined")) == 1
    assert len(rows(db_session, outbox.FORWARD_ALREADY_LOGGED)) == 1


# ---- Names --------------------------------------------------------------------------------------------------------


def test_the_thread_shows_the_display_name_for_an_emailed_message(db_session):
    from app.messages import agent_timeline, record_inbound
    from app.models import User, UserRole
    from app.thread import build_thread
    from app.visibility import access_context
    from app.reply_channel import EMAIL

    ticket = open_ticket(db_session, sender="mdahir@example.com")
    person(db_session, "mdahir@example.com", "Mahamad Dahir")
    viewer = User(email="agent@example.com", display_name="Agent", role=UserRole.SUPER_ADMIN)
    db_session.add(viewer)
    db_session.commit()
    record_inbound(db_session, ticket, sender="mdahir@example.com", body="More", channel=EMAIL)
    db_session.commit()
    boxes = build_thread(db_session, ticket, agent_timeline(db_session, ticket), viewer, access_context(db_session, viewer), None, {})
    names = {b.who for b in boxes if b.message is not None}
    assert "Mahamad Dahir" in names and "Mdahir" not in names
