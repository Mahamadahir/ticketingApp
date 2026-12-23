"""#415: an agent forwards an email with `Resolved - Email Forwarding` on the first line and the app logs a finished job: a ticket for
the original sender, triaged into the category, assigned to the agent and Resolved with the notes, no email at all. Driven through the
real ingest path (`process_message`) with the simulated Graph mail of test_inbound_mail; the directory is the local stand-in."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select

from app import forwards, logged_resolved
from app.auto_close_chase import close_resolved_tickets
from app.closing import close_ticket
from app.config import settings
from app.inbound import REPLY_ADDED, TICKET_CREATED, process_message
from app.merging import merge_tickets
from app.models import (
    Category, LinkedIdentity, NeverFollowAddress, Notification, OutboundEmail, Ticket, TicketEvent, TicketFollower, ThanksRule, TicketStatus, TicketType, TreatAsEmptyRule,
    User, UserRole,
)
from app.notifications import AGENT_EMAILED, TICKET_CLOSED, TICKET_RESOLVED
from app.reactions import Reactor, record_reaction
from app.reopening import reopen_ticket
from app.reports import REPORTS
from app.report_kit import parse_filters
from app.resolution import resolve_ticket
from app.settings_store import (
    FORWARD_RESOLVED_ENABLED, FORWARD_RESOLVED_IMPACT, FORWARD_RESOLVED_NOTE, FORWARD_RESOLVED_TRAINING_WORDS, FORWARD_RESOLVED_TYPE,
    FORWARD_RESOLVED_WORDS,
    MSP_ADDRESS, set_setting,
)
from app.sla import Level
from app.splitting import apply_requester_reply, split_ticket
from app.ticket_service import set_status
from app.triage import triage_ticket
from app.visibility import access_context
from tests.conftest import add_membership, create_category, create_team
from tests.test_inbound_mail import MAILBOX, FakeGraph, events_of, messages_of, mail, open_ticket
from tests.test_outbound_mail import dev_mail  # noqa: F401  (a fixture)

INTERNAL = [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}]
AGENT = "jane@corp.example"
SIGNATURE = "\n\nKind regards\nJane Agent\nIT Support"


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    monkeypatch.setattr(settings, "graph_shared_mailbox", MAILBOX)


def block(sent="Wednesday, 2 December 2026 09:15", sender="Sam Outside <sam@outside.example>"):
    return (
        "________________________________\n"
        f"From: {sender}\n"
        f"Sent: {sent}\n"
        "To: Jane Agent <jane@corp.example>\n"
        "Subject: Printer jam\n\n"
        "Could you set up forwarding for me please."
    )


@pytest.fixture
def world(db_session):
    """A Desk team, categories Email > Email Forwarding and Hardware, an agent (member of Desk) and an ordinary internal user."""
    desk = create_team(db_session, "Desk")
    email = create_category(db_session, desk, "Email")
    forwarding = create_category(db_session, None, "Email Forwarding", parent=email)
    hardware = create_category(db_session, desk, "Hardware")
    agent = User(email=AGENT, display_name="Jane Agent", role=UserRole.AGENT, time_zone="Asia/Tokyo")
    other = User(email="olly@corp.example", display_name="Olly Ordinary", role=UserRole.END_USER)
    db_session.add(agent)
    db_session.add(other)
    db_session.add(TreatAsEmptyRule(match_type="equals", pattern="IT Support", created_by="admin@corp.example"))
    db_session.commit()
    add_membership(db_session, agent.id, desk.id)
    return type("World", (), {"desk": desk, "email": email, "forwarding": forwarding, "hardware": hardware, "agent": agent, "other": other})


def log(db_session, above, *, sender=AGENT, body_block=None, headers=INTERNAL, message_id="f1", subject="FW: Printer jam", outcome=TICKET_CREATED):
    graph = FakeGraph()
    graph.add(message_id, sender=sender, subject=subject, body=f"{above}\n\n{body_block or block()}", internetMessageHeaders=headers)
    result = process_message(db_session, message_id, graph)
    db_session.commit()
    assert result.outcome == outcome
    return result.ticket


def refreshed(db_session, ticket):
    db_session.expire_all()
    return db_session.get(Ticket, ticket.id)


def sent_mail(db_session):
    db_session.expire_all()
    return db_session.exec(select(OutboundEmail)).all()


def event_text(db_session, ticket):
    [event] = events_of(db_session, ticket, forwards.EVENT_MAIL_FORWARDED)
    return event.detail


def followers(db_session, ticket):
    db_session.expire_all()
    return sorted(f.email for f in db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).all())


def event_actor_email(db_session, ticket, kind):
    return [e.actor_email for e in events_of(db_session, ticket, kind)]


# ---- The matched case ------------------------------------------------------------------------------------------


def test_a_resolved_forward_is_triaged_assigned_and_resolved_with_the_notes_and_nobody_is_emailed(db_session, world, dev_mail):
    ticket = log(
        db_session,
        "Resolved - Email Forwarding\nSet up forwarding to j.smith@outlook.com,\nremoved after 30 days as agreed." + SIGNATURE,
    )
    ticket = refreshed(db_session, ticket)
    assert ticket.requester_email == "sam@outside.example"
    assert followers(db_session, ticket) == [AGENT]
    assert ticket.category_id == world.forwarding.id and ticket.team_id == world.desk.id and ticket.triaged_at is not None
    assert ticket.assigned_agent_id == world.agent.id and ticket.triaged_by_id == world.agent.id
    assert ticket.status == TicketStatus.RESOLVED and ticket.resolved_by_id == world.agent.id
    assert ticket.resolution_notes == "Set up forwarding to j.smith@outlook.com,\nremoved after 30 days as agreed."
    assert (ticket.type.value, ticket.impact, ticket.urgency) == ("incident", "low", "low")
    assert sent_mail(db_session) == []  # no acknowledgement, no resolution email, no follower relay
    assert event_text(db_session, ticket).startswith(
        "Logged by Jane Agent by forwarding the original email; already resolved (category Email > Email Forwarding)"
    )
    [message] = messages_of(db_session, ticket)
    assert "Could you set up forwarding" in message.body  # the original email is the opening message


def test_the_category_may_be_on_the_second_line(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved\nEmail Forwarding\nDone on the server." + SIGNATURE))
    assert ticket.category_id == world.forwarding.id and ticket.status == TicketStatus.RESOLVED
    assert ticket.resolution_notes == "Done on the server."


@pytest.mark.parametrize("line", ["Resolved: Email Forwarding", "resolved – email forwarding", "DONE email forwarding", "Fixed-Email Forwarding"])
def test_the_separator_and_the_case_do_not_matter(db_session, world, line):
    assert refreshed(db_session, log(db_session, line)).category_id == world.forwarding.id


def test_no_notes_uses_the_default_note(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding" + SIGNATURE))
    assert ticket.resolution_notes == "Resolved by Jane Agent on request; logged by forwarding the original email."
    assert "default note" in event_text(db_session, ticket)
    set_setting(db_session, FORWARD_RESOLVED_NOTE, "Done by {agent}.")
    db_session.commit()
    assert refreshed(db_session, log(db_session, "Resolved - Email Forwarding", message_id="f2")).resolution_notes == "Done by Jane Agent."


def test_the_longest_whole_word_match_wins_and_the_main_category_can_match_alone(db_session, world):
    assert refreshed(db_session, log(db_session, "Resolved email forwarding")).category_id == world.forwarding.id  # not Email
    assert refreshed(db_session, log(db_session, "Resolved - Email", message_id="f2")).category_id == world.email.id
    assert refreshed(db_session, log(db_session, "Resolved - hardware please", message_id="f3")).category_id == world.hardware.id


def test_the_full_path_picks_between_two_categories_with_the_same_name(db_session, world):
    mail_main = create_category(db_session, world.desk, "Mail")
    other = create_category(db_session, None, "Email Forwarding", parent=mail_main)
    for number, (line, wanted) in enumerate(
        [("Resolved - Email/Email Forwarding", world.forwarding), ("Resolved - Mail > Email Forwarding", other),
         ("Resolved: Email > Email Forwarding", world.forwarding), ("Resolved - Mail / Email Forwarding", other)]
    ):
        assert refreshed(db_session, log(db_session, line, message_id=f"p{number}")).category_id == wanted.id


def test_the_bare_name_of_two_categories_is_no_match_and_the_event_lists_the_candidates(db_session, world):
    mail_main = create_category(db_session, world.desk, "Mail")
    create_category(db_session, None, "Email Forwarding", parent=mail_main)
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDid it."))
    assert ticket.triaged_at is None and ticket.status == TicketStatus.NEW
    text = event_text(db_session, ticket)
    assert 'no category matched "Email Forwarding"' in text
    assert "Email > Email Forwarding" in text and "Mail > Email Forwarding" in text


def test_other_may_be_matched_like_any_category(db_session, world):
    other = db_session.exec(select(Category).where(Category.is_other.is_(True))).first()
    if other is None:
        other = Category(name="Other", team_id=world.desk.id, is_other=True)
        db_session.add(other)
        db_session.commit()
    ticket = refreshed(db_session, log(db_session, "Resolved - Other\nOdd job."))
    assert ticket.category_id == other.id and ticket.needs_category_review and ticket.status == TicketStatus.RESOLVED


def test_an_inactive_category_is_not_matched(db_session, world):
    world.hardware.is_active = False
    db_session.add(world.hardware)
    db_session.commit()
    assert refreshed(db_session, log(db_session, "Resolved - Hardware")).triaged_at is None


@pytest.mark.parametrize("line", ["Resolvedness - Email Forwarding", "Unresolved - Email Forwarding", "Resolve - Email Forwarding", "Please resolve Email Forwarding"])
def test_only_a_whole_trigger_word_at_the_start_counts(db_session, world, line):
    ticket = refreshed(db_session, log(db_session, line))
    assert ticket.requester_email == AGENT and followers(db_session, ticket) == ["sam@outside.example"]  # today's forward rules
    assert ticket.status == TicketStatus.NEW and not events_of(db_session, ticket, "triaged")


def test_a_category_name_inside_another_word_does_not_match(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Hardwarehouse"))
    assert ticket.triaged_at is None
    assert 'no category matched "Hardwarehouse"' in event_text(db_session, ticket)


def test_a_category_in_the_original_email_is_never_searched(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - printer", body_block=block().replace("forwarding", "Hardware")))
    assert ticket.triaged_at is None


# ---- No category matched --------------------------------------------------------------------------------------------


def test_no_match_leaves_the_ticket_untriaged_assigned_to_the_agent_with_the_notes_in_the_event_and_no_acknowledgement(db_session, world, dev_mail):
    ticket = refreshed(db_session, log(db_session, "Resolved - Emial Forwarding\nSet up the forward." + SIGNATURE))
    assert ticket.requester_email == "sam@outside.example" and followers(db_session, ticket) == [AGENT]
    assert ticket.triaged_at is None and ticket.status == TicketStatus.NEW and ticket.category_id is None
    assert ticket.assigned_agent_id == world.agent.id
    assert ticket.resolved_at is None and ticket.resolution_notes is None
    text = event_text(db_session, ticket)
    assert text.startswith('Marked resolved by Jane Agent, but no category matched "Emial Forwarding"')
    assert "Notes written: Set up the forward." in text
    assert sent_mail(db_session) == []


def test_nothing_after_the_trigger_word_is_no_match(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved"))
    assert ticket.triaged_at is None and ticket.assigned_agent_id == world.agent.id
    assert "no category was written" in event_text(db_session, ticket)


def test_a_category_with_no_team_is_not_a_failure_of_the_mail(db_session, world):
    orphan = create_category(db_session, None, "Orphan")
    ticket = refreshed(db_session, log(db_session, "Resolved - Orphan\nTried."))
    assert ticket.triaged_at is None and ticket.assigned_agent_id == world.agent.id and ticket.is_backdated is False
    assert "could not be triaged into Orphan" in event_text(db_session, ticket)
    assert orphan.id


# ---- Who it applies to ------------------------------------------------------------------------------------------------


def test_a_non_agent_internal_forwarder_gets_todays_behaviour(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding", sender="olly@corp.example"))
    assert ticket.requester_email == "olly@corp.example" and followers(db_session, ticket) == ["sam@outside.example"]
    assert ticket.status == TicketStatus.NEW and ticket.assigned_agent_id is None


def test_an_inactive_agent_and_a_break_glass_account_do_not_count(db_session, world):
    world.agent.is_break_glass = True
    db_session.add(world.agent)
    db_session.commit()
    assert refreshed(db_session, log(db_session, "Resolved - Email Forwarding")).status == TicketStatus.NEW


def test_a_super_admin_counts_as_an_agent(db_session, world):
    world.agent.role = UserRole.SUPER_ADMIN
    db_session.add(world.agent)
    db_session.commit()
    assert refreshed(db_session, log(db_session, "Resolved - Email Forwarding")).status == TicketStatus.RESOLVED


def test_an_unauthenticated_agent_forward_gets_todays_behaviour(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding", headers=[]))
    assert ticket.requester_email == AGENT and ticket.status == TicketStatus.NEW
    assert "not authenticated" in event_text(db_session, ticket)


def test_an_agent_not_in_the_category_team_still_gets_it_triaged_and_assigned(db_session, world):
    net = create_team(db_session, "Net")
    create_category(db_session, net, "Network")
    ticket = refreshed(db_session, log(db_session, "Resolved - Network"))
    assert ticket.team_id == net.id and ticket.assigned_agent_id == world.agent.id and ticket.status == TicketStatus.RESOLVED


@pytest.mark.parametrize("original", [MAILBOX, "msp@supplier.example", "list@corp.example", "Nobody"])
def test_an_original_sender_that_cannot_be_used_gets_todays_behaviour_and_no_resolving(db_session, world, original):
    set_setting(db_session, MSP_ADDRESS, "msp@supplier.example")
    db_session.add(NeverFollowAddress(email="list@corp.example", added_by="admin@corp.example"))
    db_session.commit()
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding", body_block=block(sender=original if original == "Nobody" else f"X <{original}>")))
    assert ticket.requester_email == AGENT and ticket.status == TicketStatus.NEW and ticket.triaged_at is None
    assert "could not be read" in event_text(db_session, ticket)


def test_a_mail_that_is_not_a_forward_is_unchanged(db_session, world):
    graph = FakeGraph()
    graph.add("n1", sender=AGENT, subject="Printer jam", body="Resolved - Email Forwarding", internetMessageHeaders=INTERNAL)
    ticket = refreshed(db_session, process_message(db_session, "n1", graph).ticket)
    assert ticket.requester_email == AGENT and ticket.status == TicketStatus.NEW


# ---- SLA -----------------------------------------------------------------------------------------------------------------


def recent_block(delta=timedelta(hours=1)):
    """A forwarded block whose Sent line is `delta` ago in the agent's own zone (Asia/Tokyo, UTC+9, no daylight saving)."""
    sent = (datetime.now(timezone.utc) - delta).replace(second=0, microsecond=0)
    local = sent + timedelta(hours=9)
    return block(sent=local.strftime("%A, %d %B %Y %H:%M")), sent


def test_the_clock_starts_at_the_sent_time_converted_from_the_agents_zone_and_the_ticket_counts_in_the_sla_report(db_session, world):
    forwarded, sent = recent_block(timedelta(minutes=20))
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone.", body_block=forwarded))
    assert ticket.sla_starts_at.replace(tzinfo=timezone.utc) == sent and ticket.reported_at.replace(tzinfo=timezone.utc) == sent
    assert ticket.is_backdated is False
    assert ticket.first_response_due_at is not None and ticket.resolution_due_at is not None
    assert ticket.first_response_due_at.replace(tzinfo=timezone.utc) > sent
    assert ticket.resolved_at is not None and ticket.resolved_at.replace(tzinfo=timezone.utc) > sent  # the time the forward arrived
    assert "SLA clock started" in event_text(db_session, ticket)
    admin = User(email="admin@corp.example", display_name="Admin", role=UserRole.SUPER_ADMIN, time_zone="UTC")
    db_session.add(admin)
    db_session.commit()
    now = datetime.now(timezone.utc) + timedelta(minutes=5)
    day = now.strftime("%Y-%m-%d")
    filters = parse_filters(db_session, admin, {"from": day, "to": day}, now=now, uses_range=True)
    report = REPORTS["sla"].build(db_session, admin, access_context(db_session, admin), filters, now)
    row = {tuple(r[:2]): r[2:] for r in report.rows}[("All", "All")]
    assert row[0] + row[1] == 1 and row[1] == 0  # first response: counted, not breached
    assert dict(report.notes)["Left out: backdated tickets"] == "0"


def test_a_forward_that_arrives_after_the_first_response_deadline_is_not_a_first_response_breach(db_session, world):
    forwarded, sent = recent_block(timedelta(days=3))
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding", body_block=forwarded))
    due = ticket.first_response_due_at
    assert due is not None and ticket.first_responded_at is not None
    assert ticket.first_responded_at <= due


@pytest.mark.parametrize("delta", [timedelta(days=31), timedelta(days=-1)])
def test_a_sent_time_outside_the_window_flags_the_ticket_backdated(db_session, world, delta):
    forwarded, _ = recent_block(delta)
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding", body_block=forwarded))
    assert ticket.is_backdated and ticket.first_response_due_at is None and ticket.status == TicketStatus.RESOLVED
    assert "counts in volume but not in SLA figures" in event_text(db_session, ticket)


def test_an_unreadable_sent_line_flags_the_ticket_backdated(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding", body_block=block(sent="sometime last week")))
    assert ticket.is_backdated and ticket.status == TicketStatus.RESOLVED
    assert "Sent line" in event_text(db_session, ticket)


def test_a_reply_from_the_requester_reopens_the_resolved_ticket(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone."))
    graph = FakeGraph()
    graph.add("r1", sender="sam@outside.example", subject=f"Re: [{ticket.reference}] Printer jam", body="It has stopped again")
    result = process_message(db_session, "r1", graph)
    db_session.commit()
    ticket = refreshed(db_session, ticket)
    assert result.outcome == REPLY_ADDED and ticket.status == TicketStatus.IN_PROGRESS and ticket.reopen_count == 1  # assigned, so it goes back to In progress


# ---- Settings ----------------------------------------------------------------------------------------------------------


def test_the_trigger_words_the_type_and_the_impact_are_settings(db_session, world):
    set_setting(db_session, FORWARD_RESOLVED_WORDS, "wrapped up, closed off")
    set_setting(db_session, FORWARD_RESOLVED_TYPE, "problem")
    set_setting(db_session, FORWARD_RESOLVED_IMPACT, "high")
    db_session.commit()
    assert refreshed(db_session, log(db_session, "Resolved - Email Forwarding")).status == TicketStatus.NEW  # no longer a trigger
    ticket = refreshed(db_session, log(db_session, "Wrapped up: Email Forwarding", message_id="f2"))
    assert ticket.status == TicketStatus.RESOLVED and ticket.type.value == "problem" and ticket.impact == "high"
    assert refreshed(db_session, log(db_session, "closed off Email Forwarding", message_id="f3")).status == TicketStatus.RESOLVED


def test_the_switch_off_gives_todays_behaviour(db_session, world):
    set_setting(db_session, FORWARD_RESOLVED_ENABLED, "off")
    db_session.commit()
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding"))
    assert ticket.requester_email == AGENT and ticket.status == TicketStatus.NEW and followers(db_session, ticket) == ["sam@outside.example"]


def test_the_same_email_forwarded_twice_with_resolved_makes_two_tickets(db_session, world):
    first = log(db_session, "Resolved - Email Forwarding\nDone.", message_id="f1")
    second = log(db_session, "Resolved - Email Forwarding\nDone.", message_id="f2")
    assert first.id != second.id
    assert all(refreshed(db_session, t).status == TicketStatus.RESOLVED for t in (first, second))
    assert len(db_session.exec(select(Ticket)).all()) == 2


def test_the_stored_fingerprint_is_kept_and_the_forward_is_never_relayed(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding"))
    assert ticket.forward_fingerprint
    assert events_of(db_session, ticket, "message_relayed") == []


def test_admin_setting_values_are_checked(client, db_session):
    from app.routers.admin import _clean_setting_value
    from app.settings_store import REGISTRY

    clean = lambda key, value: _clean_setting_value(db_session, REGISTRY[key], value)  # noqa: E731
    assert clean(FORWARD_RESOLVED_WORDS, " Done ,  Wrapped   up,done") == "done, wrapped up"
    assert clean(FORWARD_RESOLVED_TYPE, "problem") == "problem"
    for key, bad in ((FORWARD_RESOLVED_TYPE, "major_incident"), (FORWARD_RESOLVED_IMPACT, "huge"), (FORWARD_RESOLVED_NOTE, "")):
        with pytest.raises(ValueError):
            clean(key, bad)
    assert logged_resolved.trigger_words(db_session) == ["resolved", "done", "sorted", "fixed", "completed"]


# ---- Review follow-ups -------------------------------------------------------------------------------------------------


def test_words_after_the_category_on_the_same_line_are_kept_as_notes(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Done - Hardware: swapped the keyboard for a new one\nIt was sticking." + SIGNATURE))
    assert ticket.category_id == world.hardware.id
    assert ticket.resolution_notes == "swapped the keyboard for a new one\nIt was sticking."


def test_a_category_named_in_the_middle_of_a_sentence_leaves_the_sentence_whole(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Fixed\nThe new hardware was installed"))
    assert ticket.category_id == world.hardware.id and ticket.resolution_notes == "The new hardware was installed"


def test_the_start_of_the_clock_is_an_event_and_lines_treated_as_empty_are_still_said(db_session, world):
    forwarded, sent = recent_block(timedelta(minutes=30))
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone." + SIGNATURE, body_block=forwarded))
    [started] = events_of(db_session, ticket, "sla_start_changed")
    assert started.actor_email == AGENT and started.to_value == f"{sent:%Y-%m-%d %H:%M} UTC"
    assert "lines treated as empty" in event_text(db_session, ticket)


def test_a_matched_ticket_is_not_announced_in_teams_but_one_that_fell_back_is(db_session, world, monkeypatch):
    from app.models import TeamsPost

    monkeypatch.setattr(settings, "teams_new_ticket_enabled", True)
    create_category(db_session, None, "Orphan")
    log(db_session, "Resolved - Email Forwarding\nDone.", message_id="ok")
    db_session.expire_all()
    assert db_session.exec(select(TeamsPost)).all() == []
    refreshed(db_session, log(db_session, "Resolved - Orphan\nTried.", message_id="fallback"))
    assert len(db_session.exec(select(TeamsPost)).all()) == 1  # the untriaged one is announced, once


def test_a_ticket_with_no_category_match_is_announced_once(db_session, world, monkeypatch):
    from app.models import TeamsPost

    monkeypatch.setattr(settings, "teams_new_ticket_enabled", True)
    log(db_session, "Resolved - Nonsense")
    db_session.expire_all()
    assert len(db_session.exec(select(TeamsPost)).all()) == 1


# ---- A Training line ticks "Training would help" (#491) -------------------------------------------------------------------


def test_a_training_line_ticks_the_flag_for_the_agent_and_is_left_out_of_the_notes(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nSet up the forward.\nTraining\nDone on the server." + SIGNATURE))
    assert ticket.status == TicketStatus.RESOLVED
    assert ticket.training_would_help is True
    assert ticket.training_marked_by_id == world.agent.id and ticket.training_marked_at is not None
    assert ticket.resolution_notes == "Set up the forward.\nDone on the server."
    assert "Training would help was ticked" in event_text(db_session, ticket)


def test_a_training_line_with_nothing_else_leaves_the_default_note(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nTraining" + SIGNATURE))
    assert ticket.training_would_help is True
    assert ticket.resolution_notes.startswith("Resolved by Jane Agent")


def test_training_inside_a_sentence_does_not_tick(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nNo training needed, the user knew how.\nTraining is not needed." + SIGNATURE))
    assert ticket.status == TicketStatus.RESOLVED and ticket.training_would_help is False
    assert "No training needed" in ticket.resolution_notes and "Training is not needed." in ticket.resolution_notes


@pytest.mark.parametrize("line", ["training", "TRAINING.", "  Training!  ", "- Training"])
def test_the_training_line_ignores_case_and_punctuation(db_session, world, line):
    ticket = refreshed(db_session, log(db_session, f"Resolved - Email Forwarding\nDone.\n{line}" + SIGNATURE))
    assert ticket.training_would_help is True and ticket.resolution_notes == "Done."


def test_the_first_line_is_never_read_for_training(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding: Training\nDone." + SIGNATURE))
    assert ticket.status == TicketStatus.RESOLVED and ticket.training_would_help is False
    assert ticket.resolution_notes == "Training\nDone."  # words after the category on the first line are notes, never the tick


def test_no_category_match_does_not_tick_and_the_event_says_so(db_session, world):
    ticket = refreshed(db_session, log(db_session, "Resolved - Emial Forwarding\nSet up the forward.\nTraining" + SIGNATURE))
    assert ticket.status == TicketStatus.NEW and ticket.training_would_help is False and ticket.training_marked_by_id is None
    text = event_text(db_session, ticket)
    assert "Notes written: Set up the forward." in text and "Training would help was not ticked" in text


def test_the_setting_changes_the_word(db_session, world):
    set_setting(db_session, FORWARD_RESOLVED_TRAINING_WORDS, "Upskill, coaching")
    db_session.commit()
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone.\nTraining", message_id="f2"))
    assert ticket.training_would_help is False and ticket.resolution_notes == "Done.\nTraining"
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone.\nCoaching.", message_id="f3"))
    assert ticket.training_would_help is True and ticket.resolution_notes == "Done."


def test_a_blank_setting_ticks_nothing(db_session, world):
    set_setting(db_session, FORWARD_RESOLVED_TRAINING_WORDS, "")
    db_session.commit()
    ticket = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone.\nTraining"))
    assert ticket.training_would_help is False and ticket.resolution_notes == "Done.\nTraining"


# ---- The requester and followers are not told it was resolved or closed (#418) ------------------------------------------

SAM, FRED = "sam@outside.example", "fred@outside.example"


@pytest.fixture
def people(db_session, world):
    """Accounts for the original sender and for a follower (copied on the forward), so both have a bell."""
    made = [User(email=email, display_name=email.split("@")[0].title(), role=UserRole.END_USER) for email in (SAM, FRED)]
    db_session.add_all(made)
    db_session.commit()
    return made


def log_quiet(db_session, above="Resolved - Email Forwarding\nDone."):
    graph = FakeGraph()
    graph.add("f1", sender=AGENT, subject="FW: Printer jam", body=f"{above}\n\n{block()}", internetMessageHeaders=INTERNAL,
              ccRecipients=[{"emailAddress": {"address": FRED}}])
    result = process_message(db_session, "f1", graph)
    db_session.commit()
    ticket = refreshed(db_session, result.ticket)
    assert FRED in followers(db_session, ticket)
    return ticket


def told(db_session, people):
    """(address, kind) of every bell or Teams row written for the requester or the follower."""
    by_id = {person.id: person.email for person in people}
    rows = db_session.exec(select(Notification).where(Notification.user_id.in_(by_id)).order_by(Notification.id)).all()
    return sorted((by_id[row.user_id], row.kind) for row in rows)


def both(kind):
    return [(FRED, kind), (SAM, kind)]


def auto_close(db_session, ticket):
    assert ticket.id in close_resolved_tickets(db_session, datetime.now(timezone.utc) + timedelta(days=60))
    db_session.commit()


def close_by_hand(db_session, ticket):
    set_status(db_session, ticket, TicketStatus.CLOSED, AGENT)
    db_session.commit()


def resolve_again(db_session, world, ticket, **options):
    resolve_ticket(db_session, ticket, world.agent, "Fixed again.", **options)
    db_session.commit()


def reply(db_session, ticket, sender=SAM, body="It has stopped again", message_id="r1"):
    graph = FakeGraph()
    graph.add(message_id, sender=sender, subject=f"Re: [{ticket.reference}] Printer jam", body=body)
    assert process_message(db_session, message_id, graph).outcome == REPLY_ADDED
    db_session.commit()
    return refreshed(db_session, ticket)


@pytest.mark.parametrize("close", [auto_close, close_by_hand])
def test_a_logged_job_tells_the_requester_and_followers_nothing_when_resolved_or_closed(db_session, world, people, close):
    ticket = log_quiet(db_session)
    assert ticket.status == TicketStatus.RESOLVED and told(db_session, people) == []
    close(db_session, ticket)
    assert refreshed(db_session, ticket).status == TicketStatus.CLOSED
    assert told(db_session, people) == []  # no row at all, so nothing for Teams either
    assert sent_mail(db_session) == []


@pytest.mark.parametrize("who", [SAM, FRED])
def test_after_a_reply_that_reopens_it_the_next_resolve_and_close_tell_them(db_session, world, people, who):
    ticket = reply(db_session, log_quiet(db_session), sender=who)
    assert ticket.status == TicketStatus.IN_PROGRESS
    resolve_again(db_session, world, ticket, send_email=False)
    assert told(db_session, people) == both(TICKET_RESOLVED)
    close_by_hand(db_session, ticket)
    assert told(db_session, people) == sorted(both(TICKET_RESOLVED) + both(TICKET_CLOSED))


@pytest.mark.parametrize("who", [SAM, FRED, "sam.home@example.org"])
def test_after_their_own_reopen_the_next_resolve_tells_them(db_session, world, people, who):
    db_session.add(LinkedIdentity(main_user_id=people[0].id, email="sam.home@example.org", method="admin", status="active"))
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, who, "Not fixed")
    db_session.commit()
    resolve_again(db_session, world, ticket, send_email=False)
    assert told(db_session, people) == both(TICKET_RESOLVED)


def test_an_agent_reopening_it_is_not_the_requester_engaging(db_session, world, people, dev_mail):
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, AGENT, "Wrong category")
    db_session.commit()
    resolve_again(db_session, world, ticket)  # with the resolution email this time
    assert told(db_session, people) == both(AGENT_EMAILED)  # not "was resolved", but the email that did go is not left unsaid
    close_by_hand(db_session, ticket)
    assert told(db_session, people) == both(AGENT_EMAILED)


def test_closing_with_an_email_after_an_agents_reopen_says_only_that_they_were_emailed(db_session, world, people, dev_mail):
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, AGENT, "Wrong category")
    close_ticket(db_session, ticket, world.agent, "Not needed.")
    db_session.commit()
    assert told(db_session, people) == both(AGENT_EMAILED)


def test_a_reply_while_it_is_open_again_counts(db_session, world, people):
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, AGENT, "Wrong category")
    db_session.commit()
    ticket = reply(db_session, ticket)
    resolve_again(db_session, world, ticket, send_email=False)
    assert told(db_session, people) == both(TICKET_RESOLVED)


def test_a_thank_you_that_leaves_it_resolved_does_not_count(db_session, world, people):
    db_session.add(ThanksRule(match_type="equals", pattern="thanks", max_length=50, created_by="system"))
    ticket = reply(db_session, log_quiet(db_session), body="Thanks")
    assert ticket.status == TicketStatus.RESOLVED
    auto_close(db_session, ticket)
    assert told(db_session, people) == []


def test_a_reaction_does_not_count(db_session, world, people):
    ticket = log_quiet(db_session)
    record_reaction(
        db_session, ticket, channel="email", message_kind="resolution", message_ref="m-1", raw_type="like",
        reactor=Reactor(ref=SAM, user=people[0], address=SAM),
    )
    db_session.commit()
    auto_close(db_session, ticket)
    assert told(db_session, people) == []


def test_a_forward_with_no_category_match_notifies_as_usual(db_session, world, people):
    ticket = log_quiet(db_session, "Resolved - Nothing Like This\nDone.")
    assert ticket.status == TicketStatus.NEW and not ticket.quiet_for_requester
    triage_ticket(db_session, ticket, world.agent, ticket_type=TicketType.INCIDENT, category=world.hardware, impact=Level.LOW, urgency=Level.LOW)
    resolve_again(db_session, world, ticket, send_email=False)
    assert told(db_session, people) == both(TICKET_RESOLVED)
    auto_close(db_session, ticket)
    assert told(db_session, people) == sorted(both(TICKET_RESOLVED) + both(TICKET_CLOSED))


def test_a_logged_job_that_could_not_be_resolved_is_a_normal_ticket(db_session, world, people, monkeypatch):
    from app import resolution

    def refuse(*args, **kwargs):
        raise resolution.ResolveError("no")

    monkeypatch.setattr(resolution, "resolve_ticket", refuse)
    ticket = log_quiet(db_session)
    assert ticket.status != TicketStatus.RESOLVED and not ticket.quiet_for_requester


def reopened_by_agent(db_session):
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, AGENT, "Wrong category")
    db_session.commit()
    return ticket


def merge_into(db_session, world, survivor, source):
    admin = User(email="root@corp.example", display_name="Root", role=UserRole.SUPER_ADMIN)
    db_session.add(admin)
    db_session.commit()
    merge_tickets(db_session, admin, access_context(db_session, admin), survivor.number, [source.number])
    db_session.commit()


def test_merging_someones_own_ticket_into_a_logged_job_ends_the_quiet(db_session, world, people):
    ticket = reopened_by_agent(db_session)
    theirs = open_ticket(db_session, requester_email=FRED, team_id=world.desk.id)
    merge_into(db_session, world, ticket, theirs)
    ticket = refreshed(db_session, ticket)
    resolve_again(db_session, world, ticket, send_email=False)
    assert [row for row in told(db_session, people) if row[1] == TICKET_RESOLVED] == both(TICKET_RESOLVED)


def test_merging_one_logged_job_into_another_leaves_it_quiet(db_session, world, people):
    ticket = reopened_by_agent(db_session)
    second = refreshed(db_session, log(db_session, "Resolved - Email Forwarding\nDone.", message_id="f2"))
    reopen_ticket(db_session, second, AGENT, "Wrong category")
    db_session.commit()
    merge_into(db_session, world, ticket, second)
    assert refreshed(db_session, ticket).quiet_for_requester


def split_in_two(db_session, world, ticket):
    parts = split_ticket(db_session, ticket, world.agent, [("Printer", ""), ("Laptop", "")])
    db_session.commit()
    return parts


def part_of(db_session, world, part):
    triage_ticket(db_session, part, world.agent, ticket_type=TicketType.INCIDENT, category=world.hardware, impact=Level.LOW, urgency=Level.LOW)
    resolve_again(db_session, world, part, send_email=False)


def test_the_parts_of_a_logged_job_are_quiet_too(db_session, world, people):
    first, _ = split_in_two(db_session, world, reopened_by_agent(db_session))
    assert first.quiet_for_requester
    part_of(db_session, world, first)
    assert told(db_session, people) == []


def test_a_reply_on_one_part_ends_the_quiet_for_the_whole_family(db_session, world, people):
    ticket = reopened_by_agent(db_session)
    first, second = split_in_two(db_session, world, ticket)
    apply_requester_reply(db_session, first, SAM, text="Still broken")
    db_session.commit()
    assert [refreshed(db_session, t).quiet_for_requester for t in (ticket, first, second)] == [False, False, False]


def test_the_forwarding_agents_own_reply_is_not_the_requester_engaging(db_session, world, people):
    ticket = reply(db_session, log_quiet(db_session), sender=AGENT, body="I have had another look")
    assert ticket.quiet_for_requester


def test_an_agent_who_raised_the_email_is_the_requester(db_session, world, people):
    """The original sender is an agent: their own reopen is the requester engaging."""
    people[0].role = UserRole.AGENT
    db_session.add(people[0])
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, SAM, "Not fixed")
    db_session.commit()
    assert not refreshed(db_session, ticket).quiet_for_requester


def test_someone_who_is_neither_requester_nor_follower_does_not_end_the_quiet(db_session, world, people):
    ticket = log_quiet(db_session)
    reopen_ticket(db_session, ticket, "stranger@outside.example", "Not fixed")
    db_session.commit()
    assert refreshed(db_session, ticket).quiet_for_requester
