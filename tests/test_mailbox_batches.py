"""Changes on one request that start or end together give one email per person (#536), and the emails name people.
A batch is the changes on a request with the same start (or the same end); the last of them to settle sends the emails for all."""

from datetime import timedelta

import pytest
from sqlmodel import select

from app import mailbox_changes
from app.mailbox_changes import create_mailbox_change, stop_now, stop_request_now
from app.mailbox_executor import OUTCOME_PERMANENT, OUTCOME_RETRYABLE
from app.models import MailboxChange, Message, TicketEvent, User, UserRole
from app.outbox import MAILBOX_CHANGE
from tests.test_mailbox_changes import (  # noqa: F401  (fixtures and helpers)
    OWNER, TARGET, fake_exchange, mails, notes, now, reload, request_ticket, run,
)
from tests.test_resolution import dev_mail  # noqa: F401
from tests.conftest import create_team

THIRD = "sam@example.com"


def make(db_session, ticket, kind, target=TARGET, start=None, lasts=timedelta(hours=8), owner=OWNER, **names):
    change = create_mailbox_change(
        db_session, ticket, kind=kind, owner_address=owner, target_address=target, starts_at=start, ends_at=start + lasts,
        created_by=OWNER, **names,
    )
    db_session.commit()
    return change


@pytest.fixture
def pair(db_session):
    """Full access and Send As for Jane on the requester's own mailbox, together (#310)."""
    ticket = request_ticket(db_session, create_team(db_session, "Desk"))
    start = now() + timedelta(hours=2)
    return ticket, make(db_session, ticket, "full_access", start=start), make(db_session, ticket, "send_as", start=start)


def settle_in_two_claims(db_session, monkeypatch, at):
    monkeypatch.setattr(mailbox_changes, "MAX_PER_RUN", 1)  # one change per run: the two are settled in separate claims
    assert run(db_session, at) == 1
    first = len(mails(db_session))
    assert run(db_session, at) == 1
    return first


def test_start_one_requester_notice_and_one_target_email_listing_both_and_nothing_after_the_first(db_session, pair, monkeypatch, dev_mail):
    ticket, full, send_as = pair
    first = settle_in_two_claims(db_session, monkeypatch, full.starts_at + timedelta(minutes=1))

    assert first == 0  # nothing went out after the first change: it is held for the second
    [to_requester] = mails(db_session, "notice")
    [to_target] = mails(db_session, MAILBOX_CHANGE)
    assert to_requester.to_address == OWNER and to_target.to_address == TARGET
    said = notes(db_session, ticket, visible=True)[-1].body
    assert "Full access to your mailbox" in said and "send email as you" in said
    assert "You now have Full access" in to_target.body and "You can now send email as" in to_target.body
    assert "It can take a short while to appear in Outlook" in to_target.body  # the Full access email, the one that says more
    [notice] = [m for m in notes(db_session, ticket, visible=True) if "Full access to your mailbox" in m.body]
    full, send_as = reload(db_session, full, send_as)
    assert full.started_message_id == send_as.started_message_id == notice.id  # the Teams Stop now points at the one notice
    assert full.started_notified_at is not None and send_as.started_notified_at is not None


def test_end_one_requester_notice_and_one_target_email_listing_both(db_session, pair, monkeypatch, dev_mail):
    ticket, full, send_as = pair
    run(db_session, full.starts_at + timedelta(minutes=1))
    before = len(mails(db_session))
    notices_before = len(notes(db_session, ticket, visible=True))

    first = settle_in_two_claims(db_session, monkeypatch, full.ends_at + timedelta(minutes=1)) - before

    assert first == 0
    new = mails(db_session)[before:]
    assert sorted(m.to_address for m in new) == sorted([OWNER, TARGET])
    target_mail = next(m for m in new if m.to_address == TARGET)
    assert "no longer have Full access" in target_mail.body and "can no longer send email as" in target_mail.body
    assert len(notes(db_session, ticket, visible=True)) == notices_before + 1  # one ended note for the batch
    assert len(db_session.exec(select(TicketEvent).where(TicketEvent.event_type == "mailbox_change_ended")).all()) == 2  # events stay one per change


def test_two_people_in_one_window_one_notice_and_one_email_each_with_only_their_own_changes(db_session, monkeypatch, dev_mail):
    ticket = request_ticket(db_session, create_team(db_session, "Desk"))
    start = now() + timedelta(hours=2)
    a = make(db_session, ticket, "full_access", TARGET, start)
    b = make(db_session, ticket, "send_as", TARGET, start)
    c = make(db_session, ticket, "send_as", THIRD, start)

    monkeypatch.setattr(mailbox_changes, "MAX_PER_RUN", 1)
    for _ in range(3):
        run(db_session, a.starts_at + timedelta(minutes=1))

    assert len(mails(db_session, "notice")) == 1
    by_person = {m.to_address: m for m in mails(db_session, MAILBOX_CHANGE)}
    assert sorted(by_person) == sorted([THIRD, TARGET])
    assert "Full access" in by_person[TARGET].body and "send email as" in by_person[TARGET].body
    assert "Full access" not in by_person[THIRD].body and "send email as" in by_person[THIRD].body
    assert "Full access" not in by_person[THIRD].subject and by_person[THIRD].subject != ""


def test_a_change_that_fails_for_good_on_removal_does_not_block_the_other_and_is_not_listed_as_ended(db_session, pair, dev_mail, fake_exchange):
    ticket, full, send_as = pair
    run(db_session, full.starts_at + timedelta(minutes=1))
    before = len(mails(db_session))
    fake_exchange.script("remove", OUTCOME_PERMANENT, error="Access denied")  # the first removal (Full access) fails

    run(db_session, full.ends_at + timedelta(minutes=1))

    full, send_as = reload(db_session, full, send_as)
    assert full.state == "failed" and full.incident_ticket_id is not None and send_as.state == "ended"
    new = mails(db_session)[before:]
    target_mail = next(m for m in new if m.to_address == TARGET)
    assert "can no longer send email as" in target_mail.body and "Full access" not in target_mail.body
    assert full.stopped_notified_at is None and send_as.stopped_notified_at is not None


def test_a_removal_that_fails_for_good_last_still_sends_the_other_ones_emails(db_session, pair, dev_mail, fake_exchange):
    ticket, full, send_as = pair
    run(db_session, full.starts_at + timedelta(minutes=1))
    before = len(mails(db_session))
    # The first removal succeeds; the second fails for good (scripted only once the first has been made).
    original = fake_exchange.remove
    state = {"n": 0}

    def remove(change):
        state["n"] += 1
        if state["n"] == 2:
            fake_exchange.script("remove", OUTCOME_PERMANENT, error="denied")
        return original(change)

    fake_exchange.remove = remove
    run(db_session, full.ends_at + timedelta(minutes=1))

    full, send_as = reload(db_session, full, send_as)
    assert full.state == "ended" and send_as.state == "failed"
    target_mail = next(m for m in mails(db_session)[before:] if m.to_address == TARGET)
    assert "no longer have Full access" in target_mail.body and "send email as" not in target_mail.body


def test_a_change_that_is_quietly_retried_holds_the_emails_until_it_settles(db_session, pair, dev_mail, fake_exchange):
    ticket, full, send_as = pair
    at = full.starts_at + timedelta(minutes=1)
    fake_exchange.script("apply", OUTCOME_RETRYABLE, error="busy")  # Full access is retried
    run(db_session, at)
    assert reload(db_session, full).state == "scheduled" and reload(db_session, send_as).state == "active"
    assert mails(db_session) == []  # nothing is sent while one is waiting for its retry

    run(db_session, at + timedelta(hours=1))

    assert reload(db_session, full).state == "active"
    [to_target] = mails(db_session, MAILBOX_CHANGE)
    assert len(mails(db_session, "notice")) == 1
    assert "Full access" in to_target.body and "send email as" in to_target.body and "Full access" in notes(db_session, ticket, visible=True)[-1].body


def test_stop_on_one_change_only_sends_the_emails_for_that_change_only(db_session, pair, dev_mail):
    ticket, full, send_as = pair
    run(db_session, full.starts_at + timedelta(minutes=1))
    before = len(mails(db_session))
    stop_now(db_session, reload(db_session, send_as), OWNER)
    db_session.commit()

    run(db_session, now() + timedelta(minutes=1))

    new = mails(db_session)[before:]
    target_mail = next(m for m in new if m.to_address == TARGET)
    assert "send email as" in target_mail.body and "Full access" not in target_mail.body
    assert reload(db_session, full).state == "active"


def test_stop_request_now_on_two_active_changes_is_one_batch_with_one_email_per_person(db_session, pair, dev_mail):
    ticket, full, send_as = pair
    run(db_session, full.starts_at + timedelta(minutes=1))
    before = len(mails(db_session))

    assert stop_request_now(db_session, ticket, OWNER) == 2  # no `now` given: both must still get the same moment
    db_session.commit()
    full, send_as = reload(db_session, full, send_as)
    assert full.ends_at == send_as.ends_at

    run(db_session, now() + timedelta(minutes=1))

    new = mails(db_session)[before:]
    assert sorted(m.to_address for m in new) == sorted([OWNER, TARGET])
    assert "Full access" in next(m for m in new if m.to_address == TARGET).body and "send email as" in next(m for m in new if m.to_address == TARGET).body


def test_no_double_send_when_the_job_runs_twice_or_the_last_recording_is_repeated(db_session, pair, dev_mail):
    ticket, full, send_as = pair
    at = full.starts_at + timedelta(minutes=1)
    run(db_session, at)
    sent = len(mails(db_session))
    run(db_session, at)
    assert len(mails(db_session)) == sent

    db_session.expire_all()
    changes = db_session.exec(select(MailboxChange)).all()
    assert mailbox_changes._send_batch(db_session, changes[-1], "start", at) is False  # the rows say everyone was told
    db_session.commit()
    assert len(mails(db_session)) == sent


def test_a_batch_held_over_a_restart_is_sent_by_the_next_change_from_the_rows(db_session, pair, monkeypatch, dev_mail):
    """The first run settles one change and stops (as a crash would); a later run, with nothing in memory, sends for both."""
    ticket, full, send_as = pair
    at = full.starts_at + timedelta(minutes=1)
    monkeypatch.setattr(mailbox_changes, "MAX_PER_RUN", 1)
    run(db_session, at)
    assert mails(db_session) == [] and reload(db_session, full).started_notified_at is None
    run(db_session, at)
    assert len(mails(db_session, "notice")) == 1 and len(mails(db_session, MAILBOX_CHANGE)) == 1


def test_a_single_change_sends_its_emails_as_before(db_session, dev_mail):
    ticket = request_ticket(db_session, create_team(db_session, "Desk"))
    change = make(db_session, ticket, "forwarding", start=now() + timedelta(hours=2))
    run(db_session, change.starts_at + timedelta(minutes=1))
    [to_target] = mails(db_session, MAILBOX_CHANGE)
    assert to_target.body.startswith("Mail sent to ") and ", until " in to_target.body
    assert len(mails(db_session, "notice")) == 1


# ---- Names, not addresses -------------------------------------------------------------------------------------------


def test_a_stored_name_is_used_for_a_person_with_no_account_in_every_email(db_session, dev_mail):
    ticket = request_ticket(db_session, create_team(db_session, "Desk"))
    start = now() + timedelta(hours=2)
    a = make(db_session, ticket, "full_access", "mia@example.com", start, owner_name="Hannah Robinson", target_name="Mia Khatib")
    b = make(db_session, ticket, "send_as", "mia@example.com", start, owner_name="Hannah Robinson", target_name="Mia Khatib")
    run(db_session, a.starts_at + timedelta(minutes=1))
    run(db_session, a.ends_at + timedelta(minutes=1))

    assert len(mails(db_session)) == 4
    texts = [m.body for m in mails(db_session, MAILBOX_CHANGE)] + [m.subject for m in mails(db_session, MAILBOX_CHANGE)] + [m.body for m in notes(db_session, ticket, visible=True)]
    assert len(texts) == 8 or len(texts) > 4
    for text in texts:
        assert "mia@example.com" not in text and OWNER not in text
    assert any("Hannah Robinson" in m.subject for m in mails(db_session, MAILBOX_CHANGE))
    assert any("Mia Khatib" in text for text in texts)
    assert reload(db_session, a).target_name == "Mia Khatib"


def test_an_old_row_without_names_falls_back_to_the_account_name_then_the_address(db_session, dev_mail):
    db_session.add(User(email=TARGET, display_name="Jane Smith", role=UserRole.END_USER))
    db_session.commit()
    ticket = request_ticket(db_session, create_team(db_session, "Desk"))
    change = make(db_session, ticket, "send_as", start=now() + timedelta(hours=2))
    assert change.owner_name is None and change.target_name is None
    run(db_session, change.starts_at + timedelta(minutes=1))
    assert "Jane Smith" in notes(db_session, ticket, visible=True)[-1].body  # the account's name
    [to_target] = mails(db_session, MAILBOX_CHANGE)
    assert OWNER in to_target.subject  # no name anywhere: the address


def test_a_name_that_is_only_the_address_is_not_kept_or_shown_as_a_name(db_session):
    ticket = request_ticket(db_session, create_team(db_session, "Desk"))
    change = make(db_session, ticket, "send_as", start=now() + timedelta(hours=2), owner_name=OWNER, target_name=TARGET)
    assert change.owner_name is None and change.target_name is None
    db_session.add(User(email=OWNER, display_name=OWNER, role=UserRole.END_USER))
    db_session.commit()
    assert mailbox_changes._name(db_session, OWNER) == OWNER


def test_a_sign_in_with_no_name_claim_does_not_overwrite_a_real_name_with_the_address(db_session):
    from app.identity import resolve_sso_user

    user = resolve_sso_user(db_session, "oid-hannah", "hannah@example.com", "Hannah Robinson")
    db_session.commit()
    again = resolve_sso_user(db_session, "oid-hannah", "hannah@example.com", None)  # the token had no `name`
    assert again.id == user.id and again.display_name == "Hannah Robinson"
    new = resolve_sso_user(db_session, "oid-new", "new@example.com", None)
    assert new.display_name == "new@example.com"  # nothing better is known yet; `_name` treats it as no name
