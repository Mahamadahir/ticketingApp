"""An agent's Try again, Done by hand and Cancel change act on every ticked failed change of a request, and the panel names each one (#542)."""

from datetime import timedelta

import pytest
from sqlmodel import select

from app import mailbox_changes
from app.mailbox_changes import MailboxChangeError, create_mailbox_change
from app.mailbox_executor import OUTCOME_PERMANENT
from app.models import MailboxChange, TicketStatus
from app.outbox import MAILBOX_CHANGE
from tests.conftest import create_team
from tests.test_mailbox_batches import THIRD, make  # noqa: F401
from tests.test_mailbox_changes import (  # noqa: F401  (fixtures and helpers)
    OWNER, TARGET, agent_client, events, fake_exchange, mails, notes, now, reload, request_ticket, run, team_with_agent,
)
from tests.test_resolution import dev_mail  # noqa: F401
from datetime import datetime, timezone


@pytest.fixture
def failed_pair(db_session, fake_exchange):
    """Full access and Send As asked together, both failed for good at the start (SR-37 on staging)."""
    team, agent = team_with_agent(db_session)
    ticket = request_ticket(db_session, team)
    start = now() + timedelta(hours=2)
    full, send_as = make(db_session, ticket, "full_access", start=start), make(db_session, ticket, "send_as", start=start)
    fake_exchange.script("apply", OUTCOME_PERMANENT, times=2, error="Access denied")
    run(db_session, start + timedelta(minutes=1))
    full, send_as = reload(db_session, full, send_as)
    assert full.state == "failed" and send_as.state == "failed"
    return team, ticket, full, send_as


def post(client, ticket, action, *changes):
    return client.post(f"/tickets/{ticket.number}/mailbox/{action}", data={"mbx_form": "1", "change_id": [str(c.id) for c in changes]})


def test_the_panel_lists_every_failed_change_with_kind_person_phase_attempts_and_error(client, db_session, failed_pair):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    page = client.get(f"/tickets/{ticket.number}?action=mbx_retry").text
    assert page.count('name="change_id"') == 2
    assert f'value="{full.id}"' in page and f'value="{send_as.id}"' in page
    assert page.index("Full access for") < page.index("Send As for")
    assert page.count("the start failed") == 2 and "1 attempt" in page
    assert full.last_error_category.replace("_", " ") in page


def test_a_request_with_no_failed_change_shows_no_panel(client, db_session, fake_exchange):
    team, agent = team_with_agent(db_session)
    ticket = request_ticket(db_session, team)
    make(db_session, ticket, "full_access", start=now() + timedelta(hours=2))
    agent_client(client, db_session, team)
    page = client.get(f"/tickets/{ticket.number}?action=mbx_retry").text
    assert 'name="change_id"' not in page and "mbx_retry" not in page


def test_try_again_on_both_retries_both_asks_the_job_once_and_sends_one_notice_and_one_email(client, db_session, failed_pair, monkeypatch, dev_mail):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    asked = []
    import app.scheduled_jobs as scheduled_jobs

    real = scheduled_jobs.run_now
    monkeypatch.setattr(scheduled_jobs, "run_now", lambda *a, **k: asked.append(a) or real(*a, **k))
    before = len(mails(db_session))

    assert post(client, ticket, "try-again", full, send_as).status_code == 200

    full, send_as = reload(db_session, full, send_as)
    assert full.state == "scheduled" and send_as.state == "scheduled" and len(asked) == 1
    assert len(events(db_session, ticket, "mailbox_change_try_again")) == 2  # events stay one per change
    run(db_session, full.starts_at + timedelta(minutes=30))
    full, send_as, ticket = reload(db_session, full, send_as, ticket)
    assert full.state == "active" and send_as.state == "active" and ticket.status == TicketStatus.RESOLVED
    assert len(mails(db_session, "notice")) == 1 and len(mails(db_session, MAILBOX_CHANGE)) == 1
    [to_target] = mails(db_session, MAILBOX_CHANGE)
    assert "Full access" in to_target.body and "send email as" in to_target.body


def test_only_the_ticked_change_is_retried_and_the_other_stays_failed_and_listed(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    assert post(client, ticket, "try-again", send_as).status_code == 200
    full, send_as = reload(db_session, full, send_as)
    assert send_as.state == "scheduled" and full.state == "failed"
    run(db_session, full.starts_at + timedelta(minutes=30))
    full, send_as, ticket = reload(db_session, full, send_as, ticket)
    assert send_as.state == "active" and full.state == "failed" and ticket.status != TicketStatus.RESOLVED
    page = client.get(f"/tickets/{ticket.number}?action=mbx_retry").text
    assert page.count('name="change_id"') == 1 and f'value="{full.id}"' in page


def test_the_requester_is_told_what_is_still_with_it_support(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    post(client, ticket, "try-again", send_as)
    run(db_session, full.starts_at + timedelta(minutes=30))
    said = notes(db_session, ticket, visible=True)[-1].body
    assert "send email as you" in said and "Full access for jane@example.com is still with IT Support." in said and "is still with IT Support." in said
    [to_target] = mails(db_session, MAILBOX_CHANGE)
    assert "still with IT Support" not in to_target.body


def test_done_by_hand_on_both_resolves_the_request_with_one_notice_and_one_email(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    assert post(client, ticket, "done-by-hand", full, send_as).status_code == 200
    full, send_as, ticket = reload(db_session, full, send_as, ticket)
    assert full.state == "active" and send_as.state == "active" and ticket.status == TicketStatus.RESOLVED
    assert len(mails(db_session, "notice")) == 1 and len(mails(db_session, MAILBOX_CHANGE)) == 1
    said = notes(db_session, ticket, visible=True)[-1].body
    assert "Full access to your mailbox" in said and "send email as you" in said and "still with IT Support" not in said
    assert len(events(db_session, ticket, "mailbox_change_done_by_hand")) == 2


def test_cancel_on_both_drops_both_resolves_as_cancelled_and_sends_one_notice(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    before = len(mails(db_session))
    assert post(client, ticket, "cancel", full, send_as).status_code == 200
    full, send_as, ticket = reload(db_session, full, send_as, ticket)
    assert full.state == "cancelled" and send_as.state == "cancelled" and ticket.status == TicketStatus.RESOLVED
    assert "cancelled by IT Support" in ticket.resolution_notes
    new = mails(db_session)[before:]
    assert [m.to_address for m in new] == [OWNER]
    assert len(events(db_session, ticket, "mailbox_change_cancelled")) == 2


def test_cancel_on_one_of_two_names_it_and_the_other_carries_on(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    assert post(client, ticket, "cancel", full).status_code == 200
    ticket = reload(db_session, ticket)
    assert ticket.status != TicketStatus.RESOLVED  # Send As is still with an agent


def test_cancel_with_a_failed_removal_ticked_is_refused_naming_it_and_nothing_changes(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    full.applied_at = now()  # as if Full access had been made and its removal then failed
    db_session.add(full)
    db_session.commit()
    agent_client(client, db_session, team)
    before = len(mails(db_session))
    answer = post(client, ticket, "cancel", full, send_as)
    assert answer.status_code == 400 and "Full access for" in answer.text and "cannot be cancelled" in answer.text
    full, send_as = reload(db_session, full, send_as)
    assert full.state == "failed" and send_as.state == "failed" and len(mails(db_session)) == before


def test_try_again_with_an_ended_window_ticked_is_refused_and_the_other_is_not_retried_either(client, db_session, failed_pair, dev_mail):
    team, ticket, full, send_as = failed_pair
    send_as.ends_at = now() - timedelta(minutes=1)
    db_session.add(send_as)
    db_session.commit()
    agent_client(client, db_session, team)
    answer = post(client, ticket, "try-again", full, send_as)
    assert answer.status_code == 400 and "Send As for" in answer.text and "end time" in answer.text
    full, send_as = reload(db_session, full, send_as)
    assert full.state == "failed" and send_as.state == "failed"
    assert not events(db_session, ticket, "mailbox_change_try_again")


def test_nothing_ticked_is_refused(client, db_session, failed_pair):
    team, ticket, full, send_as = failed_pair
    agent_client(client, db_session, team)
    for action in ("try-again", "done-by-hand", "cancel"):
        answer = client.post(f"/tickets/{ticket.number}/mailbox/{action}")
        assert answer.status_code == 400 and "Tick at least one" in answer.text
    assert [c.state for c in reload(db_session, full, send_as)] == ["failed", "failed"]


def test_a_change_that_is_not_failed_cannot_be_ticked(client, db_session, failed_pair):
    team, ticket, full, send_as = failed_pair
    other = make(db_session, request_ticket(db_session, team), "send_as", start=now() + timedelta(hours=2))
    agent_client(client, db_session, team)
    assert post(client, ticket, "done-by-hand", other).status_code == 400
    assert reload(db_session, other).state == "scheduled"


def test_a_refused_action_keeps_the_ticks_the_agent_left(client, db_session, failed_pair):
    team, ticket, full, send_as = failed_pair
    send_as.ends_at = now() - timedelta(minutes=1)  # its start can no longer be retried
    db_session.add(send_as)
    db_session.commit()
    agent_client(client, db_session, team)
    answer = post(client, ticket, "try-again", send_as)  # only Send As ticked: refused
    assert answer.status_code == 400
    assert f'value="{send_as.id}" checked' in answer.text and f'value="{full.id}" checked' not in answer.text


def test_the_cancel_card_ticks_only_the_failed_starts_by_default(client, db_session, failed_pair):
    team, ticket, full, send_as = failed_pair
    full.applied_at = now()  # its removal failed, not its start
    db_session.add(full)
    db_session.commit()
    agent_client(client, db_session, team)
    page = client.get(f"/tickets/{ticket.number}?action=mbx_cancel").text
    assert f'value="{send_as.id}" checked' in page and f'value="{full.id}" checked' not in page
