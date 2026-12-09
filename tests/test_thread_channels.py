"""#495: a reply to the requester sent by Teams and by email shows both channels in the agent's thread: the title, one chip per channel
and a delivery line per channel, including a Teams reply that fell back to email. The channels are worked out from the rows they left
(a TeamsPost for Teams, an OutboundEmail for email); there is no new column. The portal view is not touched."""

from datetime import datetime, timedelta, timezone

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
    assert "Replied to the requester in Teams and by email" in box
    assert ">Failed<" in box and "Sent by email instead" in box
    assert "Reply to the requester" in box and "Sent " in box


def test_a_teams_reply_still_retrying_says_retrying(client, db_session):
    box = reply_box(db_session, client, teams={"attempts": 2, "next_attempt_at": datetime.now(timezone.utc) + timedelta(minutes=8)})
    assert "Replied to the requester in Teams<" in box and ">Retrying<" in box
    assert "Sent by email instead" not in box and ">Email<" not in box


def test_a_teams_reply_that_failed_with_no_email_does_not_claim_it_was_sent(client, db_session):
    box = reply_box(db_session, client, teams={"gave_up": True, "last_error": "refused"})
    assert "Could not reply to the requester in Teams" in box and ">Failed<" in box and "Sent by email instead" not in box


def test_the_teams_words_come_from_one_mapping():
    from app.thread import SENT_BY_EMAIL_INSTEAD, TEAMS_STATES, reply_title

    assert set(TEAMS_STATES) == {"sent", "retrying", "failed"} and SENT_BY_EMAIL_INSTEAD == "Sent by email instead"
    assert reply_title(True, True) == "Replied to the requester in Teams and by email"
    assert reply_title(True, False) == "Replied to the requester in Teams"
    assert reply_title(False, True) == "Replied to the requester by email"
