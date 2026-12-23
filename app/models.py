from datetime import date, datetime, timezone
from enum import Enum
from typing import Optional

from sqlalchemy import DDL, CheckConstraint, Column, Index, Integer, LargeBinary, UniqueConstraint, event, text, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlmodel import Field, Relationship, SQLModel

# Ticket search (app/search.py) matches `ILIKE '%...%'` through trigram indexes, which need this extension. Whatever builds
# the tables from the models (the tests' create_all) gets it first; the migration creates it on a real database (on Azure
# Flexible Server it must also be allowed in the server's `azure.extensions` parameter, infra/modules/postgres.bicep).
event.listen(SQLModel.metadata, "before_create", DDL("CREATE EXTENSION IF NOT EXISTS pg_trgm"))


# The words a text column may hold, where the set is fixed. Each is a CHECK constraint named ck_<table>_<column>, so a typo
# or a value the code no longer knows cannot be stored. The lists are written out here (models.py imports no app module);
# tests/test_schema_values.py checks every one against the constant in the module that owns the column, so a new value
# added there fails that test until it is added here and in a migration. NULL always passes.
ALLOWED_VALUES: dict[str, tuple[str, ...]] = {}
# Columns whose values may also be any word with this prefix (the `ignored_*` outcomes of the intake records).
ALLOWED_PREFIXES: dict[str, str] = {}

LEVELS = ("low", "medium", "high")  # app.sla.Level
PRIORITIES = ("p1", "p2", "p3", "p4")  # app.sla.Priority
REQUESTER_CHANNELS = ("email", "portal", "teams")  # app.reply_channel.CHANNELS
REACTION_MESSAGE_KINDS = ("resolution", "awaiting_user", "approval", "other")  # app.reactions.MESSAGE_KINDS
MATCH_TYPES = ("equals", "starts_with", "contains", "ends_with")  # app.thanks_rules.MATCH_TYPES


def one_of(table: str, column: str, values: tuple[str, ...], prefix: Optional[str] = None) -> CheckConstraint:
    """The CHECK constraint that keeps `column` to `values` (or, with `prefix`, any word starting with it)."""
    ALLOWED_VALUES[f"{table}.{column}"] = values
    words = ", ".join(f"'{v}'" for v in values)
    sql = f"{column} IN ({words})"
    if prefix:
        ALLOWED_PREFIXES[f"{table}.{column}"] = prefix
        sql = f"{sql} OR {column} LIKE '{prefix}%'"
    return CheckConstraint(sql, name=f"ck_{table}_{column}")


def lower_case(table: str, column: str) -> CheckConstraint:
    """An address column that the code always stores lower case; the unique index on it relies on that."""
    return CheckConstraint(f"{column} = lower({column})", name=f"ck_{table}_{column}_lower")


class TicketStatus(str, Enum):
    NEW = "new"  # untriaged
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    AWAITING_USER = "awaiting_user"
    AWAITING_APPROVAL = "awaiting_approval"  # a service request waiting for its approvers (app/approvals.py)
    WITH_SUPPLIER = "with_supplier"  # waiting on an outside supplier or vendor (not the MSP)
    WITH_MSP = "with_msp"
    SCHEDULED = "scheduled"  # work planned for a later date (usually the Required by date); set by hand
    RESOLVED = "resolved"
    CLOSED = "closed"


# Statuses in which the ticket counts as finished.
FINISHED_STATUSES = (TicketStatus.RESOLVED, TicketStatus.CLOSED)


class TicketType(str, Enum):
    INCIDENT = "incident"
    SERVICE_REQUEST = "service_request"
    MAJOR_INCIDENT = "major_incident"
    PROBLEM = "problem"

    @property
    def label(self) -> str:
        """The one capitalised name of the type, wherever a type is shown (#372): never `value.replace("_", " ")`."""
        return TICKET_TYPE_LABELS[self]


TICKET_TYPE_LABELS = {
    TicketType.INCIDENT: "Incident",
    TicketType.SERVICE_REQUEST: "Service request",
    TicketType.MAJOR_INCIDENT: "Major incident",
    TicketType.PROBLEM: "Problem",
}


# Display prefix per ticket type, e.g. INC-42. It follows the ticket's current type and is
# never used to look a ticket up: the number alone identifies it.
TICKET_TYPE_PREFIXES = {
    TicketType.INCIDENT: "INC",
    TicketType.SERVICE_REQUEST: "SR",
    TicketType.MAJOR_INCIDENT: "MI",
    TicketType.PROBLEM: "PRB",
}


class TicketSource(str, Enum):
    EMAIL = "email"
    PORTAL = "portal"
    TEAMS = "teams"
    AGENT = "agent"


class MessageDirection(str, Enum):
    INBOUND = "inbound"  # from the requester (or a follower)
    OUTBOUND = "outbound"  # an email to the requester
    INTERNAL = "internal"  # an agent's note; never leaves the agent screens


class MessageVisibility(str, Enum):
    PUBLIC = "public"  # the requester (and portal) can see it
    AGENTS_ONLY = "agents_only"  # notes, and later MSP mail


class UserRole(str, Enum):
    SUPER_ADMIN = "super_admin"
    AGENT = "agent"
    END_USER = "end_user"


class MembershipLevel(str, Enum):
    MEMBER = "member"  # sees and works the team's tickets
    VIEWER = "viewer"  # read-only


class Team(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True)
    # A sub-team has a parent. Members of the parent get the same level on the
    # sub-team's tickets (app/visibility.py). One level deep only.
    parent_team_id: Optional[int] = Field(default=None, foreign_key="team.id")
    # Whether the automatic MSP handoff (app/msp.py) takes this team's tickets. Off unless an admin switches it on;
    # an agent can still send any ticket by hand.
    msp_handoff_included: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TicketEscalator(SQLModel, table=True):
    """An agent who escalated this ticket to another team. They keep working access to
    this one ticket (app/visibility.py); nothing else about being an escalator grants any."""

    ticket_id: int = Field(foreign_key="ticket.id", primary_key=True)
    user_id: int = Field(foreign_key="user.id", primary_key=True)


class RelatedTicket(SQLModel, table=True):
    """A link between a ticket and an earlier one it follows on from: a requester replied after the
    earlier ticket was Closed, so a new ticket was opened (app/reopening.py). A plain link shown on both
    ticket pages, not a parent and child (that is linked_parent_id). ticket_id is the newer ticket and
    related_ticket_id the earlier; one row per pair."""

    __table_args__ = (UniqueConstraint("ticket_id", "related_ticket_id", name="uq_relatedticket_pair"),)  # also indexes ticket_id

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id")
    related_ticket_id: int = Field(foreign_key="ticket.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TeamMembership(SQLModel, table=True):
    """Which teams a user belongs to, and how. One row per user and team."""

    user_id: int = Field(foreign_key="user.id", primary_key=True)
    team_id: int = Field(foreign_key="team.id", primary_key=True, index=True)  # the members of a team (the key starts with user_id)
    level: MembershipLevel = Field(default=MembershipLevel.MEMBER)


class User(SQLModel, table=True):
    __table_args__ = (
        lower_case("user", "email"),
        one_of("user", "theme", ("light", "dark")),  # app.theme: None is System
        one_of("user", "time_zone_source", ("browser", "manual")),  # app.time_zones SOURCE_BROWSER, SOURCE_MANUAL
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True)
    display_name: str
    role: UserRole = Field(default=UserRole.END_USER)
    # Set only for local accounts (no Entra ID identity, e.g. a contractor).
    # SSO accounts are provisioned just-in-time on first login and never
    # have a password_hash.
    password_hash: Optional[str] = Field(default=None)
    failed_login_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    locked_until: Optional[datetime] = Field(default=None)
    # How long an unread notification waits before it is also sent to Teams, for this person.
    # None means the default (the "teams_unread_minutes" setting).
    teams_delay_minutes: Optional[int] = Field(default=None)
    # How this person wants replies to their requests when the reply goes to them in Teams (8F, app/reply_channel.py):
    # False is "Teams only", True is "Teams and email".
    teams_replies_also_email: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # The Entra job title, for the signature on emails an agent sends (the "Agent signature" template, app/messages.agent_signature).
    # Stored, so no Graph call is made per email: refreshed at SSO sign-in (app/identity.refresh_job_title) and by the nightly Entra check.
    job_title: Optional[str] = Field(default=None)
    # Out-of-office detection (phase 2E, app/presence.py). The Entra object id is looked up once from
    # the email; the flag is what the worker last read from Graph, and when. Read it through
    # app.presence.is_out_of_office, which ignores a stale reading.
    # Unique, so two users can never share one directory person (NULLs are allowed any number of times).
    entra_object_id: Optional[str] = Field(default=None, unique=True, index=True)
    out_of_office: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    out_of_office_checked_at: Optional[datetime] = Field(default=None)
    # When the presence job last failed to read this person (no directory match, or Graph returned no
    # reading); cleared by the next good reading. The job skips them until the retry setting has passed.
    last_presence_lookup_at: Optional[datetime] = Field(default=None)
    # Stops presence polling, ends the person's sessions and refuses sign-in (#157). Hiding from pickers and the nightly Entra
    # check that sets this for leavers are phase 6.
    is_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    # The person's own time zone (an IANA name), what every page shows them times in (app/time_zones.py).
    # The source is "browser" (reported by the page, follows them as they travel) or "manual" (chosen on
    # their settings page; the browser no longer overwrites it until they clear it). None: not known yet.
    time_zone: Optional[str] = Field(default=None)
    time_zone_source: Optional[str] = Field(default=None)
    # Colour theme (9A, app/theme.py): "light" or "dark" when chosen on My settings or the top-bar toggle;
    # None follows the browser's own preference (System).
    theme: Optional[str] = Field(default=None)
    # A break-glass account (#163, app/breakglass.py): a local super admin that is not anyone's Entra
    # account. It signs in only on /auth/break-glass with password and TOTP code. The TOTP secret is stored
    # encrypted (never plain); totp_last_step is the newest 30-second step already accepted, so a code is
    # never accepted twice.
    is_break_glass: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    totp_secret: Optional[str] = Field(default=None)
    totp_last_step: Optional[int] = Field(default=None)
    # The emergency password (#164, app/outage.py): set in advance by an agent, stored hashed, and accepted
    # only while outage mode is on. `used_at` is set by a sign-in with it; switching outage mode off clears
    # the hash of everyone who used theirs.
    emergency_password_hash: Optional[str] = Field(default=None)
    emergency_password_set_at: Optional[datetime] = Field(default=None)
    emergency_password_used_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TeamsConversation(SQLModel, table=True):
    """Where to reach one person in Teams as the bot (app/teams_conversations.py owns these rows): the
    personal chat between them and the bot. Keyed by the person's Entra object id, which Teams sends
    with every activity; `user_id` is our account for them when there is one (set when the object
    id matches a user, app/identity.py). Written when the app is installed for the person or they
    message the bot, removed when they uninstall it."""

    __tablename__ = "teams_conversation"

    id: Optional[int] = Field(default=None, primary_key=True)
    entra_object_id: str = Field(unique=True, index=True)  # lower case
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True, ondelete="SET NULL")
    service_url: str
    conversation_id: str
    # The id Teams gives the person to this bot (29:...). A conversation can be opened again from it.
    teams_user_id: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class UserSession(SQLModel, table=True):
    """A signed-in browser session, kept on the server (app/sessions.py). The cookie holds a random
    token; this row's id is the SHA-256 of that token, so reading the table gives nobody a usable
    session. A session ends when it is revoked, when it has been idle too long, or at its absolute
    expiry; nothing here is ever extended past `expires_at`. Rows are deleted by a recurring job
    some days after they ended."""

    __tablename__ = "user_session"

    id: str = Field(primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True, ondelete="CASCADE")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Updated at most once a minute (app/sessions.py), not on every request.
    last_seen_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime
    revoked_at: Optional[datetime] = Field(default=None)
    ip: Optional[str] = Field(default=None)
    user_agent: Optional[str] = Field(default=None)
    # Started by a break-glass sign-in: these sessions use their own, shorter idle timeout (#163).
    break_glass: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Started by an emergency password sign-in during outage mode (#164): switching outage mode off ends these.
    emergency: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})


class LinkedIdentity(SQLModel, table=True):
    """One person known by a second identity (phase 6E, app/linked_identities.py). The main person is
    `main_user_id`; the second identity is an email address (`email`, lower case), its Entra object id when
    it has signed in, and, when it was a separate account, that account (`secondary_user_id`, kept and made
    inactive, never deleted). `requester_emails` of the main person includes every active address, and an
    Entra sign-in with the second identity resolves to the main person.

    status: pending (waiting for a super admin, because an agent or super admin is involved), active,
    unlinked, declined. method: how the second identity was shown to be theirs: admin, sign_in, email_code,
    or email_changed (the person's own old address after an Entra email change)."""

    __tablename__ = "linked_identity"
    __table_args__ = (
        # An address, a directory account and a merged-away account each belong to one person at a time.
        Index("uq_linked_identity_active_email", "email", unique=True, postgresql_where=text("status = 'active'")),
        Index(
            "uq_linked_identity_active_oid", "entra_object_id", unique=True,
            postgresql_where=text("status = 'active' AND entra_object_id IS NOT NULL AND method <> 'email_changed'"),
        ),
        Index(
            "uq_linked_identity_active_secondary", "secondary_user_id", unique=True,
            postgresql_where=text("status = 'active' AND secondary_user_id IS NOT NULL"),
        ),
        Index("uq_linked_identity_pending_email", "email", unique=True, postgresql_where=text("status = 'pending'")),
        lower_case("linked_identity", "email"),
        one_of("linked_identity", "status", ("pending", "active", "unlinked", "declined")),
        one_of("linked_identity", "method", ("admin", "sign_in", "email_code", "email_changed")),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    main_user_id: int = Field(foreign_key="user.id", index=True)
    secondary_user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    email: str = Field(index=True)
    entra_object_id: Optional[str] = Field(default=None)
    method: str
    status: str = Field(index=True)
    requested_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    approved_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    unlinked_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    # Whether the merged-away account was active when linked, so unlinking restores it as it was.
    secondary_was_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    # What moved to the main account on linking, as text for the audit trail and the admin page.
    moved_summary: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    activated_at: Optional[datetime] = Field(default=None)
    unlinked_at: Optional[datetime] = Field(default=None)


class LinkCode(SQLModel, table=True):
    """An emailed 6-digit code that proves a signed-in person owns a second address (phase 6E). Only a keyed
    hash of the code is kept. It expires, allows a few attempts and is single use; the rows also count how many
    codes were asked for, per person and per address."""

    __tablename__ = "link_code"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    address: str = Field(index=True)
    code_hash: str
    # Whether the address's own account (if it has one) is to be the main account, rather than the requester's.
    other_is_main: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    expires_at: datetime
    attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    used_at: Optional[datetime] = Field(default=None)


class RequesterTimeZone(SQLModel, table=True):
    """The time zone of someone who writes in by email, read from their Outlook mailbox through Graph
    (mailboxSettings.timeZone, app/time_zones.py). Keyed by lower-cased address, the way a ticket stores its
    requester (Ticket.requester_email), so it works for people with no account. An account's own time zone
    (User.time_zone) wins over this. time_zone stays None when the lookup found nothing (an external
    sender, a failed lookup), and the organisation default applies. next_check_at says when the worker looks
    again: soon after a first ticket or a failure, after the refresh interval after a good reading."""

    __table_args__ = (one_of("requestertimezone", "source", ("mailbox",)),)  # app.time_zones.SOURCE_MAILBOX

    email: str = Field(primary_key=True)
    time_zone: Optional[str] = Field(default=None)
    source: Optional[str] = Field(default=None)  # "mailbox" once a reading has been stored
    checked_at: Optional[datetime] = Field(default=None)  # the last lookup, good or not
    next_check_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)


class Ticket(SQLModel, table=True):
    __table_args__ = (
        # The reports (app/reports.py) filter on created_at.
        Index("ix_ticket_created_at", "created_at"),
        # The queues and every access check filter by team (app/visibility.py) or assignee, and usually by status.
        Index("ix_ticket_team_status", "team_id", "status"),
        Index("ix_ticket_assignee_status", "assigned_agent_id", "status"),
        # A person's tickets are found by address, always as lower(trim(...)) (app/identity.py, app/anonymisation.py, ...).
        Index("ix_ticket_requester_email_lower", text("lower(TRIM(BOTH FROM requester_email))")),  # = lower(trim(...))
        # Search (app/search.py): the full-text match, and the trigram indexes behind its ILIKE fallback. The expressions
        # must stay exactly what search.py writes, or the planner cannot use them.
        Index("ix_ticket_subject_fts", text("to_tsvector('english', subject)"), postgresql_using="gin"),
        Index("ix_ticket_subject_trgm", "subject", postgresql_using="gin", postgresql_ops={"subject": "gin_trgm_ops"}),
        Index(
            "ix_ticket_requester_email_trgm", "requester_email", postgresql_using="gin",
            postgresql_ops={"requester_email": "gin_trgm_ops"},
        ),
        one_of("ticket", "impact", LEVELS),
        one_of("ticket", "urgency", LEVELS),
        one_of("ticket", "priority", PRIORITIES),
        one_of("ticket", "last_requester_channel", REQUESTER_CHANNELS),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    # The ticket's identity: one number from a single counter shared by every type,
    # assigned on insert (see _prepare_new_ticket). It never changes, even when triage
    # changes the type. The reference (INC-1042) is the number with the type's prefix
    # for display; lookups use the number only, so a link keeps working after a retype.
    type: TicketType = Field(default=TicketType.INCIDENT)
    number: Optional[int] = Field(default=None, nullable=False, unique=True, index=True)

    @property
    def reference(self) -> Optional[str]:
        if self.number is None:
            return None
        return f"{TICKET_TYPE_PREFIXES[self.type]}-{self.number}"

    @property
    def tag(self) -> Optional[str]:
        """#1042: the stable form, for events and the audit log. The reference's prefix
        follows the type, so text stored with it would go stale after a retype."""
        return f"#{self.number}" if self.number is not None else None

    subject: str
    requester_email: str
    status: TicketStatus = Field(default=TicketStatus.NEW)
    source: TicketSource = Field(default=TicketSource.EMAIL)
    # Who created the ticket when that is a person other than the requester: the agent who
    # raised it for them (source "agent"), or the requester themselves in the portal.
    created_by_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    # The kind of service request this is, when it was raised from the request catalogue
    # (app/request_types.py). Null for everything else, including a service request an agent
    # retyped at triage.
    request_type_id: Optional[int] = Field(default=None, foreign_key="requesttype.id", index=True)

    # When the problem was reported and when it was fixed, as entered. They
    # equal created_at and the status change time until backdating (30 days
    # max) lets an agent enter earlier dates.
    reported_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    resolved_at: Optional[datetime] = Field(default=None)
    # Set by the resolve action (app/resolution.py): what was done, who resolved it (null for an
    # automatic resolve) and how many times it has been reopened. closed_at is when it was
    # closed (set by set_status whenever the status becomes Closed).
    resolution_notes: Optional[str] = Field(default=None)
    resolved_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    closed_at: Optional[datetime] = Field(default=None)
    # "Training would help" (#491): the agent ticked, when resolving, that the cause was how the requester used the system.
    # Internal: never shown to the requester (app/messages.py shows none of it). The tick survives a reopen. Who ticked it and
    # when are kept here; the audit log holds each change ("training_flag").
    training_would_help: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    training_marked_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    training_marked_at: Optional[datetime] = Field(default=None)
    reopen_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # A job logged as already resolved by a "Resolved - category" forward (#415) tells the requester and followers nothing about
    # being resolved or closed (#418) while this is set. Set by app/logged_resolved.py, cleared for good once the requester engages
    # (app/notifications.py `requester_engaged`, which also holds the rule).
    quiet_for_requester: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Chasing a quiet Awaiting user ticket (app/auto_close_chase.py): when the chase email was queued and
    # how many have been (0 or 1 today). Cleared whenever the ticket leaves Awaiting user (a reply, the
    # reopen link, an agent's change), which is what cancels a chase.
    chased_at: Optional[datetime] = Field(default=None)
    chase_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # Set (and never cleared) once an agent enters earlier dates than the real ones,
    # so the ticket is logged after the fact. Such tickets count towards volume but are
    # left out of SLA figures; created_at still holds when it was really entered.
    is_backdated: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # A service request's Required by date (app/required_by.py): when given, the end of that day
    # replaces the SLA resolution target (app/sla.py). A calendar date, read as UTC.
    required_by: Optional[date] = Field(default=None)
    # The Due date (app/required_by.py): the SLA resolution target is the end of this day in the requester's
    # time zone. Defaults to Required by minus the request type's days; `due_set_by_hand` is set when an agent
    # moved it, so a later change of Required by clamps it instead of recalculating it. Scheduled needs one.
    due_on: Optional[date] = Field(default=None)
    due_set_by_hand: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # A problem's Next review date (#424, app/problem_reviews.py): it has no resolution target, so its resolution deadline is
    # the end of this day in the default time zone, and an agent chooses the next one at each review. None for every other type.
    next_review_on: Optional[date] = Field(default=None)
    # The day an incident, major incident or problem in Scheduled comes back to Open (#372), and why. NEVER an SLA
    # target (only a service request's Due date is, `due_on`): the clock pauses while such a ticket is Scheduled.
    # Cleared when the ticket leaves Scheduled. A service request's Scheduled date is its Due date instead.
    scheduled_for: Optional[date] = Field(default=None)
    scheduled_reason: Optional[str] = Field(default=None)
    # When an agent last changed a form answer after the first filling in (app/request_questions.py). Nothing else
    # reacts to it yet: it is the hook for the automatic sub-requests of #118 part 2 (answers changed after they
    # were made means a note for agents, never an automatic change).
    answers_changed_at: Optional[datetime] = Field(default=None)
    # The sub-requests an agent confirmed at triage (or the rules produced for an automatic triage) while the request
    # waits for approval: a list of {"template_id", "subject"}, made once approval passes and cleared then, or when the
    # approval fails (app/subrequests.py).
    pending_subrequests: Optional[list] = Field(default=None, sa_column=Column(JSONB, nullable=True))

    # Set on a sub-ticket made by splitting another ticket (the original). One level only:
    # a sub-ticket is never split again. Separate from linked_parent_id, which is for
    # grouping tickets under a Major Incident or Problem.
    split_from_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)

    # Set on a ticket that was merged into another (#381, app/merging.py): the ticket that was kept. The ticket is Closed, read-only,
    # keeps its number and link, and counts as neither met nor breached in the SLA figures. Never a chain: when the kept ticket is
    # itself merged later, every ticket merged into it is re-pointed to the final one. merged_at and merged_by_id say when and by whom.
    merged_into_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    merged_at: Optional[datetime] = Field(default=None)
    merged_by_id: Optional[int] = Field(default=None, foreign_key="user.id")

    # Set only on a ticket a forward opened (#380, app/forwards.py `fingerprint_of`): a hash of the original sender, the Sent
    # date and time and the normalised subject of the forwarded email, so an empty forward of the same email joins this ticket.
    forward_fingerprint: Optional[str] = Field(default=None, index=True, max_length=64)

    team_id: Optional[int] = Field(default=None, foreign_key="team.id")
    assigned_agent_id: Optional[int] = Field(default=None, foreign_key="user.id")

    # Triage is its own state, separate from assignment. A ticket is untriaged
    # until someone saves the triage panel, which sets the category (and so the
    # team), the type, who triaged it and when. Nothing else leaves New.
    category_id: Optional[int] = Field(default=None, foreign_key="category.id", index=True)
    # The channel the requester last wrote in (email, portal or teams); agent replies go there (8F, app/reply_channel.py).
    # None until they write again: the channel the ticket arrived by (its source) stands in.
    last_requester_channel: Optional[str] = Field(default=None)
    triaged_at: Optional[datetime] = Field(default=None)
    triaged_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    # Set when it was triaged into "Other": after it is resolved a super admin
    # reviews it and gives it a proper category.
    needs_category_review: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})

    # Set when triaged (and editable after). Impact x urgency gives the priority
    # (app/sla.py). Stored as text: the values are the Level and Priority enums there.
    impact: Optional[str] = Field(default=None)
    urgency: Optional[str] = Field(default=None)
    priority: Optional[str] = Field(default=None, index=True)

    # The SLA clock (app/sla.py). The due times are created_at + target + the time
    # spent paused, and are recomputed when the priority changes or a pause ends.
    # While paused (Awaiting user) sla_paused_at is set and the clock is not running.
    first_response_due_at: Optional[datetime] = Field(default=None)
    resolution_due_at: Optional[datetime] = Field(default=None)
    first_responded_at: Optional[datetime] = Field(default=None)
    sla_paused_at: Optional[datetime] = Field(default=None)
    sla_paused_seconds: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # When the SLA clock starts, if not at created_at (a scheduled change starts its clock at the start time). Read it
    # only through app.sla.sla_start.
    sla_starts_at: Optional[datetime] = Field(default=None)
    # A reopen restarts the resolution target (app/sla.py): it runs from resolution_restarted_at (the latest reopen), and the
    # time paused before that (resolution_restart_paused_seconds) is not counted. On the first reopen the first resolution is
    # kept for the reports: when it was, the deadline it was judged against and the pause then. All empty until a reopen.
    resolution_restarted_at: Optional[datetime] = Field(default=None)
    resolution_restart_paused_seconds: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    first_resolved_at: Optional[datetime] = Field(default=None)
    first_resolution_due_at: Optional[datetime] = Field(default=None)
    first_resolution_paused_seconds: Optional[int] = Field(default=None)

    # Set when this ticket is linked to a Major Incident or Problem (app/linking.py).
    # One level only: a parent is never itself linked to anything.
    linked_parent_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)

    is_escalated: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    escalation_reason: Optional[str] = Field(default=None)
    escalated_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    escalated_at: Optional[datetime] = Field(default=None)

    # The MSP handoff (app/msp.py). msp_hold keeps the ticket out of the automatic handoff until the agent releases
    # it; msp_sent_at is when it last went to the MSP (by hand or by the 18:00 job).
    msp_hold: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    msp_sent_at: Optional[datetime] = Field(default=None)
    # The MSP's own number for this ticket, learned from its acknowledgement (app/msp.py). Unique: one MSP ticket is
    # one of ours. msp_ack_alerted_at is when the "MSP has not confirmed" alert was last raised (once per handoff).
    msp_ticket_number: Optional[str] = Field(default=None, unique=True, index=True)
    msp_ack_alerted_at: Optional[datetime] = Field(default=None)
    # The handoff moment this ticket's "goes to the MSP tonight" warning was last sent for (#271). Kept on the ticket, not
    # found by looking for the bell entry, so deleting or purging that entry cannot make the job warn a second time.
    # msp_warned_user_id is who was told, so a ticket re-assigned after the warning warns its new assignee too.
    msp_warned_for: Optional[datetime] = Field(default=None)
    msp_warned_user_id: Optional[int] = Field(default=None, foreign_key="user.id")

    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    # Message has two keys to a ticket since #381 (ticket_id, and merged_from_ticket_id for a message a merge moved), so say which one this is.
    messages: list["Message"] = Relationship(back_populates="ticket", sa_relationship_kwargs={"foreign_keys": "[Message.ticket_id]"})


class Message(SQLModel, table=True):
    # The note purge (app/note_purge.py) looks only for deleted rows.
    # created_at: the Team activity feed and its Person filter read a window of recent messages (#262).
    __table_args__ = (
        Index("ix_message_deleted", "deleted_at", postgresql_where=text("deleted_at IS NOT NULL")),
        Index("ix_message_created_at", "created_at"),
        # A ticket's thread, in order: the ticket page, the portal, search, merging and anonymisation.
        Index("ix_message_ticket_id", "ticket_id", "created_at"),
        # Search (app/search.py), which only looks at messages that are not deleted: the full-text match and the trigram index
        # behind its ILIKE fallback. Keep the expressions exactly what search.py writes.
        Index(
            "ix_message_body_fts", text("to_tsvector('english', body)"), postgresql_using="gin",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_message_body_trgm", "body", postgresql_using="gin", postgresql_ops={"body": "gin_trgm_ops"},
            postgresql_where=text("deleted_at IS NULL"),
        ),
        one_of("message", "channel", ("email", "portal", "teams", "agent", "system")),  # app.reply_channel.MESSAGE_CHANNELS
        one_of("message", "msp_forward", ("not_needed", "pending", "forwarded", "dismissed", "internal")),  # app.msp.FORWARD_STATES
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id")
    sender: str
    body: str
    direction: MessageDirection
    # Anything shown to the requester or sent as mail must come through
    # app/messages.requester_visible_messages, which returns PUBLIC only.
    visibility: MessageVisibility = Field(default=MessageVisibility.PUBLIC)
    # Who was copied on an outgoing email, as a comma-separated list, recorded at
    # send time so the timeline shows exactly who received it.
    cc: Optional[str] = Field(default=None)
    # The Graph id of the mail this message arrived as (app/inbound.py); blank for notes, portal
    # comments and outgoing mail, whose id sendMail does not return. A reply can be threaded onto it.
    graph_message_id: Optional[str] = Field(default=None, index=True)
    # Set only on a message that came from the MSP (app/msp.py): "not_needed" (the requester was on the mail),
    # "pending" (the MSP left them off; agents-only until forwarded), "forwarded", "dismissed" or "internal" (the
    # MSP's acknowledgement: agents only, never forwarded).
    msp_forward: Optional[str] = Field(default=None)
    # An MSP message whose sender check did not pass (Microsoft's compauth was not "pass"): never forwarded automatically.
    msp_unverified: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Set only on the message a forward opened a ticket with (#531, app/forwards.py `decide`): the position in the chain of forwarded
    # blocks of the one that is the requester's, and whether the forwarder wrote anything above it. The thread reads both
    # (app/thread.py); null on every other message.
    forward_block: Optional[int] = Field(default=None)
    forward_wrote: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Also only on that message (#535): the forwarder is an agent and not the requester (so the requester never sees the opening message
    # above their own block, `forwards.requester_text`), and whether the forwarder's words were kept as an internal note.
    forward_agent: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    forward_noted: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # (#558) The outer forwarder is not the requester, agent or not: the requester's view is cut the same way. Rows from before are not backfilled.
    forward_relayed: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    author_user_id: Optional[int] = Field(default=None, foreign_key="user.id")
    # Where the message came from, or for an agent's reply where it went (app/reply_channel.py MESSAGE_CHANNELS: email,
    # portal, teams, agent = typed in the console, system = an automatic notice). Display only, never access; set by
    # app/messages._record, the one place a Message is built. Null on rows from before it was recorded that could not be
    # worked out; the kind chip then has no channel in its words ("From requester").
    channel: Optional[str] = Field(default=None)
    # An agent's note the requester may see in the portal (#254, "Visible to the requester"): an outbound public message
    # that was never emailed, never sent to Teams and never rang the bell. Set only by app/messages.add_visible_note; who
    # sees it is still decided by requester_visible_messages (which also holds it back until the ticket is triaged).
    visible_note: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # When an agent deleted this note (#255; only a note can be deleted, by its author or a super admin). A deleted note is
    # gone from the agent thread (a "Note deleted. Undo" line stays), the portal, Team activity, the MSP text and search, and
    # its files are hidden with it, but the row is kept until the `note-purge` job removes it `note_keep_deleted_days` after
    # this moment (app/note_purge.py); Undo clears both columns. Every reader of messages leaves deleted ones out
    # (app/messages.py is the rule for the requester's side).
    deleted_at: Optional[datetime] = Field(default=None)
    deleted_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    # The ticket this message was written on, when a merge moved it to the ticket it is on now (#381): the thread tags it
    # "From INC-1193". Kept as the first ticket when it is moved again. None on every message that was never moved by a merge.
    merged_from_ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    ticket: Ticket = Relationship(back_populates="messages", sa_relationship_kwargs={"foreign_keys": "[Message.ticket_id]"})


class Attachment(SQLModel, table=True):
    """A file on a ticket (app/attachments.py). The bytes live in storage (app/storage.py) under
    blob_key, which is derived from the content hash, so identical files share one blob. Only
    content_type, detected from the bytes, ever decides how the file is served; the sender's
    claimed type and the filename are never trusted."""

    __table_args__ = (Index("ix_attachment_ticket_hash", "ticket_id", "content_hash"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id")  # indexed by ix_attachment_ticket_hash, which starts with it
    # The message it arrived with or was attached to; None for a file added to the ticket itself.
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", index=True)
    filename: str
    # The name an agent gave the file on the ticket page (#254). Only what is shown and what a download is called; `filename`
    # stays as the file arrived. None: not renamed.
    display_name: Optional[str] = Field(default=None)
    size: int
    content_type: str
    content_hash: str  # sha-256, hex
    blob_key: str
    # Picture embedded in the body (a signature logo) rather than a file someone attached.
    is_inline: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    uploaded_by_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TicketFollower(SQLModel, table=True):
    """Someone who is copied on a ticket's public emails.

    Requesters and agents add followers by email; a follower with a portal
    account sees the ticket under Following (read-only). An internal follower is
    an agent (today: whoever escalated the ticket) who is copied while they follow, including
    on MSP mail. It grants no access to the ticket: that follows its team."""

    __table_args__ = (
        UniqueConstraint("ticket_id", "email", name="uq_ticketfollower_ticket_email"),  # also the index for ticket_id
        lower_case("ticketfollower", "email"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id")
    email: str  # lower case
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    is_internal: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    added_by_email: str
    # Set when a merge put this follower on the ticket (#381): the merged ticket they followed, or whose requester they are. The
    # followers box says "added by merge". None for every other follower.
    merged_from_ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Category(SQLModel, table=True):
    """What a ticket is about. A main category (no parent) belongs to a team and
    decides where triaged tickets go; a sub-category inherits its parent's team.
    "Other" is the seeded main category an agent picks when nothing fits."""

    __table_args__ = (UniqueConstraint("parent_id", "name", name="uq_category_parent_name"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    parent_id: Optional[int] = Field(default=None, foreign_key="category.id")  # indexed by uq_category_parent_name
    team_id: Optional[int] = Field(default=None, foreign_key="team.id", index=True)  # main categories only
    # Where escalating a ticket in this category sends it (app/escalation.py). A team,
    # or None for the MSP. A sub-category follows its parent's unless it overrides.
    escalation_team_id: Optional[int] = Field(default=None, foreign_key="team.id")
    escalation_inherits: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    is_other: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    is_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Setting(SQLModel, table=True):
    """An admin-editable setting. Which keys exist, and their defaults, are
    declared in app/settings_store.py."""

    key: str = Field(primary_key=True)
    value: str


class CannedResponse(SQLModel, table=True):
    """A ready-made reply an agent can drop into the email box. Managed by admins in
    app/canned.py. Switching one off hides it from agents; it is never deleted, so the
    admin list keeps the wording."""

    id: Optional[int] = Field(default=None, primary_key=True)
    title: str = Field(unique=True, index=True)
    body: str
    is_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class EmailTemplate(SQLModel, table=True):
    """An admin's wording for one automatic email. A row exists only for a template an admin has
    changed; no row means the default in app/email_templates.py (which also holds the list of keys
    and their placeholders). Resetting deletes the row."""

    key: str = Field(primary_key=True)
    subject: str = Field(default="")  # empty for a template whose subject is the ticket's own
    body: str
    updated_by: str  # the admin's email
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class NeverFollowAddress(SQLModel, table=True):
    """An address that must never become a follower (the shared mailbox and its aliases, a
    distribution list). Managed by admins in app/never_follow.py; the address is stored
    normalised (lower case) and matched exactly."""

    __table_args__ = (lower_case("neverfollowaddress", "email"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True)
    reason: str = Field(default="")
    added_by: str  # the admin's email
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ThanksRule(SQLModel, table=True):
    """An admin-managed rule for a thank-you reply (app/thanks_rules.py): a reply on a Resolved ticket whose
    new text matches an enabled rule is recorded and does not reopen the ticket. match_type is equals,
    starts_with, contains or ends_with; pattern is stored normalised (lower case, no punctuation or emoji)
    and may use * as a wildcard; max_length is the longest normalised reply it applies to."""

    __table_args__ = (one_of("thanksrule", "match_type", MATCH_TYPES),)

    id: Optional[int] = Field(default=None, primary_key=True)
    match_type: str
    pattern: str
    max_length: int
    enabled: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    created_by: str  # the admin's email, or "system" for a seeded rule
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TreatAsEmptyRule(SQLModel, table=True):
    """An admin-managed "Treat as empty" rule (app/treat_as_empty.py): a line above the forwarded block of a forward that
    matches an enabled rule does not count as text when the forward rules decide the requester (app/forwards.py). Same
    match types and patterns as ThanksRule; pattern is stored normalised and may use * as a wildcard."""

    __table_args__ = (one_of("treatasemptyrule", "match_type", MATCH_TYPES),)

    id: Optional[int] = Field(default=None, primary_key=True)
    match_type: str
    pattern: str
    enabled: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    created_by: str  # the admin's email, or "system" for a seeded rule
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ThanksCandidate(SQLModel, table=True):
    """A reply an agent reclosed as "user said thanks", waiting for an admin to make it a rule or dismiss
    it (app/thanks_rules.py). One row per distinct normalised text; occurrences counts how often it came
    up while pending. status is pending, dismissed or rule."""

    __table_args__ = (one_of("thankscandidate", "status", ("pending", "dismissed", "rule")),)  # app.thanks_rules CANDIDATE_*

    id: Optional[int] = Field(default=None, primary_key=True)
    normalised_text: str = Field(unique=True, index=True)
    sample_text: str  # the reply as written, cut short
    first_ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id")
    occurrences: int = Field(default=1)
    status: str = Field(default="pending", index=True)
    decided_by: Optional[str] = Field(default=None)
    decided_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ApprovalGroup(SQLModel, table=True):
    """A named set of people who vote on requests (app/approval_groups.py). A request type points at
    one. Members need an account (they sign in once) and need not be agents: approvers are often
    managers. Groups are never deleted, so an approval keeps the group it was asked of."""

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True)
    # The sentence a requester reads on the New request form for a kind that this group approves (#206); blank: the
    # default wording in app/request_types.py.
    request_notice: Optional[str] = Field(default=None)
    # On by default (#421): the SLA clock stops while a request waits for this group, because its approvers are outside IT.
    # Off for a group of IT staff, whose approval is part of IT's own time. Copied onto each approval when the round starts.
    pauses_sla: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ApprovalGroupMember(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("group_id", "user_id", name="uq_approvalgroupmember"),)  # also the index for group_id

    id: Optional[int] = Field(default=None, primary_key=True)
    group_id: int = Field(foreign_key="approvalgroup.id")
    user_id: int = Field(foreign_key="user.id", index=True)


class UserPermission(SQLModel, table=True):
    """An extra permission a super admin has granted (app/permissions.py holds the registry of keys).
    Super admins need no row: they hold every permission. Whether a row counts also depends on the
    person's role (see app.visibility.has_permission)."""
    __table_args__ = (UniqueConstraint("user_id", "permission", name="uq_userpermission"),)  # also the index for user_id

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id")
    permission: str = Field(index=True)
    granted_by: Optional[str] = Field(default=None)  # the super admin's email
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RequestType(SQLModel, table=True):
    """A thing people can ask IT for ("New starter", "Software install"), each with the
    group that approves it. Managed by admins in app/request_types.py. Switching one off hides
    it from the request form; it is never deleted, so tickets keep their request type."""

    __table_args__ = (
        one_of("requesttype", "mailbox_action", ("forwarding", "full_access", "send_as")),  # MAILBOX_KINDS
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True)
    description: str = Field(default="")
    is_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    approval_group_id: Optional[int] = Field(default=None, foreign_key="approvalgroup.id", index=True)
    # Share of the voters that must approve for the request to pass, 1 to 100 (app/approvals.py);
    # it fails as soon as that can no longer be reached.
    pass_percent: int = Field(default=51)
    # Whether the request form offers a Required by date for this kind of request (app/required_by.py).
    offers_required_by: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Days before Required by that a ticket of this type is due, and days before Due that the agents' queue
    # ranks it (app/required_by.py, app/sla.py). Blank: the global setting is used.
    due_days_before: Optional[int] = Field(default=None)
    queue_lead_days: Optional[int] = Field(default=None)
    # This kind's SLA targets (#420, app/sla.py `targets_for`): minutes to the first response and whole days to fulfil it
    # (24/7). Blank: the Service level settings sr_first_response_minutes and sr_fulfilment_days are used.
    first_response_minutes: Optional[int] = Field(default=None)
    fulfilment_days: Optional[int] = Field(default=None)
    # Optional defaults (app/request_types.py). Both set: a portal request of this type triages itself
    # when raised (app/request_types.py `self_triage`); one set: it only prefills the triage form.
    default_team_id: Optional[int] = Field(default=None, foreign_key="team.id")
    default_category_id: Optional[int] = Field(default=None, foreign_key="category.id")
    # Off by default (#118 part 2): a sub-request of THIS kind made automatically from another type's templates is
    # covered by its parent's approval. On: it goes through this type's own approval group like any request.
    subrequests_need_own_approval: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Off by default (#167): an approver who is also the requester counts as a voter and approves their own
    # request at once (app/approvals.py). Off: the requester is left out of the vote.
    approvers_may_self_approve: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Off by default (#311): on, the first answer of any voter settles the request (an approval approves it, a decline declines
    # it), whatever the number of voters and the pass percentage (app/approvals.py `outcome`). Used by the mailbox types, where
    # the voters are the owner of the mailbox or an IT approver and either one is enough.
    any_one_approver: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Shown first among the quick-start tiles on the portal's My requests page (#204, app/request_types.py `portal_tiles`).
    is_featured: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # The icon on the kind's card and tile (#206): a key of app/request_icons.py `ICONS`, or `custom:<id>` for an uploaded RequestIcon
    # (#436); blank shows the generic one.
    icon: Optional[str] = Field(default=None)
    # Blank for an ordinary request; else one of MAILBOX_KINDS (#309): the portal shows that kind's own form instead of form
    # questions and the request makes a scheduled mailbox change (app/mailbox_changes.py). Such a type may have an approval group (#311), which then only applies to requests about SOMEONE ELSE'S mailbox, and
    # needs both self-triage defaults, team and category (app/request_types.py).
    mailbox_action: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RequestSubTemplate(SQLModel, table=True):
    """A sub-request template on a request type (#118 part 2, app/subrequests.py): when a request of the type is
    triaged (once approved, if it needs approval) each template whose conditions hold becomes a sub-ticket.
    `condition_groups` is a list of groups, each a list of {"question_id", "operator", "value"}: every condition of a
    group must hold (AND) and the template applies when any group does (OR); no groups means always. The sub-request
    gets `team_id` and `category_id` (the category belongs to the team), the optional kind of request (a
    service request has no impact or urgency, #423), the subject from `subject_pattern` ({Question label} is replaced by the answer),
    the named agent or the parent's assignee when they are available, and a Due date `due_days_before` days before the
    parent's Required by (blank: the Due date setting)."""


    id: Optional[int] = Field(default=None, primary_key=True)
    request_type_id: int = Field(foreign_key="requesttype.id", index=True)
    position: int = Field(default=0)
    is_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    sub_request_type_id: Optional[int] = Field(default=None, foreign_key="requesttype.id")
    team_id: int = Field(foreign_key="team.id")
    category_id: int = Field(foreign_key="category.id")
    subject_pattern: str
    assignee_id: Optional[int] = Field(default=None, foreign_key="user.id")
    assign_to_parent_assignee: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    due_days_before: Optional[int] = Field(default=None)
    condition_groups: list = Field(default_factory=list, sa_column=Column(JSONB, nullable=False, server_default="[]"))
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RequestIcon(SQLModel, table=True):
    """An icon an admin uploaded for request types (#436, app/icon_upload.py). `elements` is the CLEANED markup (shapes and groups
    with geometry attributes only), never the upload; _icons.html draws it inside its own <svg>. A request type uses it by
    `RequestType.icon == "custom:<id>"`; deleting one is refused while a type does."""

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    elements: str
    uploaded_by_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RequestTypeQuestion(SQLModel, table=True):
    """A form question on a request type (#118 part 1, app/request_questions.py): short text, a pick list
    (`options`), yes/no or a date, optionally required. `position` orders them. Once answered a question is switched
    off (`is_active` false), never deleted, so tickets keep their answers; its id is stable, which is what
    conditions on the answers (part 2) refer to."""

    __table_args__ = (one_of("requesttypequestion", "kind", ("text", "choice", "yes_no", "date")),)  # app.request_questions.KINDS

    id: Optional[int] = Field(default=None, primary_key=True)
    request_type_id: int = Field(foreign_key="requesttype.id", index=True)
    label: str
    kind: str  # text, choice, yes_no, date
    options: list = Field(default_factory=list, sa_column=Column(JSONB, nullable=False, server_default="[]"))
    is_required: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    is_active: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    position: int = Field(default=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TicketAnswer(SQLModel, table=True):
    """One answer to a form question on a ticket. `value` is canonical text whatever the kind (the typed text, the
    chosen option, "yes" or "no", an ISO date), so a condition (equals, not equals, is one of, is answered) is a
    comparison of strings and a row's existence is "answered". A blank answer has no row. The question's label and
    kind are copied as they were when answered (`question_label`, `question_kind`), so the ticket keeps reading
    the same after an admin renames or retires the question; `question_id` is the stable reference."""

    __table_args__ = (UniqueConstraint("ticket_id", "question_id", name="uq_ticketanswer_ticket_question"),)  # also indexes ticket_id

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id")
    question_id: int = Field(foreign_key="requesttypequestion.id", index=True)
    question_label: str
    question_kind: str
    value: str
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TicketApproval(SQLModel, table=True):
    """The approval asked of a ticket (app/approvals.py): at most one pending at a time. The group,
    the pass percentage and the number of voters are copied when it starts, so editing the request
    type or the group later cannot change a request already waiting."""

    __table_args__ = (
        Index("uq_ticketapproval_one_pending", "ticket_id", unique=True, postgresql_where=text("status = 'pending'")),
        one_of("ticketapproval", "status", ("pending", "approved", "declined", "waived", "withdrawn", "superseded")),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    group_id: int = Field(foreign_key="approvalgroup.id", index=True)
    pass_percent: int
    voters: int  # fixed when the approval starts
    status: str = Field(default="pending")  # pending, approved, declined, waived, withdrawn, superseded (app/approvals.py)
    # Copied from the request type when the round starts (#311): the first answer settles it (RequestType.any_one_approver).
    any_one: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    # Copied from the group when the round starts (#421): whether the SLA clock stops while this approval is pending.
    pauses_sla: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    settled_at: Optional[datetime] = Field(default=None)
    # Set once when the super admins were told this approval has waited too long (app/approval_reminders.py).
    escalated_at: Optional[datetime] = Field(default=None)


class ApprovalVote(SQLModel, table=True):
    """One voter's say on an approval, created for every voter when it starts. pending until they
    decide; not_needed once the outcome was settled without them."""

    __table_args__ = (
        UniqueConstraint("approval_id", "voter_id", name="uq_approvalvote"),  # also the index for approval_id
        one_of("approvalvote", "decision", ("pending", "approved", "declined", "not_needed")),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    approval_id: int = Field(foreign_key="ticketapproval.id")
    voter_id: int = Field(foreign_key="user.id", index=True)
    decision: str = Field(default="pending")  # pending, approved, declined, not_needed
    comment: str = Field(default="")
    # Added for this request on top of the approval group (#311: the owner of the mailbox asked about), so being in the group is
    # not what lets them answer. Fixed when the round starts like every other voter.
    extra_voter: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    decided_at: Optional[datetime] = Field(default=None)
    # Reminders queued to this voter and when the last one was (app/approval_reminders.py): what makes the
    # reminder job safe to run late or twice.
    reminder_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    last_reminded_at: Optional[datetime] = Field(default=None)


class ActionToken(SQLModel, table=True):
    """An emailed one-time link (phase 4F): the feedback or reopen link in the resolution email. Only the
    hash of the token is stored, so the database cannot be used to build a working link; the link itself is
    made when the email is sent and never kept (app/action_links.py)."""

    __table_args__ = (one_of("actiontoken", "kind", ("feedback", "reopen")),)  # app.action_links FEEDBACK, REOPEN

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    kind: str  # feedback, reopen
    token_hash: str = Field(unique=True)
    # Who resolved the ticket when the link was made: a rating is about that agent, even if the ticket is
    # reopened and resolved by someone else before the link is used.
    resolved_by_id: Optional[int] = Field(default=None, foreign_key="user.id")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime
    used_at: Optional[datetime] = Field(default=None)


class TicketFeedback(SQLModel, table=True):
    """The requester's rating of how a ticket was handled, given once through the emailed link. Never
    changed afterwards."""

    __table_args__ = (CheckConstraint("rating BETWEEN 1 AND 5", name="ck_ticketfeedback_rating"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    # The link it was given through; empty for a quick rating that came from a reaction (`from_reaction`, app/reactions.py).
    token_id: Optional[int] = Field(default=None, foreign_key="actiontoken.id", unique=True)
    rating: int
    comment: str = Field(default="")
    resolved_by_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    # A soft rating made from a positive or negative reaction (5 or 1): a later answer through the real link replaces it
    # (app/action_links.submit_feedback), and taking the reaction back removes it.
    from_reaction: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    reaction_id: Optional[int] = Field(default=None, foreign_key="ticket_reaction.id", ondelete="SET NULL")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BotMessage(SQLModel, table=True):
    """A message or card the Teams bot sent about a ticket (app/reactions.py `record_bot_message`). Teams tells the bot which
    message was reacted to by its activity id only, so the id is kept here with the ticket, the kind of message and, for
    a message an agent wrote, which one (`message_id`)."""

    __tablename__ = "bot_message"
    __table_args__ = (
        UniqueConstraint("conversation_id", "activity_id", name="uq_bot_message_activity"),
        one_of("bot_message", "kind", REACTION_MESSAGE_KINDS),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    activity_id: str
    conversation_id: str
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", ondelete="SET NULL")
    kind: str  # resolution, awaiting_user, approval, other
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TicketReaction(SQLModel, table=True):
    """A reaction to a message about a ticket, from Teams or (#299) from an email: the one record both channels write
    (app/reactions.py). Reactions are soft signals: they are shown on the ticket and in Team activity, and the one place
    that decides what they do is `app/reactions.py`. `raw_type` and `emoji` are kept exactly as the platform sent them;
    `sentiment` is what the admin mapping said at the time. A removed reaction keeps its row with `removed_at`."""

    __tablename__ = "ticket_reaction"
    __table_args__ = (
        # The same person's same reaction to the same message is one row while it stands: Teams sending it twice records it once.
        Index(
            "uq_ticket_reaction_live", "channel", "message_ref", "reactor_ref", "raw_type", unique=True,
            postgresql_where=text("removed_at IS NULL"),
        ),
        # The queue and the ticket header look only for reactions still showing the red chip.
        Index(
            "ix_ticket_reaction_open_negative", "ticket_id",
            postgresql_where=text("sentiment = 'negative' AND removed_at IS NULL AND dismissed_at IS NULL AND by_party"),
        ),
        one_of("ticket_reaction", "channel", ("teams", "email")),  # app.reactions.CHANNELS
        one_of("ticket_reaction", "message_kind", REACTION_MESSAGE_KINDS),
        one_of("ticket_reaction", "sentiment", ("positive", "negative", "neutral")),  # app.reactions.SENTIMENTS
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    channel: str  # teams, email
    message_kind: str  # resolution, awaiting_user, approval, other
    message_ref: str  # the platform's id of the message reacted to (a Teams activity id)
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", ondelete="SET NULL")  # the ticket message it was, when known
    # When that message was sent, when the channel knows: a reaction to a message sent before the ticket's latest resolution
    # (or before the current wait began) is about an earlier round and has no effect on this one.
    message_sent_at: Optional[datetime] = Field(default=None)
    user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True, ondelete="SET NULL")  # the person, when matched
    reactor_ref: str  # who the platform says: the Entra object id (Teams) or the address (email), as received
    reactor_name: Optional[str] = Field(default=None)
    reactor_address: Optional[str] = Field(default=None)
    raw_type: str
    emoji: Optional[str] = Field(default=None)  # any emoji or unicode the platform sent with it
    sentiment: str = Field(default="neutral")  # positive, negative, neutral
    by_party: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})  # the requester or a follower: only theirs can have an effect
    reacted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    removed_at: Optional[datetime] = Field(default=None)
    dismissed_at: Optional[datetime] = Field(default=None)  # an agent dismissed its red Negative reaction chip
    dismissed_by_id: Optional[int] = Field(default=None, foreign_key="user.id", ondelete="SET NULL")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Notification(SQLModel, table=True):
    """Something an agent should know about (app/notifications.py): shown in the bell until read.
    One row per recipient."""

    # The bell counts unread rows for every open tab every 30 seconds; this keeps that cheap
    # however much read history there is.
    __table_args__ = (
        Index("ix_notification_user_unread", "user_id", postgresql_where=text("read_at IS NULL")),
        # The worker looks only for rows wanting a Teams copy that has not been dealt with.
        Index(
            "ix_notification_teams_due", "created_at",
            postgresql_where=text("teams_wanted AND teams_handled_at IS NULL"),
        ),
        # The purge job looks only for dismissed rows (app/notification_purge.py).
        Index("ix_notification_dismissed", "dismissed_at", postgresql_where=text("dismissed_at IS NOT NULL")),
        one_of(
            "notification", "kind",  # app.notifications.KINDS
            ("assigned", "mentioned", "replied", "reopened", "approval_withdrawn", "approval_overdue", "approval_waiting",
                "due_today", "ticket_merged", "mailbox_change_failed", "approval_no_active_approvers", "link_requested",
                "outage_mode", "break_glass_sign_in", "account_deactivated", "chase_given_up", "msp_unacknowledged",
                "msp_handoff_warning", "msp_handed_off", "agent_emailed", "awaiting_you", "ticket_resolved", "ticket_closed",
                "approval_outcome", "subrequest_created"),
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    kind: str  # one of app.notifications.KINDS
    ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    # The note an @mention came from (#255), so deleting the note can withdraw the mention. None for every other kind.
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", index=True)
    actor_email: Optional[str] = Field(default=None)  # who caused it; None for the system
    text: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    read_at: Optional[datetime] = Field(default=None)
    # When the person dismissed it (#239). A dismissed row is gone from the bell, the page, the count and the Teams copy
    # (app/notifications.py visible_to is the one rule) but is kept until the purge job deletes it: Undo clears this,
    # and the subject access export still lists it. Clear all read gives every row it clears the same value, so one
    # Undo restores that batch.
    dismissed_at: Optional[datetime] = Field(default=None)
    # Whether it shows in the bell. False when the person turned the bell off for this event but
    # still wants Teams: such a row is written already read, so the bell never counts it.
    bell: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    # The person wanted a Teams copy when it was written. teams_handled_at is set once the worker has
    # dealt with it: handed to Teams, or dropped (they turned Teams off since, or can no longer open
    # the ticket). A copy is sent only if it is still wanted at that moment.
    teams_wanted: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    teams_handled_at: Optional[datetime] = Field(default=None)


class NotificationPreference(SQLModel, table=True):
    """One person's choice to differ from the default for one event on one channel
    (app/notification_settings.py). A row exists only while it differs from the default."""

    __table_args__ = (
        UniqueConstraint("user_id", "kind", "channel"),  # also the index for user_id
        one_of(
            "notificationpreference", "kind",  # app.notification_settings.EVENT_TYPES
            ("assigned", "mentioned", "replied", "reopened", "due_today", "mailbox_change_failed", "msp_unacknowledged",
                "msp_handoff_warning", "msp_handed_off", "agent_emailed", "awaiting_you", "ticket_resolved", "ticket_closed",
                "approval_outcome", "subrequest_created", "raised_for_you", "follower_update", "approval_request",
                "approval_waiting", "approval_overdue"),
        ),
        one_of("notificationpreference", "channel", ("in_app", "teams", "email")),  # app.notification_settings.CHANNELS
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id")
    kind: str  # an event type (app/notification_settings.py EVENT_TYPES)
    channel: str  # in_app, teams, email
    enabled: bool


class TeamsPost(SQLModel, table=True):
    """A message waiting to go to a Teams channel (app/teams.py). Written in the same transaction as
    what it announces, so a ticket is never announced and then rolled back, or created and
    forgotten. The worker sends it and marks it sent."""

    # The sender looks for unsent rows only; this keeps that cheap however many were sent.
    __table_args__ = (
        Index("ix_teamspost_unsent", "id", postgresql_where=text("sent_at IS NULL")),
        one_of("teamspost", "kind", ("new_ticket", "notification", "requester_message")),  # app.teams.POST_KINDS
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    kind: str  # new_ticket, notification, requester_message
    ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    # For a "notification" post: the notification it carries. Unique, so one notification can never
    # be posted twice, whatever happens to the job that queues it.
    notification_id: Optional[int] = Field(default=None, foreign_key="notification.id", unique=True)
    # For a "requester_message" post: the public message an agent (or the system) wrote on a ticket raised in Teams, passed
    # on to the requester in their chat with the bot (8D). Unique, so one message is never sent to Teams twice.
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", unique=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sent_at: Optional[datetime] = Field(default=None)
    attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    next_attempt_at: Optional[datetime] = Field(default=None)  # after a failure: not before this
    last_error: Optional[str] = Field(default=None)  # why the last attempt failed; never the URL


class OutboundEmail(SQLModel, table=True):
    """An email waiting to go out from the shared mailbox (app/outbox.py queues it, app/mail.py
    builds and sends it). Written in the same transaction as what it is about, so a reply is never
    recorded and then forgotten, or sent and then rolled back. The row keeps what was sent
    (subject, copied addresses, text) and, for a failure, why."""

    __table_args__ = (
        Index("ix_outboundemail_unsent", "id", postgresql_where=text("sent_at IS NULL")),
        # One follower update per person per message, so a replay can never tell anyone twice.
        UniqueConstraint("about_message_id", "to_address", name="uq_outboundemail_about_message_to"),  # also indexes about_message_id
        one_of(
            "outboundemail", "kind",  # app.outbox.KINDS
            ("reply", "notice", "raised_for_you", "approval", "approval_reminder", "approval_overdue", "approval_withdrawn",
                "acknowledgement", "merge_notice", "split_notice", "chase", "msp_handoff", "msp_release", "msp_forward",
                "emergency_reset", "requester_changed", "mailbox_change", "forward_already_logged", "follower_update"),
        ),
        one_of("outboundemail", "reaction_kind", REACTION_MESSAGE_KINDS),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    kind: str  # one of app.outbox.KINDS
    # Empty only for an email that is not about a ticket (emergency_reset, #164).
    ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    # For a reply or notice: the message it carries. Unique, so one message can never be emailed twice.
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", unique=True)
    # For an approval email: the vote it asks for. The link is made when the email is sent.
    vote_id: Optional[int] = Field(default=None, foreign_key="approvalvote.id", index=True)
    # For a follower update: the inbound message being passed on. Not unique by itself (one message is
    # passed to several people); the pair with to_address is.
    about_message_id: Optional[int] = Field(default=None, foreign_key="message.id")
    to_address: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sent_at: Optional[datetime] = Field(default=None)
    attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    next_attempt_at: Optional[datetime] = Field(default=None)  # after a failure: not before this
    last_error: Optional[str] = Field(default=None)
    # What was built for the send (never an approval link).
    subject: Optional[str] = Field(default=None)
    cc: Optional[str] = Field(default=None)
    body: Optional[str] = Field(default=None)
    # An email with files (an agent's reply, an email to the MSP): the ids of the attachments sent with it, fixed when it was
    # queued. No foreign key: a file deleted or anonymised since is skipped when the email is built (app/mail.py).
    attachment_ids: Optional[list[int]] = Field(default=None, sa_column=Column(ARRAY(Integer), nullable=True))
    # What a reaction to this email counts as (app/reactions.py: resolution, awaiting_user, other), decided when it is SENT (a chase:
    # when queued), like the Teams copy's kind. Empty for an email nobody reacts meaningfully to (and every email sent before #299).
    reaction_kind: Optional[str] = Field(default=None)
    # "Send anyway" (#349): an agent who works the ticket released this one email from the per-ticket limit on automatic emails.
    # Set once; the sender then skips the cap for this row only (app/mail.py).
    cap_override_by: Optional[str] = Field(default=None)
    cap_override_at: Optional[datetime] = Field(default=None)
    # Mail threading (#350). `graph_message_id`: the Sent Items copy of this email, found after it went (sendMail and reply return no
    # id), so a later email can reply to it. `reply_to_graph_id`: the message this one was sent as a reply to (or tried to be: with
    # `thread_note` set the reply was refused or the message gone, the email went as a fresh one, and that target is not tried again).
    graph_message_id: Optional[str] = Field(default=None, index=True)
    reply_to_graph_id: Optional[str] = Field(default=None)
    thread_note: Optional[str] = Field(default=None)


class ScheduledJob(SQLModel, table=True):
    """One recurring job driven by the database (app/scheduled_jobs.py): when it is next due, when it
    last worked, who holds it right now, and why it last failed. One row per registered job, created by
    the worker's tick. A job that is overdue runs once, not once per missed slot."""

    name: str = Field(primary_key=True)
    next_run_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
    last_started_at: Optional[datetime] = Field(default=None)
    last_success_at: Optional[datetime] = Field(default=None)
    # The lease: set when a worker claims the job, cleared when it finishes. A lease that has expired
    # (the worker crashed mid-run) no longer blocks the job.
    lease_owner: Optional[str] = Field(default=None)
    lease_expires_at: Optional[datetime] = Field(default=None)
    last_error: Optional[str] = Field(default=None)
    last_error_at: Optional[datetime] = Field(default=None)
    failures_in_a_row: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    # "Run now" (an admin asked for a run): set with next_run_at = now, cleared when the worker claims the job. The
    # resume time is the due time the job had, put back at the claim so the job keeps its place on its schedule.
    run_requested_at: Optional[datetime] = Field(default=None)
    run_requested_by: Optional[str] = Field(default=None)
    run_resume_at: Optional[datetime] = Field(default=None)


RUN_RUNNING, RUN_DID_WORK, RUN_NOTHING, RUN_FAILED, RUN_DID_NOT_FINISH = "running", "did_work", "nothing_to_do", "failed", "did_not_finish"
RUN_OUTCOMES = (RUN_RUNNING, RUN_DID_WORK, RUN_NOTHING, RUN_FAILED, RUN_DID_NOT_FINISH)


class ScheduledJobRun(SQLModel, table=True):
    """One run of a scheduled job (#341): inserted when the worker claims the job, finished when the run ends. `summary_counts` is
    a fixed-key dict of numbers and `ticket_ids` the tickets the run changed (capped at 20, `tickets_more` is how many were left
    out): no free text and no person data. app/job_runs.py writes and reads these rows and words them for the admin pages."""

    __tablename__ = "scheduled_job_run"
    __table_args__ = (
        Index("ix_scheduled_job_run_job_started", "job_name", text("started_at DESC")),
        Index("ix_scheduled_job_run_started_at", "started_at"),
        one_of("scheduled_job_run", "outcome", RUN_OUTCOMES),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    job_name: str
    started_at: datetime
    finished_at: Optional[datetime] = Field(default=None)  # null while running
    duration_ms: Optional[int] = Field(default=None)
    outcome: str = Field(default=RUN_RUNNING)
    summary_counts: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default="{}"))
    ticket_ids: list = Field(default_factory=list, sa_column=Column(JSONB, nullable=False, server_default="[]"))
    tickets_more: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    error: Optional[str] = Field(default=None)
    requested_by: Optional[str] = Field(default=None)  # the super admin's email for a Run now, else null
    worker: Optional[str] = Field(default=None)  # the lease owner


class GraphNotification(SQLModel, table=True):
    """A change notification Microsoft Graph sent to the webhook (phase 3A). The webhook only checks
    the clientState and stores one row per notification, then answers 202 within Graph's three
    seconds. The worker (3B) fetches the message and turns it into a ticket or a reply, and (3C) acts
    on subscription lifecycle events. Nothing here is mail content: Graph sends only ids."""

    # The worker looks for unprocessed rows only; this keeps that cheap however many were handled.
    __table_args__ = (
        Index("ix_graphnotification_unprocessed", "id", postgresql_where=text("processed_at IS NULL")),
        # The catch-up sync (app/subscriptions.py) asks which message ids it has already handed over.
        Index("ix_graphnotification_resource_id", "resource_id"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    received_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    subscription_id: Optional[str] = Field(default=None)
    change_type: Optional[str] = Field(default=None)  # created, updated, deleted
    # Set on a lifecycle notification (reauthorizationRequired, subscriptionRemoved, missed), which
    # arrives at the same address; blank for a change to a message.
    lifecycle_event: Optional[str] = Field(default=None)
    resource: Optional[str] = Field(default=None)  # e.g. users/<mailbox>/messages/<id>
    resource_id: Optional[str] = Field(default=None)  # the message id, from resourceData.id
    processed_at: Optional[datetime] = Field(default=None)
    last_error: Optional[str] = Field(default=None)
    # 3B: tries so far and the earliest next one, so a message Graph cannot give us yet backs off and
    # one that never works is given up on instead of being fetched every run.
    attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    next_attempt_at: Optional[datetime] = Field(default=None)
    # #348: how many of those failures were reading the mail's attachments. After two, the mail is taken without its files and
    # the files are retried on their own (AttachmentRetry); a failure of the message fetch does not count here.
    attachment_failures: int = Field(default=0, sa_column_kwargs={"server_default": "0"})


class AttachmentRetry(SQLModel, table=True):
    """An email taken without its files because reading them failed twice (#348, app/inbound.py), and the retry of those files
    on their own (app/attachment_retries.py, the `inbound-attachments` job). `attempts` counts every failed try from the first, the
    notification's included, so the whole stops at MAX_ATTEMPTS. Deleted when the files are added, when it gives up, or when the
    ticket was anonymised meanwhile. `last_error` is `describe_failure` (a class name or HTTP status), never an address."""

    __tablename__ = "attachment_retry"

    id: Optional[int] = Field(default=None, primary_key=True)
    graph_message_id: str = Field(unique=True)
    message_id: int = Field(foreign_key="message.id")
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    attempts: int = Field(default=0)
    next_attempt_at: datetime
    last_error: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class InboundMail(SQLModel, table=True):
    """One row for every mail the intake has handled, whatever came of it (app/inbound.py). The unique
    Graph id and internet message id are what stop the same mail becoming two tickets or two replies, however
    often a notification or the catch-up job hands it over. Holds ids and the outcome, not the mail."""

    # app.inbound.OUTCOMES: "processing" while the mail is being handled (inside the same transaction), then what came of it.
    __table_args__ = (
        one_of("inboundmail", "outcome", ("processing", "ticket_created", "reply_added", "forward_joined"), prefix="ignored_"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    graph_message_id: str = Field(unique=True)
    # The Message-ID header: the same email reaching the mailbox twice gets two Graph ids but one of these.
    internet_message_id: Optional[str] = Field(default=None, unique=True)
    # Graph's thread id. A later mail in the same conversation is matched to this row's ticket.
    conversation_id: Optional[str] = Field(default=None, index=True)
    sender: Optional[str] = Field(default=None, index=True)
    # Who the mail was addressed to, lower-case bare addresses joined by ", " (4B-6). What decides which
    # followers were not copied is worked out from the mail itself; these are the record of it.
    to_addresses: Optional[str] = Field(default=None)
    cc_addresses: Optional[str] = Field(default=None)
    outcome: str  # processing, ticket_created, reply_added, forward_joined or ignored_*
    ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    message_id: Optional[int] = Field(default=None, foreign_key="message.id")
    # When the mail reached the mailbox (Graph's receivedDateTime). `created_at` is when the intake recorded it,
    # which after an outage and a catch-up is later. None for rows from before this column and for mail built by hand.
    received_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TeamsIntake(SQLModel, table=True):
    """One row for every message to the bot that the Teams intake has handled (app/teams_intake.py), the Teams twin of
    `InboundMail`. `activity_key` is a one-way hash of the person's object id and the Teams activity id, unique, claimed
    before anything is done in the same transaction as the ticket, so Teams sending an activity again (it does when we are
    slow) can never make a second ticket or reply, and one person pressing a choice card twice settles it once. It holds
    no name, address or words. The hourly limit per person counts the rows whose ticket is theirs."""

    __table_args__ = (
        one_of(  # app.teams_intake.OUTCOMES
            "teamsintake", "outcome", ("processing", "ticket_created", "reply_added", "asked", "expired", "moved", "message_added"), prefix="ignored_",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    activity_key: str = Field(unique=True)
    # processing (being handled), ticket_created, reply_added, asked (a card is waiting for the choice), expired (it waited too
    # long), moved ("Not this one?" moved the reply to a new ticket), message_added (Log as ticket added a Teams message to a
    # ticket, app/teams_log_message.py) or ignored_*
    outcome: str
    ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)
    message_id: Optional[int] = Field(default=None, foreign_key="message.id")
    # For a reply added to the person's only open ticket: the status the reply moved it from (Awaiting user), so "Not this
    # one?" can put it back. Empty when the reply moved nothing.
    previous_status: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TeamsHeldFile(SQLModel, table=True):
    """A file sent to the bot with a message that needs the choice card, held until the person answers it
    (app/teams_pending.py). Stored once under its content hash, the same key an attachment would have, so picking a ticket
    only adds the attachment row. `intake_id` is the pending choice (the `TeamsIntake` row with outcome `asked`). Rows and
    stored bytes are removed when the choice is answered or expires (setting `teams_pending_choice_hours`)."""

    __tablename__ = "teams_held_file"

    id: Optional[int] = Field(default=None, primary_key=True)
    intake_id: int = Field(foreign_key="teamsintake.id", index=True, ondelete="CASCADE")
    filename: str
    size: int = Field(default=0)
    blob_key: Optional[str] = Field(default=None)  # None when the file was not fetched (see `skipped`)
    skipped: Optional[str] = Field(default=None)  # why it was not fetched; becomes an event on the ticket chosen
    # The bytes themselves, on the public app, which has no storage role (#551): then `blob_key` stays empty, and picking a request
    # queues them as a `PendingAttachment`. Cleared with the row when the choice is answered or expires.
    data: Optional[bytes] = Field(default=None, sa_column=Column(LargeBinary, nullable=True))
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PendingAttachment(SQLModel, table=True):
    """A file the Teams bot received on the public app, which has no storage role, waiting for the worker to store it (#551,
    app/pending_files.py, the `pending-files` job). Written in the same transaction as its message. The worker stores it on the
    message's ticket and deletes the row; a file refused, or given up on (6 failures or 24 hours), leaves an `attachment_skipped`
    event and the row goes. `last_error` is an exception class name, never text from the file. A row never outlives its
    message: deleting a ticket, anonymising or a merge handle it (the ticket follows the message)."""

    __tablename__ = "pending_attachment"

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    message_id: int = Field(foreign_key="message.id", index=True)
    filename: str
    is_inline: bool = Field(default=False)
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    attempts: int = Field(default=0)
    next_attempt_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_error: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ReplyHeldFile(SQLModel, table=True):
    """A file an agent chose for an email to the requester, held while they check the preview (app/reply_files.py). Stored
    once under its content hash, the key an attachment would have; confirming the preview attaches it to the new message and
    removes the row. `token` names the draft (one per agent and ticket). Rows that are never confirmed expire (setting
    `reply_held_file_hours`) and their stored files go through the blob delete queue."""

    __tablename__ = "reply_held_file"

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    token: str = Field(index=True)
    filename: str
    size: int
    blob_key: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TicketPresence(SQLModel, table=True):
    """Who has an agent's ticket page open, and what they are doing on it (app/ticket_presence.py). One row per person and
    ticket, written by the page's check-in and deleted when they leave or by the `presence-cleanup` job. Short-lived: a row
    older than the "gone after" setting counts for nothing and is removed within the hour. In the database, not in memory,
    because the app runs several replicas."""

    __tablename__ = "ticket_presence"

    ticket_id: int = Field(foreign_key="ticket.id", primary_key=True)
    user_id: int = Field(foreign_key="user.id", primary_key=True, index=True)  # the key starts with ticket_id
    activity: str  # viewing, email, note or action (app/ticket_presence.py ACTIVITIES)
    action_name: Optional[str] = Field(default=None)  # for "action": what the open panel calls itself ("Re-assign")
    last_seen_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)


class MspUnmatchedMail(SQLModel, table=True):
    """Mail from the MSP that matched no ticket (app/msp.py `park_unmatched`), kept for an agent to link to a ticket or
    dismiss. `status` is open, linked or dismissed. `verified` is whether Microsoft's compauth verdict was pass."""

    __table_args__ = (one_of("mspunmatchedmail", "status", ("open", "linked", "dismissed")),)  # app.msp.UNMATCHED_STATUSES

    id: Optional[int] = Field(default=None, primary_key=True)
    graph_message_id: str = Field(unique=True)
    sender: str
    subject: str
    body: str
    to_addresses: Optional[str] = Field(default=None)
    cc_addresses: Optional[str] = Field(default=None)
    msp_number: Optional[str] = Field(default=None)  # the MSP's ticket number, when the subject carried one
    is_acknowledgement: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    verified: bool = Field(default=True, sa_column_kwargs={"server_default": "true"})
    status: str = Field(default="open", index=True)
    ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id")
    resolved_by: Optional[str] = Field(default=None)
    resolved_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class GraphSubscription(SQLModel, table=True):
    """The one Graph change-notification subscription this app keeps on the shared mailbox's inbox
    (phase 3C, app/subscriptions.py). One row per watched resource: the unique `resource` is what stops
    two workers, or a restart, from each creating their own. The row is locked while it is checked,
    created or renewed. Holds no secret: the clientState is kept only as a short fingerprint, so a
    changed GRAPH_WEBHOOK_CLIENT_STATE is noticed and the subscription recreated."""

    id: Optional[int] = Field(default=None, primary_key=True)
    resource: str = Field(unique=True)
    subscription_id: Optional[str] = Field(default=None)  # Graph's id; None until created (or after it was lost)
    expires_at: Optional[datetime] = Field(default=None)
    client_state_fingerprint: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_renewed_at: Optional[datetime] = Field(default=None)  # a create or a renewal
    last_checked_at: Optional[datetime] = Field(default=None)
    last_error: Optional[str] = Field(default=None)
    last_error_at: Optional[datetime] = Field(default=None)


class MailSyncState(SQLModel, table=True):
    """Where the catch-up sync of a mailbox folder has got to (phase 3C): Graph's delta query hands
    back a deltaLink that means "everything changed since here", kept so the next run starts there.
    `resume_link` is the next page of a run that was cut short. Opaque links, not secrets, and never logged."""

    id: Optional[int] = Field(default=None, primary_key=True)
    folder: str = Field(unique=True)  # e.g. users/<mailbox>/mailFolders/inbox
    delta_link: Optional[str] = Field(default=None)
    resume_link: Optional[str] = Field(default=None)
    # Where this folder's mail starts counting: set to "now" by the very first run (which hands nothing
    # over, so existing inbox mail is never imported), or to the start of the backfill window when
    # Graph forgot our place. None means no run has started yet.
    starting_point_at: Optional[datetime] = Field(default=None)
    last_synced_at: Optional[datetime] = Field(default=None)
    last_handed_over: int = Field(default=0, sa_column_kwargs={"server_default": "0"})  # new ids at the last run
    last_error: Optional[str] = Field(default=None)
    last_error_at: Optional[datetime] = Field(default=None)
    # A run that finished but could not use something Graph sent (the Outlook reactions job, #299: a reaction blob in a
    # format it does not understand). Not a failure: the run succeeded. Cleared by a later run that read every blob.
    last_warning: Optional[str] = Field(default=None)
    last_warning_at: Optional[datetime] = Field(default=None)


TICKET_COUNTER = "ticket"


class NumberCounter(SQLModel, table=True):
    """The last number issued, one row per counter. Tickets use the one named "ticket",
    shared by every type."""

    name: str = Field(primary_key=True)
    last_number: int = Field(default=0)


class TicketEvent(SQLModel, table=True):
    """History of a ticket for reporting: what changed, who did it, when.
    Separate from the audit log, which covers the whole system."""

    # The reports (app/reports.py) look events up by type and time.
    __table_args__ = (
        Index("ix_ticketevent_type_created", "event_type", "created_at"),
        Index("ix_ticketevent_created_at", "created_at"),  # the Team activity feed reads a window of recent events (#262)
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    event_type: str
    actor_email: Optional[str] = Field(default=None)  # None for system events
    from_value: Optional[str] = Field(default=None)
    to_value: Optional[str] = Field(default=None)
    detail: Optional[str] = Field(default=None)
    # Events written by one save (one commit) share this id (`ticket_service.record_event`), so the agent thread can show
    # them as one box (#255). Their created_at values differ by microseconds, so the time cannot say it. None on events from
    # before it existed, each of which is its own box.
    group_id: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ActivityLog(SQLModel, table=True):
    """Security and request activity: sign-ins, failed sign-ins, lockouts, denied
    access and every state-changing request. Separate from AuditLog, which records
    named business actions on a ticket, user or team. Holds no request bodies,
    passwords, tokens or query strings, and the path is the route template."""

    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), index=True
    )
    event_type: str = Field(index=True)
    actor_user_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    # The signed-in user's email, or for a failed sign-in the address that was tried.
    actor_email: Optional[str] = Field(default=None, index=True)
    method: Optional[str] = Field(default=None)
    path: Optional[str] = Field(default=None)  # route template, e.g. /tickets/{number}/note
    status_code: Optional[int] = Field(default=None)
    ip: Optional[str] = Field(default=None)
    user_agent: Optional[str] = Field(default=None)
    detail: Optional[str] = Field(default=None)


class AuditLog(SQLModel, table=True):
    # The Audit log page filters by entity, actor and time; app/intake.py looks up recent entries for one entity.
    __table_args__ = (
        Index("ix_auditlog_entity", "entity_type", "entity_id"),
        Index("ix_auditlog_created_at", "created_at"),
        Index("ix_auditlog_actor_email", "actor_email"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    entity_type: str
    entity_id: int
    actor_email: str
    action: str
    detail: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def allocate_number(connection) -> int:
    """Issues the next ticket number, shared by every type. The counter row is updated
    atomically; on Postgres the row lock is held until the transaction ends, so two
    tickets created at once cannot get the same number."""
    counter = NumberCounter.__table__
    bump = (
        update(counter)
        .where(counter.c.name == TICKET_COUNTER)
        .values(last_number=counter.c.last_number + 1)
        .returning(counter.c.last_number)
    )
    number = connection.execute(bump).scalar()
    if number is None:
        # No row yet. The migration seeds it, but code must not depend on that: create
        # it if absent (a concurrent creator may win the race, which is fine), then bump.
        connection.execute(
            postgresql_insert(counter).values(name=TICKET_COUNTER, last_number=0).on_conflict_do_nothing()
        )
        number = connection.execute(bump).scalar()
    return number


@event.listens_for(Ticket, "before_insert")
def _prepare_new_ticket(mapper, connection, ticket: Ticket) -> None:
    """Gives every new ticket its number, so no code path can create one without, and
    keeps one rule true: a ticket that is not New has been triaged. (Tickets are
    created New, and only triage moves them on.)"""
    if ticket.number is None:
        ticket.number = allocate_number(connection)
    if ticket.status != TicketStatus.NEW and ticket.triaged_at is None:
        ticket.triaged_at = datetime.now(timezone.utc)


class BankHolidayCache(SQLModel, table=True):
    """The gov.uk bank holidays last fetched for one region (app/bank_holidays.py), so the business-day maths reads
    the database and never the network. `dates` is ISO dates separated by commas. A failed fetch leaves the row alone;
    `fetched_at` is the last good fetch, and how stale it is says how long fetching has been failing."""

    region: str = Field(primary_key=True)
    dates: str = Field(default="")
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class AnonymisedRequester(SQLModel, table=True):
    """One requester anonymisation (app/anonymisation.py). `id` is the number in the placeholder ("Anonymised requester
    #7", anonymised-7@invalid). `address_hash` is a keyed one-way hash of the address that was asked about, never the
    address, so a repeat request can be recognised ("this address was anonymised before"). Each run gets its own id, so
    a person who comes back is not linked to the earlier placeholder."""

    __tablename__ = "anonymised_requester"

    id: Optional[int] = Field(default=None, primary_key=True)
    address_hash: str = Field(index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PendingBlobDelete(SQLModel, table=True):
    """A stored file to delete from storage after the database change that removed its last attachment row committed
    (app/anonymisation.py). Written in the same transaction as that change, so a delete that fails (storage down, no
    permission) is never forgotten: the recurring job `blob-cleanup` retries it, and the Data protection page shows
    how many are waiting."""

    __tablename__ = "pending_blob_delete"

    blob_key: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    last_error: Optional[str] = Field(default=None)


# The states of a MailboxChange (app/mailbox_changes.py). Plain strings, so a state is not a database enum.
MAILBOX_SCHEDULED, MAILBOX_APPLYING, MAILBOX_ACTIVE, MAILBOX_REMOVING = "scheduled", "applying", "active", "removing"
MAILBOX_ENDED, MAILBOX_FAILED, MAILBOX_CANCELLED = "ended", "failed", "cancelled"
MAILBOX_STATES = (
    MAILBOX_SCHEDULED, MAILBOX_APPLYING, MAILBOX_ACTIVE, MAILBOX_REMOVING, MAILBOX_ENDED, MAILBOX_FAILED, MAILBOX_CANCELLED,
)
MAILBOX_KINDS = ("forwarding", "full_access", "send_as")


class MailboxChange(SQLModel, table=True):
    """One scheduled change to a mailbox in Exchange (app/mailbox_changes.py): mail forwarding, Full access or Send As,
    from `starts_at` to `ends_at`. The ticket (always a Service Request) is the record people see; this row is what the worker
    acts on and is the source of truth for what Exchange should hold. Only app/mailbox_executor.py talks to Exchange.

    state: scheduled (waiting for starts_at, or for a retry of the start), applying (the worker is making the change now;
    a row left in applying or removing past `next_attempt_at` means the worker died mid-call and is picked up again),
    active (Exchange holds it, waiting for ends_at or a retry of the removal), removing, ended (removed), failed (a final
    failure that an agent must settle: Try again, Done by hand or Cancel) and cancelled. `attempts` counts the tries of the
    current step and is reset when the step succeeds. `last_error_category` is the executor's outcome word and `last_error`
    the raw Exchange text, which only ever goes in an internal note, never to the requester. All times are UTC."""

    __tablename__ = "mailbox_change"
    __table_args__ = (one_of("mailbox_change", "kind", MAILBOX_KINDS), one_of("mailbox_change", "state", MAILBOX_STATES))

    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_id: int = Field(foreign_key="ticket.id", index=True)
    incident_ticket_id: Optional[int] = Field(default=None, foreign_key="ticket.id", index=True)  # raised when the removal failed finally
    kind: str  # one of MAILBOX_KINDS
    # Whose mailbox, and who it is shared with (forwarding: who the copy goes to). The object id is the Entra id checked again
    # when the change is made; the address is what Exchange is given and what people are shown.
    owner_object_id: Optional[str] = Field(default=None)
    owner_address: str
    target_object_id: Optional[str] = Field(default=None)
    target_address: str
    keep_copy: bool = Field(default=True, sa_column_kwargs={"server_default": text("true")})  # forwarding only: leave a copy in the owner's mailbox
    starts_at: datetime
    ends_at: datetime
    state: str = Field(default=MAILBOX_SCHEDULED, index=True)
    attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    next_attempt_at: Optional[datetime] = Field(default=None)
    last_error_category: Optional[str] = Field(default=None)
    last_error: Optional[str] = Field(default=None)
    last_found: Optional[str] = Field(default=None)  # what the read-back showed, for the internal note
    last_job_id: Optional[str] = Field(default=None)
    applied_at: Optional[datetime] = Field(default=None)
    removed_at: Optional[datetime] = Field(default=None)
    # The "it has started" notice sent to the requester (a Message id, no foreign key: only a pointer). The Teams copy of that one
    # notice carries a Stop now button (app/teams.py requester_message_post, #454).
    started_message_id: Optional[int] = Field(default=None)
    # The display names the two people were chosen with (the people picker or the Entra lookup), so an email names someone who has
    # no account; null on a change made before this, which falls back to the account's name and then the address (#536).
    owner_name: Optional[str] = Field(default=None)
    target_name: Optional[str] = Field(default=None)
    # When the "started" and the "stopped" emails of this change were sent. Changes on one request that start or end together share
    # one email per person, sent when the last of them has settled; these say which have been told (#536).
    started_notified_at: Optional[datetime] = Field(default=None)
    stopped_notified_at: Optional[datetime] = Field(default=None)
    created_by: str  # the email of the person (or "system") who asked for it
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
