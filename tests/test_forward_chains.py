"""#523: a forward passed from agent to agent before it reaches the mailbox makes the first sender who is not an agent the requester
("look through agents"); agents' words are internal notes and only the outermost forwarder follows. Driven through the real ingest
path (`process_message`) with the simulated Graph of test_inbound_mail; the directory is the local stand-in built from the users.
The real nested bodies Graph gives are not proved: the staging checklist."""

import pytest
from sqlmodel import select

from app import forwards, people_directory
from app.config import settings
from app.inbound import TICKET_CREATED, process_message
from app.models import Message, MessageDirection, NeverFollowAddress, OutboundEmail, Ticket, TicketFollower, TicketStatus, TreatAsEmptyRule, User, UserRole
from app.settings_store import MSP_ADDRESS, set_setting
from tests.conftest import add_membership, create_category, create_team
from tests.test_inbound_mail import MAILBOX, FakeGraph, events_of
from tests.test_outbound_mail import dev_mail  # noqa: F401  (a fixture)

INTERNAL = [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}]
AGENT_B = "bea@corp.example"  # the agent who sends it to the mailbox
AGENT_A = "alan@corp.example"
AGENT_C = "cath@corp.example"
HANNAH = "hannah@outside.example"
MANAGER = "mia@corp.example"
SUPPLIER = "sue@supplier.example"
INSIDER = "ivan@corp.example"  # inside the organisation, not an agent


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", MAILBOX)


@pytest.fixture
def world(db_session):
    desk = create_team(db_session, "Desk")
    forwarding = create_category(db_session, desk, "Email Forwarding")
    users = {}
    for address, name, role in (
        (AGENT_B, "Bea Agent", UserRole.AGENT), (AGENT_A, "Alan Agent", UserRole.AGENT), (AGENT_C, "Cath Agent", UserRole.SUPER_ADMIN),
        (MANAGER, "Mia Manager", UserRole.END_USER), (INSIDER, "Ivan Insider", UserRole.END_USER),
    ):
        users[address] = User(email=address, display_name=name, role=role)
        db_session.add(users[address])
    db_session.add(TreatAsEmptyRule(match_type="equals", pattern="IT Support", created_by="admin@corp.example"))
    db_session.commit()
    for address in (AGENT_B, AGENT_A):
        add_membership(db_session, users[address].id, desk.id)
    return type("World", (), {"desk": desk, "forwarding": forwarding, "users": users})


def outlook(sender, sent, text, above="", subject="Printer jam"):
    """One Outlook-style forwarded block: the words written above it, then the header block, then `text` (which may hold the next block)."""
    return (
        (f"{above}\n\n" if above else "")
        + "________________________________\n"
        + f"From: {sender}\n"
        + f"Sent: {sent}\n"
        + "To: Someone <someone@corp.example>\n"
        + f"Subject: {subject}\n\n"
        + text
    )


def gmail(sender, date, text, above="", subject="Printer jam"):
    return (
        (f"{above}\n\n" if above else "")
        + "---------- Forwarded message ---------\n"
        + f"From: **{sender.split('<')[0].strip()}** <{sender.split('<')[1]}\n"
        + f"Date: {date}\n"
        + f"Subject: {subject}\n"
        + "To: <someone@corp.example>\n\n"
        + text
    )


def nest(*links, above_first="", style=outlook):
    """`links` are (sender, words that sender wrote above the next block) from the outside in; the innermost one's words are the
    original mail's text. The result is the body Bea (or whoever) sends, with `above_first` above the first block."""
    sent = ["Wednesday, 2 December 2026 09:%02d" % (10 + i) for i in range(len(links))]
    if style is gmail:
        sent = ["Wed, 2 Dec 2026 at 09:%02d" % (10 + i) for i in range(len(links))]
    text = links[-1][1] or "The printer is jammed."
    body = style(links[-1][0], sent[-1], text, above=links[-2][1] if len(links) > 1 else above_first)  # the innermost block is the original mail
    for i in range(len(links) - 2, -1, -1):
        above = links[i - 1][1] if i > 0 else above_first
        body = style(links[i][0], sent[i], body, above=above, subject="FW: Printer jam")  # every outer block was itself forwarded
    return body


def send(db_session, body, *, sender=AGENT_B, message_id="c1", subject="FW: Printer jam", headers=INTERNAL):
    graph = FakeGraph()
    graph.add(message_id, sender=sender, subject=subject, body=body, internetMessageHeaders=headers)
    result = process_message(db_session, message_id, graph)
    db_session.commit()
    assert result.outcome == TICKET_CREATED
    db_session.expire_all()
    return db_session.get(Ticket, result.ticket.id)


def followers(db_session, ticket):
    db_session.expire_all()
    return sorted(f.email for f in db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).all())


def notes(db_session, ticket):
    db_session.expire_all()
    rows = db_session.exec(
        select(Message).where(Message.ticket_id == ticket.id, Message.direction == MessageDirection.INTERNAL).order_by(Message.id)
    ).all()
    return [(m.body.split(" wrote this")[0], m.body) for m in rows]


def event_text(db_session, ticket):
    [event] = events_of(db_session, ticket, forwards.EVENT_MAIL_FORWARDED)
    return event.detail


def named(sender):
    return f"{sender.split('@')[0].title()} <{sender}>"


# ---- Reading the chain -------------------------------------------------------------------------------------------


def test_the_chain_is_read_from_the_outside_in_with_each_blocks_words(db_session):
    body = nest((named(AGENT_A), "A says hello"), (named(HANNAH), "The printer is jammed."), above_first="B says hi")
    chain, truncated = forwards.read_chain("FW: x", body)
    assert [forwards.original_address(db_session, c.from_text)[0] for c in chain] == [AGENT_A, HANNAH]
    assert [c.above for c in chain] == ["B says hi", "A says hello"]
    assert not truncated


def test_a_gmail_style_nested_chain_is_read_too(db_session):
    body = nest((named(AGENT_A), ""), (named(HANNAH), "The printer is jammed."), style=gmail)
    chain, _ = forwards.read_chain("Fwd: x", body)
    assert [forwards.original_address(db_session, c.from_text)[0] for c in chain] == [AGENT_A, HANNAH]
    assert chain[1].sent.startswith("Wed, 2 Dec 2026")


def test_read_forward_still_gives_the_outermost_block_only(db_session):
    body = nest((named(AGENT_A), ""), (named(HANNAH), "The printer is jammed."), above_first="hi")
    parts = forwards.read_forward("FW: x", body)
    assert parts.above == "hi" and AGENT_A in parts.from_text


def test_a_reply_quote_below_a_forward_ends_the_chain(db_session):
    body = outlook(named(HANNAH), "Wednesday, 2 December 2026 09:10", "Thanks\n\nOn Tue, 1 Dec 2026 at 10:00, Zed <z@x.example> wrote:\n> old")
    chain, truncated = forwards.read_chain("FW: x", body)
    assert len(chain) == 1 and not truncated


def test_a_quoted_history_inside_the_original_mail_is_not_a_hop(db_session):
    # Hannah's own mail (Subject: Printer jam, not forwarded) quotes an older Outlook-style message from someone else.
    older = outlook(named(SUPPLIER), "Monday, 30 November 2026 08:00", "Earlier thread.", subject="RE: Printer jam")
    body = nest((named(AGENT_A), ""), (named(HANNAH), "The printer is jammed again.\n\n" + older))
    chain, truncated = forwards.read_chain("FW: x", body)
    assert [forwards.original_address(db_session, c.from_text)[0] for c in chain] == [AGENT_A, HANNAH] and not truncated


def test_a_wrapped_recipient_line_is_part_of_the_header_not_words(db_session, world):
    wrapped = outlook(named(SUPPLIER), "Wednesday, 2 December 2026 09:11", "Your invoice is overdue.").replace(
        "To: Someone <someone@corp.example>\n", "To: Someone <someone@corp.example>; Other <other@corp.example>;\n    Third <third@corp.example>\n"
    )
    body = outlook(named(MANAGER), "Wednesday, 2 December 2026 09:10", wrapped, subject="FW: Printer jam").replace(
        "To: Someone <someone@corp.example>\n", "To: Someone <someone@corp.example>; Other <other@corp.example>;\n    Third <third@corp.example>\n", 1
    )
    ticket = send(db_session, body)
    assert ticket.requester_email == SUPPLIER and followers(db_session, ticket) == sorted([MANAGER, AGENT_B])


def test_only_five_blocks_are_read_and_the_rest_reported(db_session):
    links = [(named(f"a{i}@corp.example"), "") for i in range(7)]
    chain, truncated = forwards.read_chain("FW: x", nest(*links))
    assert len(chain) == forwards.MAX_CHAIN and truncated


# ---- Through the ingest path ---------------------------------------------------------------------------------------


def test_user_to_agent_a_to_agent_b_with_nothing_written_makes_the_user_the_requester_and_b_the_only_follower(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), ""), (named(HANNAH), "The printer is jammed.")))
    assert ticket.requester_email == HANNAH
    assert followers(db_session, ticket) == [AGENT_B]
    assert notes(db_session, ticket) == []
    text = event_text(db_session, ticket)
    assert text.startswith(f"Forwarded by {AGENT_B}, passed through {AGENT_A}; {HANNAH} is the requester")


def test_see_below_by_both_agents_is_kept_as_two_internal_notes(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), "see below"), (named(INSIDER), "The printer is jammed."), above_first="see below"))
    assert ticket.requester_email == INSIDER and followers(db_session, ticket) == [AGENT_B]
    assert [sender for sender, _ in notes(db_session, ticket)] == ["Bea Agent", "Alan Agent"]
    assert all(body.endswith("see below") for _, body in notes(db_session, ticket))
    assert "kept as an internal note" in event_text(db_session, ticket)


def test_real_text_from_agent_b_is_still_an_internal_note_and_the_user_the_requester(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), ""), (named(INSIDER), "The printer is jammed."), above_first="Hannah's printer keeps jamming, please look today."))
    assert ticket.requester_email == INSIDER and followers(db_session, ticket) == [AGENT_B]
    [(sender, body)] = notes(db_session, ticket)
    assert sender == "Bea Agent" and "keeps jamming" in body


def test_an_agent_forwarding_an_insiders_mail_with_words_is_not_the_requester(db_session, world):
    ticket = send(db_session, nest((named(INSIDER), "The printer is jammed."), above_first="Please sort this out"))
    assert ticket.requester_email == INSIDER and followers(db_session, ticket) == [AGENT_B]
    assert [sender for sender, _ in notes(db_session, ticket)] == ["Bea Agent"]


def test_an_agent_forwarding_an_outside_senders_mail_with_words_is_the_requester_and_the_outsider_follows(db_session, world):
    ticket = send(db_session, nest((named(HANNAH), "The printer is jammed."), above_first="Please sort this out"))
    assert ticket.requester_email == AGENT_B and followers(db_session, ticket) == [HANNAH]
    assert notes(db_session, ticket) == []  # their words are their message, not a note
    assert f"{AGENT_B} is the requester and {HANNAH} follows" in event_text(db_session, ticket)


def test_an_outside_supplier_then_agent_a_with_words_then_agent_b_empty_makes_a_the_requester(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), "Sue says the invoice is wrong, can you look"), (named(SUPPLIER), "Your invoice is overdue.")))
    assert ticket.requester_email == AGENT_A
    assert followers(db_session, ticket) == sorted([SUPPLIER, AGENT_B])
    assert notes(db_session, ticket) == []


def test_two_agents_with_words_before_an_outside_sender_stop_at_the_inner_one_and_the_other_stays_a_note(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), "A's words"), (named(HANNAH), "Help"), above_first="B's words"))
    assert ticket.requester_email == AGENT_A and followers(db_session, ticket) == sorted([HANNAH, AGENT_B])
    assert [sender for sender, _ in notes(db_session, ticket)] == ["Bea Agent"]


def test_an_outside_sender_with_no_agent_words_is_still_the_requester(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), ""), (named(HANNAH), "Help")))
    assert ticket.requester_email == HANNAH and followers(db_session, ticket) == [AGENT_B]


def test_a_directory_failure_treats_the_sender_as_outside_and_says_so(db_session, world, monkeypatch):
    real = people_directory.internal_person

    def flaky(session, address):
        if address == INSIDER:
            raise people_directory.DirectoryError("down")
        return real(session, address)

    monkeypatch.setattr(people_directory, "internal_person", flaky)
    ticket = send(db_session, nest((named(INSIDER), "The printer is jammed."), above_first="Please sort this out"))
    assert ticket.requester_email == AGENT_B and followers(db_session, ticket) == [INSIDER]
    assert "could not be asked whether" in event_text(db_session, ticket)


def test_a_manager_forwarding_a_suppliers_mail_with_words_is_the_requester_and_the_supplier_and_the_agent_follow(db_session, world):
    body = nest((named(MANAGER), "Please chase this for me"), (named(SUPPLIER), "Your invoice is overdue."))
    ticket = send(db_session, body)
    assert ticket.requester_email == MANAGER
    assert followers(db_session, ticket) == sorted([SUPPLIER, AGENT_B])
    assert notes(db_session, ticket) == []
    assert f"{MANAGER} is the requester and {SUPPLIER} follows ({MANAGER} wrote a message above it)" in event_text(db_session, ticket)


def test_a_manager_who_wrote_nothing_is_passed_through_and_follows(db_session, world):
    ticket = send(db_session, nest((named(MANAGER), ""), (named(SUPPLIER), "Your invoice is overdue.")))
    assert ticket.requester_email == SUPPLIER
    assert followers(db_session, ticket) == sorted([MANAGER, AGENT_B])


def test_a_non_agent_forwarder_with_words_is_still_the_requester_and_the_chain_is_not_read(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), ""), (named(HANNAH), "Help"), above_first="Please help with this"), sender=MANAGER)
    assert ticket.requester_email == MANAGER and followers(db_session, ticket) == [AGENT_A]
    assert notes(db_session, ticket) == []


def test_when_every_link_is_an_agent_the_innermost_sender_is_the_requester(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), "fyi"), (named(AGENT_C), "I need a new keyboard")))
    assert ticket.requester_email == AGENT_C
    assert followers(db_session, ticket) == [AGENT_B]
    assert [sender for sender, _ in notes(db_session, ticket)] == ["Alan Agent"]


@pytest.mark.parametrize("inner", [MAILBOX, "never@lists.example", "msp@supplier.example", "Just A Name"])
def test_an_inner_sender_who_cannot_be_used_falls_back_to_the_forwarder(db_session, world, inner):
    db_session.add(NeverFollowAddress(email="never@lists.example", added_by="admin@corp.example"))
    set_setting(db_session, MSP_ADDRESS, "msp@supplier.example")
    db_session.commit()
    sender = inner if "@" not in inner else named(inner)
    ticket = send(db_session, nest((named(AGENT_A), ""), (sender, "The printer is jammed.")))
    assert ticket.requester_email == AGENT_B and followers(db_session, ticket) == []
    assert "could not be read" in event_text(db_session, ticket) and "so the forwarder is the requester" in event_text(db_session, ticket)


def test_a_resolved_forward_through_a_chain_logs_the_job_for_the_user(db_session, world, dev_mail):
    ticket = send(
        db_session,
        nest((named(AGENT_A), "fyi"), (named(HANNAH), "Please fix my email forwarding."), above_first="Resolved - Email Forwarding\nSet it up."),
    )
    assert ticket.requester_email == HANNAH
    assert ticket.status == TicketStatus.RESOLVED and ticket.category_id == world.forwarding.id
    assert followers(db_session, ticket) == [AGENT_B]
    assert ticket.assigned_agent_id == world.users[AGENT_B].id
    # Alan's words are a note; Bea's trigger lines are the logged job's, not a second note.
    assert [sender for sender, _ in notes(db_session, ticket)] == ["Alan Agent"]
    assert not db_session.exec(select(OutboundEmail)).all()


def test_gmail_style_nested_forwards_work_through_ingest(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), ""), (named(HANNAH), "The printer is jammed."), style=gmail), subject="Fwd: Printer jam")
    assert ticket.requester_email == HANNAH and followers(db_session, ticket) == [AGENT_B]


def test_a_chain_of_agents_deeper_than_the_cap_says_so(db_session, world):
    for i in range(7):
        db_session.add(User(email=f"a{i}@corp.example", display_name=f"Agent {i}", role=UserRole.AGENT))
    db_session.commit()
    ticket = send(db_session, nest(*[(named(f"a{i}@corp.example"), "") for i in range(7)]))
    assert ticket.requester_email == "a4@corp.example"  # the innermost one read
    assert f"Only the first {forwards.MAX_CHAIN} forwarded messages" in event_text(db_session, ticket)


def test_an_empty_chain_forward_of_an_email_already_a_ticket_joins_it(db_session, world):
    first = send(db_session, outlook(named(HANNAH), "Wednesday, 2 December 2026 09:11", "The printer is jammed."), sender=AGENT_A, message_id="m1")
    graph = FakeGraph()
    graph.add("m2", sender=AGENT_B, subject="FW: Printer jam", internetMessageHeaders=INTERNAL,
              body=nest((named(AGENT_A), ""), (named(HANNAH), "The printer is jammed.")))
    result = process_message(db_session, "m2", graph)
    db_session.commit()
    assert result.outcome == "forward_joined" and result.ticket.id == first.id
    assert AGENT_B in followers(db_session, first)
