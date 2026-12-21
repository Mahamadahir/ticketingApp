"""#523: a forward passed from agent to agent before it reaches the mailbox makes the first sender who is not an agent the requester
("look through agents"); agents' words are internal notes and only the outermost forwarder follows. Driven through the real ingest
path (`process_message`) with the simulated Graph of test_inbound_mail; the directory is the local stand-in built from the users.
The real nested bodies Graph gives are not proved: the staging checklist."""

import dataclasses

import pytest
from sqlmodel import select

from app import forwards, people_directory, thread
from app.attachments import files_by_message, store_attachment
from app.storage import LocalStorage
from app.thread import build_thread
from app.visibility import access_context
from app.messages import agent_timeline
from app.config import settings
from app.inbound import TICKET_CREATED, process_message
from app.models import InboundMail, Message, MessageDirection, NeverFollowAddress, OutboundEmail, Ticket, TicketFollower, TicketStatus, TreatAsEmptyRule, User, UserRole
from app.settings_store import MSP_ADDRESS, set_setting
from tests.conftest import add_membership, create_category, create_team, login_as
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


# ---- How the opening forwarded message is shown in the thread (#531) -------------------------------------------------------------


SIGNATURE = "Bea Agent\nIT Support Analyst\nTel: 020 7000 0000\nFax: 020 7000 0001\nWeb: www.corp.example\n[cid:image001.jpg@01DB1234.5678ABCD]"


@pytest.fixture
def titled(monkeypatch):
    """The forwarder's job title as the directory holds it (the local stand-in has none)."""
    real = people_directory.internal_person

    def internal_person(session, address):
        found = real(session, address)
        return dataclasses.replace(found, job_title="IT Support Analyst") if found is not None and found.mail == AGENT_B else found

    monkeypatch.setattr(people_directory, "internal_person", internal_person)


def opening_box(db_session, world, ticket):
    db_session.expire_all()
    viewer = world.users[AGENT_C]
    items = agent_timeline(db_session, ticket, viewer=(viewer, access_context(db_session, viewer)))
    files = files_by_message(db_session, viewer, access_context(db_session, viewer), [i.message for i in items if i.message is not None])
    built = build_thread(db_session, ticket, items, viewer, access_context(db_session, viewer), None, files)
    return next(b for b in built if b.message is not None and b.message.direction == MessageDirection.INBOUND)


def test_an_empty_forward_with_only_a_signature_shows_the_original_open_and_no_message(db_session, world, titled):
    body = nest((named(INSIDER), "The printer is jammed."), above_first=SIGNATURE)
    ticket = send(db_session, body)
    box = opening_box(db_session, world, ticket)
    assert box.title == "Forwarded by Bea Agent by email"
    assert box.forward.header == "From Ivan · Wednesday, 2 December 2026 09:10 · To: Someone"
    assert "The printer is jammed." in box.forward.original and "Subject: Printer jam" not in box.forward.original
    assert box.forward.wrote is None and "Tel: 020" in box.forward.above  # folded, never the main body
    assert box.body is None and box.quoted is None


def test_the_header_line_has_only_the_parts_that_were_found(db_session, world):
    chain, _ = forwards.read_chain("FW: x", nest((named(INSIDER), "x")))
    assert (chain[0].to, chain[0].cc) == ("Someone <someone@corp.example>", "")
    assert thread._people(chain[0].from_text) == "Ivan"
    assert thread._people("Sue Supplier <sue@supplier.example>; Ann <ann@corp.example>") == "Sue Supplier, Ann"
    assert thread._people("plain@corp.example") == "plain@corp.example"
    assert thread._people('"Smith, John" <j@corp.example>, "Bell, Brandon" <b@corp.example>') == "Smith, John, Bell, Brandon"
    assert thread._people("Smith, John <j@corp.example>; Bell <b@corp.example>") == "Smith, John, Bell"
    assert thread._people("Sue [mailto:sue@supplier.example]") == "Sue"


def test_a_forward_with_a_written_line_shows_it_with_wrote_and_the_original_open(db_session, world, titled):
    ticket = send(db_session, nest((named(HANNAH), "The printer is jammed."), above_first="Can you sort this please\n\n" + SIGNATURE))
    assert ticket.requester_email == AGENT_B
    box = opening_box(db_session, world, ticket)
    assert box.forward.wrote is not None and "Can you sort this please" in box.forward.wrote and box.forward.above is None
    assert "The printer is jammed." in box.forward.original and box.title == "Forwarded by Bea Agent by email"


def test_a_non_agent_forwarder_is_titled_forwarded_by_too_with_the_original_open(db_session, world):
    # The forwarder is the requester here (they wrote words), but the message still is a forward whose point is the original below, so
    # it says so; "Raised by email" would hide the original behind "Show quoted text".
    ticket = send(db_session, nest((named(SUPPLIER), "Your invoice is overdue."), above_first="FYI, please deal with this"), sender=MANAGER)
    assert ticket.requester_email == MANAGER
    box = opening_box(db_session, world, ticket)
    assert box.title == "Forwarded by Mia Manager by email" and "FYI, please deal with this" in box.forward.wrote
    assert "Your invoice is overdue." in box.forward.original and box.forward.header.startswith("From Sue")


def test_in_a_chain_the_header_line_is_the_requesters_block_not_the_agents_in_between(db_session, world):
    ticket = send(db_session, nest((named(AGENT_A), "See below"), (named(INSIDER), "The printer is jammed."), above_first=""))
    assert ticket.requester_email == INSIDER
    box = opening_box(db_session, world, ticket)
    assert box.forward.header.startswith("From Ivan") and "Alan" not in box.forward.header
    assert "The printer is jammed." in box.forward.original


def test_a_signature_picture_only_the_ignored_lines_point_at_is_not_listed_under_the_message(db_session, world, titled, tmp_path):
    ticket = send(db_session, nest((named(INSIDER), "The printer is jammed. [cid:screen.png@01DB1]"), above_first=SIGNATURE))
    message = opening_box(db_session, world, ticket).message
    store = LocalStorage(tmp_path)
    png = b"\x89PNG\r\n\x1a\n" + bytes(6000)
    for name in ("image001.jpg", "screen.png"):
        store_attachment(db_session, store, ticket=ticket, filename=name, data=png + name.encode(), message=message, inline=True)
    db_session.commit()
    box = opening_box(db_session, world, ticket)
    assert [f.filename for f in box.files] == ["screen.png"]  # the logo stays in the Attachments box (ticket_files), not under the message


# ---- An agent's words are not the requester's to read, and not shown twice on the agent page (#535) ----------------------------------

SIGN = "Bea Agent\nIT Support Analyst\nTel: 020 7000 0000"
BEA_WORDS = "Can you sort this please?"
ORIGINAL = "The printer is jammed."


def portal_page(client, ticket, who):
    login_as(client, who)
    page = client.get(f"/portal/{ticket.number}")
    assert page.status_code == 200
    return page.text


def test_an_agents_words_show_once_on_the_agent_page_as_the_note_and_the_box_has_the_muted_line(db_session, world, titled):
    ticket = send(db_session, nest((named(INSIDER), ORIGINAL), above_first=f"{BEA_WORDS}\n\n{SIGN}"))
    [(sender, body)] = notes(db_session, ticket)
    assert sender == "Bea Agent" and BEA_WORDS in body
    box = opening_box(db_session, world, ticket)
    assert box.forward.noted and box.forward.wrote is None and box.forward.above is None
    assert ORIGINAL in box.forward.original


def test_the_agent_page_text_has_the_muted_line_and_the_words_only_in_the_note(client, db_session, world, titled):
    ticket = send(db_session, nest((named(INSIDER), ORIGINAL), above_first=f"{BEA_WORDS}\n\n{SIGN}"))
    login_as(client, AGENT_C)
    html = client.get(f"/tickets/{ticket.number}").text
    assert "Bea Agent added an internal note (above)" in html and "Bea Agent wrote:" not in html
    assert html.count(BEA_WORDS) == 1


def test_a_non_agent_forwarder_is_still_shown_with_wrote_and_nothing_is_cut_in_the_portal(client, db_session, world):
    body = nest((named(SUPPLIER), "Your invoice is overdue."), above_first="FYI, please deal with this")
    ticket = send(db_session, body, sender=MANAGER)
    assert ticket.requester_email == MANAGER
    box = opening_box(db_session, world, ticket)
    assert box.forward.wrote and not box.forward.noted
    page = portal_page(client, ticket, MANAGER)
    assert "FYI, please deal with this" in page and "Your invoice is overdue." in page and "Sue" in page  # their whole message


def test_the_requester_sees_only_their_own_email_not_the_agents_words_signature_or_forward_header(client, db_session, world, titled):
    ticket = send(db_session, nest((named(INSIDER), ORIGINAL), above_first=f"{BEA_WORDS}\n\n{SIGN}"))
    page = portal_page(client, ticket, INSIDER)
    assert ORIGINAL in page
    for hidden in (BEA_WORDS, "IT Support Analyst", "020 7000 0000", "________", "Subject: Printer jam", "Wednesday, 2 December"):
        assert hidden not in page


def test_a_two_agent_chain_shows_the_requester_only_their_original(client, db_session, world):
    body = nest((named(AGENT_A), "Alan says: over to you"), (named(INSIDER), ORIGINAL), above_first="Bea says: look at this")
    ticket = send(db_session, body)
    assert ticket.requester_email == INSIDER
    page = portal_page(client, ticket, INSIDER)
    assert ORIGINAL in page and "Bea says" not in page and "Alan says" not in page and "From: Alan" not in page and "________" not in page
    assert forwards.requester_text(ticket.messages[0]).strip() == ORIGINAL


def test_the_cut_is_whole_for_block_zero_with_no_agent_and_empty_for_anything_unreadable(db_session, world):
    # The cut is on the stored message: block 0 and no agent flag is whole; an agent flag or a later block is cut.
    whole = Message(body="hello", forward_block=0, forward_agent=False)
    assert forwards.requester_text(whole) == "hello"
    assert forwards.requester_text(Message(body="hello")) == "hello"
    assert forwards.requester_text(Message(body="not a forward at all", forward_block=1)) == ""  # unreadable but cut: nothing, never the whole body
    assert forwards.requester_text(Message(body="agent words", forward_block=0, forward_agent=True)) == ""


def test_an_opening_forward_cut_for_the_requester_is_never_the_message_a_reply_quotes(client, db_session, world, titled):
    from app import mail_threading, outbox
    ticket = send(db_session, nest((named(INSIDER), ORIGINAL), above_first=f"{BEA_WORDS}\n\n{SIGN}"))
    mail = db_session.exec(select(InboundMail)).first()
    assert mail is not None and mail.graph_message_id == "c1"
    mail.cc_addresses = INSIDER  # the requester was copied on the forward: it would qualify, but quotes the agent's words
    db_session.add(mail)
    db_session.commit()
    row = OutboundEmail(kind=outbox.REPLY, ticket_id=ticket.id, to_address=INSIDER)
    assert mail_threading.reply_target(db_session, row, [INSIDER]) is None


def test_a_non_agent_forwarder_who_wrote_nothing_is_cut_from_the_requesters_portal_but_kept_on_the_agent_page(client, db_session, world, titled):
    ticket = send(db_session, nest((named(INSIDER), ORIGINAL), above_first="Mia Manager\nIT Support"), sender=MANAGER)
    assert ticket.requester_email == INSIDER
    message = ticket.messages[0]
    assert message.forward_relayed and not message.forward_agent
    page = portal_page(client, ticket, INSIDER)
    assert ORIGINAL in page
    for hidden in ("Mia Manager", "________", "Subject: Printer jam", "Wednesday, 2 December"):
        assert hidden not in page
    assert forwards.requester_text(message).strip() == ORIGINAL
    assert "Mia Manager" in message.body  # the stored body is whole: the agent page shows it
    login_as(client, AGENT_C)
    assert "Printer jam" in client.get(f"/tickets/{ticket.number}").text


def test_the_forwarder_who_follows_sees_the_same_cut_in_the_portal(client, db_session, world):
    ticket = send(db_session, nest((named(INSIDER), ORIGINAL), above_first="Mia Manager\nIT Support"), sender=MANAGER)
    assert MANAGER in followers(db_session, ticket)
    page = portal_page(client, ticket, MANAGER)
    assert ORIGINAL in page and "________" not in page


def test_a_requester_who_forwarded_their_own_email_sees_it_whole(client, db_session, world):
    ticket = send(db_session, nest((named(SUPPLIER), "Your invoice is overdue."), above_first="FYI, please deal with this"), sender=MANAGER)
    message = ticket.messages[0]
    assert not message.forward_relayed
    assert forwards.requester_text(message) == message.body


def test_the_relayed_flag_alone_cuts_and_never_fails_open(db_session, world):
    assert forwards.requester_text(Message(body="whole", forward_block=0, forward_relayed=True)) == ""  # unreadable: nothing, not the body
    assert forwards.requester_text(Message(body="whole", forward_block=0, forward_relayed=False)) == "whole"
