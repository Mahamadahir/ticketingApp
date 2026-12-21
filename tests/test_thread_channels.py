"""#495: a reply to the requester sent by Teams and by email shows both channels in the agent's thread: the title, one chip per channel
and a delivery line per channel, including a Teams reply that fell back to email. The channels are worked out from the rows they left
(a TeamsPost for Teams, an OutboundEmail for email); there is no new column. The portal view is not touched."""

from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app.models import MessageDirection, OutboundEmail, TeamsPost
from app.reply_channel import EMAIL
from app.teams import MAX_ATTEMPTS
from tests.test_sla import triaged_ticket
from tests.test_ticket_thread import add, boxes, thread_html, user_id


def reply_box(db, client, *, teams=None, email=None, body="Both words"):
    """An agent's reply with the rows its channels left: a TeamsPost (fields in `teams`) and an OutboundEmail (fields in `email`),
    either or neither. Returns the reply's box."""
    ticket, _ = triaged_ticket(client, db)
    me = user_id(db, "agent@example.com")
    message = add(db, ticket, body, MessageDirection.OUTBOUND, channel="teams" if teams is not None else EMAIL, sender="Agent", author=me)
    if teams is not None:
        fields = dict(teams)
        if fields.pop("gave_up", False):
            fields["attempts"] = MAX_ATTEMPTS
        db.add(TeamsPost(kind="requester_message", ticket_id=ticket.id, message_id=message.id, **fields))
    if email is not None:
        db.add(OutboundEmail(kind="reply", ticket_id=ticket.id, message_id=message.id, to_address="me@example.com", **email))
    db.commit()
    return next(b for b in boxes(thread_html(client, ticket)) if body in b)


def test_a_reply_by_email_only_is_unchanged(client, db_session):
    box = reply_box(db_session, client, email={"sent_at": datetime.now(timezone.utc)})
    assert "Emailed the requester" in box and "Reply to the requester" in box and "Teams message" not in box
    assert ">Email<" in box and ">Teams<" not in box


def test_a_reply_by_teams_only_shows_one_teams_chip_and_a_teams_line(client, db_session):
    box = reply_box(db_session, client, teams={"sent_at": datetime.now(timezone.utc)})
    assert "Replied to the requester in Teams<" in box and "and by email" not in box
    assert ">Teams<" in box and ">Email<" not in box
    assert "Teams message to the requester" in box and "Reply to the requester" not in box


def test_a_reply_by_teams_and_email_shows_both_chips_and_both_lines(client, db_session):
    now = datetime.now(timezone.utc)
    box = reply_box(db_session, client, teams={"sent_at": now}, email={"sent_at": now})
    assert "Replied to the requester in Teams and by email" in box
    assert ">Teams<" in box and ">Email<" in box
    assert "Teams message to the requester" in box and "Reply to the requester" in box
    assert "Sent by email instead" not in box


def test_a_teams_reply_that_failed_shows_teams_failed_and_email_sent_instead(client, db_session):
    box = reply_box(db_session, client, teams={"gave_up": True, "last_error": "refused"}, email={"sent_at": datetime.now(timezone.utc)})
    assert "Replied to the requester by email (Teams failed)" in box and "in Teams" not in box.split("Teams message")[0]
    assert ">Teams<" in box and ">Email<" in box  # the chips stay Teams and Email
    assert ">Failed<" in box and "Sent by email instead" in box
    assert "Reply to the requester" in box and "Sent " in box


def test_a_teams_reply_still_retrying_says_retrying(client, db_session):
    box = reply_box(db_session, client, teams={"attempts": 2, "next_attempt_at": datetime.now(timezone.utc) + timedelta(minutes=8)})
    assert "Sending to the requester in Teams<" in box and ">Retrying<" in box
    assert "Sent by email instead" not in box and ">Email<" not in box


def test_a_teams_reply_still_retrying_with_an_email_sent_says_it_went_by_email(client, db_session):
    box = reply_box(
        db_session, client, teams={"attempts": 2, "next_attempt_at": datetime.now(timezone.utc) + timedelta(minutes=8)},
        email={"sent_at": datetime.now(timezone.utc)},
    )
    assert "Replied to the requester by email (Teams still trying)" in box and ">Retrying<" in box and ">Email<" in box


def test_a_teams_reply_that_failed_with_no_email_does_not_claim_it_was_sent(client, db_session):
    box = reply_box(db_session, client, teams={"gave_up": True, "last_error": "refused"})
    assert "Could not reply to the requester in Teams" in box and ">Failed<" in box and "Sent by email instead" not in box


def test_the_teams_words_come_from_one_mapping():
    from app.thread import REPLY_TITLES, SENT_BY_EMAIL_INSTEAD, TEAMS_STATES, reply_title

    assert set(TEAMS_STATES) == {"sent", "retrying", "failed"} and SENT_BY_EMAIL_INSTEAD == "Sent by email instead"
    assert set(REPLY_TITLES) == {(state, email) for state in TEAMS_STATES for email in (True, False)}
    assert reply_title("sent", True) == "Replied to the requester in Teams and by email"
    assert reply_title("sent", False) == "Replied to the requester in Teams"
    assert reply_title("failed", True) == "Replied to the requester by email (Teams failed)"
    assert reply_title("failed", False) == "Could not reply to the requester in Teams"
    assert reply_title("retrying", True) == "Replied to the requester by email (Teams still trying)"
    assert reply_title("retrying", False) == "Sending to the requester in Teams"


# ---- #530: the chip, the card and the hint name the action and the route before the agent types ----------------


def card(client, ticket):
    return client.get(f"/tickets/{ticket.number}?action=email").text


def teams_ticket(client, db, monkeypatch, *, also_email=False, followers=0):
    from app import teams
    from app.followers import add_follower
    from app.models import User

    monkeypatch.setattr(teams, "can_message_requester", lambda session, ticket: True)
    ticket, _ = triaged_ticket(client, db)
    ticket.last_requester_channel = "teams"
    db.add(ticket)
    db.add(User(email="me@example.com", display_name="Ann Requester", teams_replies_also_email=also_email))
    for n in range(followers):
        add_follower(db, ticket, f"follower{n}@example.com", "agent@example.com")
    db.commit()
    return ticket


def test_the_chip_and_the_card_say_reply_to_user(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    page = client.get(f"/tickets/{ticket.number}").text
    assert ">Reply to user<" in page and "Email user" not in page
    assert "Reply to the requester" in card(client, ticket) and "Email the requester" not in card(client, ticket)


def test_the_hint_on_an_email_ticket_names_the_address(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    assert "Goes to me@example.com by email and is copied to 0 followers." in card(client, ticket)


def test_the_hint_for_a_teams_requester_says_teams_only(client, db_session, monkeypatch):
    ticket = teams_ticket(client, db_session, monkeypatch)
    html = card(client, ticket)
    assert "Goes to Ann Requester in Teams." in html and "by email" not in html.split("Goes to")[1].split("</p>")[0]


def test_the_hint_for_a_teams_and_email_requester_says_both(client, db_session, monkeypatch):
    ticket = teams_ticket(client, db_session, monkeypatch, also_email=True)
    html = card(client, ticket)
    assert "Goes to Ann Requester in Teams and by email." in html and "Leave everyone unticked" not in html


def test_the_hint_for_a_teams_requester_with_followers_says_they_are_copied_and_how_to_send_only_in_teams(client, db_session, monkeypatch):
    ticket = teams_ticket(client, db_session, monkeypatch, followers=2)
    html = card(client, ticket)
    assert "Goes to Ann Requester in Teams and by email, copied to 2 followers. Leave everyone unticked to send it only in Teams." in html
    assert "<legend>Copy to (by email)</legend>" in html and "Copy this email to" not in html


def test_the_hint_does_not_tell_the_agent_to_untick_an_internal_follower(client, db_session, monkeypatch):
    from app.followers import add_follower
    from app.models import User

    ticket = teams_ticket(client, db_session, monkeypatch)
    agent = db_session.exec(select(User).where(User.email == "agent@example.com")).one()
    add_follower(db_session, ticket, "agent@example.com", "agent@example.com", internal_user=agent)
    db_session.commit()
    html = card(client, ticket)
    assert "Goes to Ann Requester in Teams and by email, copied to 1 follower." in html and "Leave everyone unticked" not in html


def test_the_hint_with_one_follower_for_a_teams_and_email_requester_has_no_unticking_sentence(client, db_session, monkeypatch):
    ticket = teams_ticket(client, db_session, monkeypatch, also_email=True, followers=1)
    html = card(client, ticket)
    assert "Goes to Ann Requester in Teams and by email, copied to 1 follower." in html and "Leave everyone unticked" not in html


# ---- #538: a message's chip follows its channel ----------------------------------------------------------------------------


def chip_box(db, client, channel, direction, body, **extra):
    ticket, _ = triaged_ticket(client, db)
    me = user_id(db, "agent@example.com")
    author = me if direction == MessageDirection.OUTBOUND else None
    add(db, ticket, body, direction, channel=channel, sender="Someone", author=author, **extra)
    return next(b for b in boxes(thread_html(client, ticket)) if body in b)


def test_a_teams_inbound_message_shows_a_grey_teams_chip(client, db_session):
    box = chip_box(db_session, client, "teams", MessageDirection.INBOUND, "Hello from Teams")
    assert "Raised in Teams" in box and ">Teams<" in box and ">Email<" not in box
    assert "t-gray" in box and "t-blue" not in box


def test_an_email_inbound_message_shows_a_grey_email_chip(client, db_session):
    box = chip_box(db_session, client, EMAIL, MessageDirection.INBOUND, "Hello by email")
    assert ">Email<" in box and ">Teams<" not in box and "t-gray" in box


def test_a_portal_reply_shows_its_own_chip(client, db_session):
    box = chip_box(db_session, client, "portal", MessageDirection.INBOUND, "Hello from the portal")
    assert ">Portal reply<" in box and ">Email<" not in box


def test_a_message_an_agent_logged_shows_its_own_chip(client, db_session):
    box = chip_box(db_session, client, "agent", MessageDirection.INBOUND, "Logged for them")
    assert ">Logged by an agent<" in box and ">Email<" not in box


def test_a_row_with_no_channel_keeps_the_email_chip(client, db_session):
    box = chip_box(db_session, client, None, MessageDirection.INBOUND, "Old row")
    assert ">Email<" in box and ">Teams<" not in box


def test_a_teams_reply_without_a_post_row_shows_a_blue_teams_chip(client, db_session):
    box = chip_box(db_session, client, "teams", MessageDirection.OUTBOUND, "Replied in Teams")
    assert "Replied to the requester in Teams" in box and ">Teams<" in box and ">Email<" not in box and "t-blue" in box


def test_an_outbound_portal_reply_shows_the_portal_chip_matching_its_title(client, db_session):
    box = chip_box(db_session, client, "portal", MessageDirection.OUTBOUND, "Answered in the portal")
    assert "Replied to the requester in the portal" in box and ">Portal reply<" in box and ">Email<" not in box and "t-blue" in box


def test_an_outbound_message_an_agent_logged_keeps_the_plain_chip(client, db_session):
    box = chip_box(db_session, client, "agent", MessageDirection.OUTBOUND, "Agent channel out")
    assert ">Email<" in box and "Message to requester" not in box
