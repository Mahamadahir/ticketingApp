"""The CHECK constraints on fixed-vocabulary text columns (app/models.py `ALLOWED_VALUES`) against the constants in the modules
that write those columns. The lists in models.py are written out because models.py imports no app module; this test is what
keeps them the same. A value added to a module's constant fails here until it is added to models.py and to a migration
(the database would otherwise refuse it at run time)."""

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app import (
    action_links, approvals, inbound, linked_identities, mailbox_changes, msp, notification_settings, notifications, outbox, reactions,
    reply_channel, request_questions, request_types, teams, teams_intake, thanks_rules, theme, time_zones,
)
from app.database import engine
from app.models import ALLOWED_PREFIXES, ALLOWED_VALUES, MAILBOX_KINDS, MAILBOX_STATES, RUN_OUTCOMES, NeverFollowAddress, User
from app.sla import Level, Priority

LEVELS = [level.value for level in Level]

# Each constrained column and the constant that owns its words.
EXPECTED = {
    "ticket.impact": LEVELS,
    "ticket.urgency": LEVELS,
    "ticket.priority": [p.value for p in Priority],
    "ticket.last_requester_channel": reply_channel.CHANNELS,
    "requesttype.default_impact": LEVELS,
    "requesttype.default_urgency": LEVELS,
    "requesttype.mailbox_action": request_types.PORTAL_MAILBOX_ACTIONS,
    "requestsubtemplate.impact": LEVELS,
    "requestsubtemplate.urgency": LEVELS,
    "requesttypequestion.kind": list(request_questions.KINDS),
    "message.channel": reply_channel.MESSAGE_CHANNELS,
    "message.msp_forward": msp.FORWARD_STATES,
    "mspunmatchedmail.status": msp.UNMATCHED_STATUSES,
    "user.theme": [t for t in theme.THEMES if t != theme.SYSTEM],  # System is stored as NULL
    "user.time_zone_source": [time_zones.SOURCE_BROWSER, time_zones.SOURCE_MANUAL],
    "requestertimezone.source": [time_zones.SOURCE_MAILBOX],
    "linked_identity.status": linked_identities.STATUSES,
    "linked_identity.method": linked_identities.METHODS,
    "ticketapproval.status": approvals.APPROVAL_STATUSES,
    "approvalvote.decision": approvals.VOTE_DECISIONS,
    "actiontoken.kind": list(action_links.PATHS),
    "ticket_reaction.channel": reactions.CHANNELS,
    "ticket_reaction.message_kind": reactions.MESSAGE_KINDS,
    "ticket_reaction.sentiment": reactions.SENTIMENTS,
    "bot_message.kind": reactions.MESSAGE_KINDS,
    "outboundemail.reaction_kind": reactions.MESSAGE_KINDS,
    "outboundemail.kind": outbox.KINDS,
    "notification.kind": notifications.KINDS,
    "notificationpreference.kind": [event.kind for event in notification_settings.EVENT_TYPES],
    "notificationpreference.channel": list(notification_settings.CHANNELS),
    "teamspost.kind": teams.POST_KINDS,
    "inboundmail.outcome": inbound.OUTCOMES,
    "teamsintake.outcome": teams_intake.OUTCOMES,
    "scheduled_job_run.outcome": RUN_OUTCOMES,
    "mailbox_change.kind": MAILBOX_KINDS,
    "mailbox_change.state": MAILBOX_STATES,
    "thankscandidate.status": thanks_rules.CANDIDATE_STATUSES,
    "thanksrule.match_type": list(thanks_rules.MATCH_TYPES),
    "treatasemptyrule.match_type": list(thanks_rules.MATCH_TYPES),
}


def test_every_constrained_column_is_listed_here():
    assert set(ALLOWED_VALUES) == set(EXPECTED)


@pytest.mark.parametrize("column", sorted(EXPECTED))
def test_the_constraint_allows_exactly_the_words_the_code_writes(column):
    assert sorted(ALLOWED_VALUES[column]) == sorted(EXPECTED[column])


def test_the_ignored_outcomes_of_both_intakes_are_allowed_by_prefix():
    assert ALLOWED_PREFIXES == {"inboundmail.outcome": inbound.IGNORED_PREFIX, "teamsintake.outcome": "ignored_"}
    ignored = [value for name, value in vars(inbound).items() if name.startswith("IGNORED_") and name != "IGNORED_PREFIX"]
    assert ignored and all(value.startswith(inbound.IGNORED_PREFIX) for value in ignored)
    assert teams_intake.IGNORED_NEVER_FOLLOW.startswith(ALLOWED_PREFIXES["teamsintake.outcome"])


def test_mailbox_request_types_use_the_mailbox_change_kinds():
    assert sorted(request_types.PORTAL_MAILBOX_ACTIONS) == sorted(mailbox_changes.MAILBOX_KINDS)


def test_the_database_refuses_a_word_outside_the_list(db_session):
    db_session.add(User(email="theme@example.com", display_name="T", theme="purple"))
    with pytest.raises(IntegrityError, match="ck_user_theme"):
        db_session.flush()
    db_session.rollback()


def test_the_database_refuses_an_address_that_is_not_lower_case():
    with Session(engine) as session:
        session.add(NeverFollowAddress(email="Shared@Example.com", added_by="admin@example.com"))
        with pytest.raises(IntegrityError, match="ck_neverfollowaddress_email_lower"):
            session.flush()
        session.rollback()
