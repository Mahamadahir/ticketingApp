"""Admin-editable settings. Values are stored as text in the setting table; this
module declares which keys exist, what they mean and their defaults, so a value
that was never set still has a sensible answer and the admin page knows what to
show. Values marked TBC in docs/plan.md live here, never in code."""

import re
from dataclasses import dataclass
from typing import Optional

from sqlmodel import Session

from app.models import Setting


@dataclass(frozen=True)
class SettingDef:
    key: str
    label: str
    kind: str  # "team": a team id, empty for none; "minutes": a whole number; "percent": 1 to 99; "vote_percent": 1 to 100; "flag": on or off; "count": a whole number, 1 to 1000; "hour": a whole number, 0 to 23; "clock": a time of day written 09:00 or 17:30; "time_zone": an IANA time zone name, blank for the default; "email": one email address, blank for none; "domains": email domains separated by commas or spaces, blank for none; "emails": a list of email addresses separated by commas or spaces, blank for none; "region": one of england-and-wales, scotland, northern-ireland; "dates": a list of dates (2026-12-25, separated by commas or spaces), blank for none; "off_minutes": a whole number of minutes, 0 is off; "off_days": a whole number of days, 0 to 3650, 0 is off; "days": a whole number of days, 1 to 3650, blank for not tracked; "regex": a regular expression with the named groups the setting says; "reaction_map": reaction=positive|negative|neutral pairs separated by commas; "words": words or short phrases separated by commas, blank for none; "ticket_type": incident, service_request or problem; "level": low, medium or high; "note": a line of text that cannot be blank
    description: str
    default: str = ""
    group: str = ""  # one of GROUP_KEYS: the group of the Settings page this belongs to, declared with the setting (a test fails if it is missing)

    @property
    def has_default(self) -> bool:
        """A setting whose default is blank has no default to go back to (Reset leaves it alone)."""
        return self.default != ""

    @property
    def unit(self) -> str:
        """The unit shown after the input: a trailing "(minutes)" of the label, else what the kind implies."""
        match = _TRAILING_UNIT.search(self.label)
        if match:
            return "%" if match.group(1) == "percent" else match.group(1)
        return {"minutes": "minutes", "off_minutes": "minutes", "off_days": "days", "days": "days", "percent": "%", "vote_percent": "%"}.get(self.kind, "")

    @property
    def is_number(self) -> bool:
        """A whole number or a time of day: the input is short (about ten characters) with its unit beside it, not the width of the panel."""
        return self.kind in NUMBER_KINDS

    @property
    def display_label(self) -> str:
        """The label without its trailing unit, which is shown after the input instead."""
        return _TRAILING_UNIT.sub("", self.label)


NUMBER_KINDS = frozenset({"minutes", "off_minutes", "off_days", "days", "count", "hour", "percent", "vote_percent", "clock"})

_TRAILING_UNIT = re.compile(r"\s*\((minutes|seconds|hours|days|MB|MB in all|characters|attempts|codes|percent|HH:MM|0 to 23)\)$")

GROUP_SERVICE = "service-levels"
GROUP_RESOLVING = "resolving-and-closing"
GROUP_MSP = "msp"
GROUP_MAIL = "mail"
GROUP_TEAMS = "teams"
GROUP_APPROVALS = "approvals"
GROUP_NOTIFICATIONS = "notifications"
GROUP_PORTAL = "portal-and-uploads"
GROUP_SIGN_IN = "sign-in-and-sessions"
GROUP_DATA = "data-protection-and-reports"
GROUP_TICKET_PAGE = "ticket-page"
GROUP_MAILBOX = "mailbox-changes"
GROUP_OTHER = "other"

# The groups of the Settings page, in the order shown: (key, title, one line under the title).
GROUPS: tuple[tuple[str, str, str], ...] = (
    (GROUP_SERVICE, "Service levels", "Response and resolution targets per priority, when a ticket counts as at risk, and the due-date lead times. Changing a target never rewrites existing tickets."),
    (GROUP_RESOLVING, "Resolving and closing", "What happens after a ticket is resolved, chasing requesters who have gone quiet, and bulk resolve."),
    (GROUP_MSP, "MSP", "The managed service provider: where tickets go, the evening handoff, business hours, bank holidays and how its mail is read."),
    (GROUP_MAIL, "Mail", "Inbound mail limits, the automatic email cap and the mail subscription."),
    (GROUP_TEAMS, "Teams", "The Teams bot: when copies wait, how long a question waits and the flood guard."),
    (GROUP_APPROVALS, "Approvals", "Approval links, the default pass share and reminders."),
    (GROUP_NOTIFICATIONS, "Notifications", "What requesters are told, and when an unread bell notification also goes to Teams."),
    (GROUP_PORTAL, "Portal and uploads", "What requesters and agents can attach."),
    (GROUP_SIGN_IN, "Sign-in and sessions", "Idle time, session length, emergency passwords and linking another account."),
    (GROUP_DATA, "Data protection and reports", "Limits on reports and on the subject access export."),
    (GROUP_TICKET_PAGE, "Ticket page", "How the agent ticket page shows who else has the ticket open, and how long a deleted note is kept."),
    (GROUP_MAILBOX, "Mailbox changes", "Scheduled mail forwarding and mailbox access: how often the worker looks for changes that are due, and how a failed attempt is retried."),
    (GROUP_OTHER, "Other", "Settings that belong with none of the groups above."),
)

# A rule that every setting of a group shares, said once under the group's title instead of in each setting's help (#466). Declared here with the
# groups; a group with no entry has none. The setting's own help keeps only what is different about it.
GROUP_LEDES: dict[str, str] = {
    GROUP_SERVICE: (
        "For the P1 to P4 and service request targets: a target is how long a ticket may wait before it breaches. The clock runs 24/7 and stops while the ticket is Awaiting user "
        "(a Due date never moves because of the wait). Some values here are placeholders, not yet agreed. "
        "A blank target is not tracked."
    ),
    GROUP_NOTIFICATIONS: "The two retention periods (keep dismissed, delete after) are placeholders until confirmed with the data protection lead.",
    GROUP_MAILBOX: "Some values here are placeholders, not yet agreed or proved on staging.",
    GROUP_RESOLVING: "Some values here are placeholders, not yet agreed.",
    GROUP_MSP: "Some values here are placeholders, not yet agreed.",
    GROUP_MAIL: "Some values here are placeholders, not yet agreed or proved on staging.",
    GROUP_TEAMS: "Some values here are placeholders, not yet agreed.",
    GROUP_APPROVALS: "Some values here are placeholders, not yet agreed.",
    GROUP_PORTAL: "Some values here are placeholders, not yet agreed.",
    GROUP_SIGN_IN: "Some values here are placeholders, not yet agreed.",
    GROUP_DATA: "Some values here are placeholders, not yet agreed.",
    GROUP_TICKET_PAGE: "The deleted-note period is a placeholder until confirmed with the data protection lead.",
    GROUP_OTHER: "Some values here are placeholders, not yet agreed.",
}
GROUP_KEYS = tuple(key for key, _title, _text in GROUPS)


DEFAULT_TRIAGE_TEAM = "default_triage_team_id"
TELL_REQUESTER_RAISED_FOR = "tell_requester_when_raised_for_them"
APPROVAL_LINK_MINUTES = "approval_link_minutes"
FEEDBACK_LINK_MINUTES = "feedback_link_minutes"
TEAMS_UNREAD_MINUTES = "teams_unread_minutes"
NOTIFICATION_KEEP_DISMISSED_DAYS = "notification_keep_dismissed_days"
NOTIFICATION_DELETE_AFTER_DAYS = "notification_delete_after_days"
MIN_NOTIFICATION_DELETE_DAYS = 7  # the age limit is never set shorter than a week
AUTOMATIC_EMAIL_CAP = "automatic_email_cap_per_ticket"
SPLIT_EMAIL_ENABLED = "split_email_enabled"
MERGE_EMAIL_ENABLED = "merge_email_enabled"
FORWARD_JOIN_EMAIL_ENABLED = "forward_join_email_enabled"
FORWARD_RESOLVED_ENABLED = "forward_resolved_enabled"
FORWARD_RESOLVED_WORDS = "forward_resolved_words"
FORWARD_RESOLVED_TRAINING_WORDS = "forward_resolved_training_words"
FORWARD_RESOLVED_TYPE = "forward_resolved_type"
FORWARD_RESOLVED_IMPACT = "forward_resolved_impact"
FORWARD_RESOLVED_URGENCY = "forward_resolved_urgency"
FORWARD_RESOLVED_NOTE = "forward_resolved_note"
INBOUND_MAX_PER_SENDER_HOUR = "inbound_max_per_sender_hour"
INBOUND_MAX_ATTACHMENTS = "inbound_max_attachments"
INBOUND_MAX_CC = "inbound_max_cc"
ACCEPTED_DOMAINS = "accepted_domains"
TEAMS_MAX_PER_PERSON_HOUR = "teams_max_per_person_hour"
TEAMS_HOLD_WHILE_ACTIVE_MINUTES = "teams_hold_while_active_minutes"
TEAMS_PENDING_CHOICE_HOURS = "teams_pending_choice_hours"
TEAMS_OFFER_RESOLVED_DAYS = "teams_offer_resolved_days"
TEAMS_REPLY_EMAIL_FALLBACK_MINUTES = "teams_reply_email_fallback_minutes"
MAX_TEAMS_REPLY_FALLBACK_MINUTES = 240  # the most the setting may be
REACTION_SENTIMENTS = "reaction_sentiments"
REPLY_ATTACH_MAX_MB = "reply_attach_max_mb"
REQUESTER_UPLOAD_TOTAL_MB = "requester_upload_total_mb"
REPLY_HELD_FILE_HOURS = "reply_held_file_hours"
SLA_AT_RISK_PERCENT = "sla_at_risk_percent"
SR_FIRST_RESPONSE_MINUTES = "sr_first_response_minutes"  # service request targets (#420): what a kind of request falls back to
SR_FULFILMENT_DAYS = "sr_fulfilment_days"
PROBLEM_REVIEW_DAYS = "problem_review_days"  # a problem's Next review date (#424): how far ahead it is first set and what a review is prefilled with
PROBLEM_REVIEW_MAX_DAYS = "problem_review_max_days"  # the furthest ahead an agent may set the next review
REPORT_MAX_DAYS = "report_max_days"
SUBJECT_ACCESS_MAX_MB = "subject_access_max_mb"
GRAPH_SUBSCRIPTION_MINUTES = "graph_subscription_minutes"
GRAPH_RENEW_MARGIN_MINUTES = "graph_renew_margin_minutes"
MAIL_BACKFILL_DAYS = "mail_backfill_days"
MAILBOX_CHANGES_MINUTES = "mailbox_changes_poll_minutes"  # how often the mailbox-changes job looks for due changes (#307)
MAILBOX_CHANGE_MAX_ATTEMPTS = "mailbox_change_max_attempts"
MAILBOX_CHANGE_RETRY_MINUTES = "mailbox_change_retry_minutes"
MAILBOX_CHANGE_LEASE_MINUTES = "mailbox_change_lease_minutes"
MAILBOX_CHANGE_MAX_DAYS = "mailbox_change_max_days"  # the longest a person may ask for a mailbox change to last (#309)
MAILBOX_TARGET_BLOCKLIST = "mailbox_target_blocklist"  # addresses that can never be the other person of a mailbox change (#309)
EMAIL_REACTIONS_MINUTES = "email_reactions_poll_minutes"  # how often the Outlook reactions job reads Sent Items (#299)
EMAIL_REACTIONS_BACKFILL_DAYS = "email_reactions_backfill_days"
# Ticket presence (issue #246, app/ticket_presence.py)
PRESENCE_CHECK_IN_SECONDS = "ticket_presence_check_in_seconds"
PRESENCE_GONE_AFTER_SECONDS = "ticket_presence_gone_after_seconds"
NOTE_KEEP_DELETED_DAYS = "note_keep_deleted_days"
JOB_LEASE_MINUTES = "scheduled_job_lease_minutes"
JOB_RETRY_MINUTES = "scheduled_job_retry_minutes"
JOB_LATE_MINUTES = "scheduled_job_late_minutes"
JOB_RUN_KEEP_DAYS = "job_run_keep_days"
PRESENCE_RETRY_MINUTES = "presence_retry_minutes"
ENTRA_CHECK_TIME = "entra_check_time"
SESSION_IDLE_MINUTES = "session_idle_minutes"
SESSION_MAX_DAYS = "session_max_days"
BREAK_GLASS_IDLE_MINUTES = "break_glass_idle_minutes"
SESSION_KEEP_DAYS = "session_keep_days"
EMERGENCY_PASSWORD_MIN_LENGTH = "emergency_password_min_length"
LINK_CODE_MINUTES = "link_code_minutes"
LINK_CODE_ATTEMPTS = "link_code_attempts"
LINK_CODE_PER_USER_HOUR = "link_code_requests_per_user_hour"
LINK_CODE_PER_ADDRESS_HOUR = "link_code_requests_per_address_hour"
APPROVAL_DEFAULT_PASS_PERCENT = "approval_default_pass_percent"
APPROVAL_REMINDERS_ENABLED = "approval_reminders_enabled"
APPROVAL_REMIND_AFTER_DAYS = "approval_remind_after_days"
APPROVAL_REMIND_EVERY_DAYS = "approval_remind_every_days"
APPROVAL_MAX_REMINDERS = "approval_max_reminders"
APPROVAL_ESCALATE_AFTER_DAYS = "approval_escalate_after_days"
AUTO_CLOSE_ENABLED = "auto_close_enabled"
AUTO_CLOSE_AFTER_DAYS = "auto_close_after_days"
CHASE_ENABLED = "chase_enabled"
ACTIVITY_GROUP_MINUTES = "activity_group_minutes"
CHASE_AFTER_DAYS = "chase_after_days"
CHASE_RESOLVE_AFTER_DAYS = "chase_resolve_after_days"
ACKNOWLEDGED_WAIT_RESOLVE_DAYS = "acknowledged_wait_resolve_days"
BULK_RESOLVE_MAX = "bulk_resolve_max_tickets"
MAX_SUB_TICKETS = "max_sub_tickets"  # shared by manual splitting and automatic sub-requests
REQUIRED_BY_LEAD_DAYS = "required_by_lead_days"  # the queue lead time when a request type has none of its own
DUE_DAYS_BEFORE_REQUIRED_BY = "due_days_before_required_by"
SCHEDULED_MORNING_HOUR = "scheduled_morning_hour"
DEFAULT_TIME_ZONE = "default_time_zone"
TIME_ZONE_REFRESH_DAYS = "time_zone_refresh_days"
TIME_ZONE_RETRY_HOURS = "time_zone_retry_hours"
MSP_SUBJECT_PATTERN_DEFAULT = (
    r"(?i)^\s*(?:(?:re|fw|fwd)\s*:\s*)*Ticket\s?#(?P<number>\d+)\s*/\s*(?P<title>.+?)\s+--\s+has been\s+(?P<action>[a-z][a-z ]*?)\s*$"
)
MSP_ADDRESS = "msp_address"
MSP_HANDOFF_HOUR = "msp_handoff_hour"
MSP_BUSINESS_MORNING_HOUR = "msp_business_morning_hour"
MSP_BANK_HOLIDAYS = "msp_bank_holidays"
BANK_HOLIDAY_REGION = "bank_holiday_region"
BANK_HOLIDAY_FAIL_DAYS = "bank_holiday_fail_days"
MSP_HANDOFF_WARN_MINUTES = "msp_handoff_warn_minutes"
MSP_BUSINESS_START = "msp_business_start"
MSP_BUSINESS_END = "msp_business_end"
MSP_ATTACH_MAX_MB = "msp_attach_max_mb"
MSP_SUBJECT_PATTERN = "msp_subject_pattern"
MSP_ACK_MATCH_DAYS = "msp_ack_match_days"
MSP_ACK_ALERT_MINUTES = "msp_ack_alert_minutes"

# PLACEHOLDER SLA targets, in minutes on a 24/7 clock, until the real ones are agreed
# (TBC in docs/plan.md). They are settings, changed under Admin > Settings; a blank
# value means that target is not tracked.
_SLA_PLACEHOLDERS = {
    "p1": (15, 240),
    "p2": (60, 480),
    "p3": (240, 4320),
    "p4": (480, 10080),
}


def sla_key(priority: str, which: str) -> str:
    """The setting key for a target, e.g. sla_p1_first_response_minutes."""
    return f"sla_{priority}_{which}_minutes"


def _sla_definitions() -> dict[str, SettingDef]:
    definitions = {}
    for priority, (first, resolution) in _SLA_PLACEHOLDERS.items():
        for which, label, default in (
            ("first_response", "first response", first),
            ("resolution", "resolution", resolution),
        ):
            key = sla_key(priority, which)
            definitions[key] = SettingDef(
                key=key,
                label=f"{priority.upper()} {label} target (minutes)",
                kind="minutes",
                group=GROUP_SERVICE,
                description=f"How long a {priority.upper()} ticket may wait for its {label}.",
                default=str(default),
            )
    return definitions


REGISTRY: dict[str, SettingDef] = {
    DEFAULT_TRIAGE_TEAM: SettingDef(
        key=DEFAULT_TRIAGE_TEAM,
        group=GROUP_OTHER,
        label="Default triage team",
        kind="team",
        description=(
            "New tickets arrive in this team's queue until someone triages them. "
            "Also where an 'Other' category sends a ticket if the category has no team of its own."
        ),
    ),
    **_sla_definitions(),
    TELL_REQUESTER_RAISED_FOR: SettingDef(
        key=TELL_REQUESTER_RAISED_FOR,
        group=GROUP_NOTIFICATIONS,
        label="Tell the requester when an agent raises a ticket for them",
        kind="flag",
        description="On: the requester is emailed that a ticket was raised for them. They can turn it off for themselves.",
        default="on",
    ),
    TEAMS_UNREAD_MINUTES: SettingDef(
        key=TEAMS_UNREAD_MINUTES,
        group=GROUP_NOTIFICATIONS,
        label="Unread notifications are also sent to Teams after (minutes)",
        kind="minutes",
        description="Unread this long, a notification also goes to Teams (if on for that event). Default for people with none set.",
        default="5",
    ),
    NOTIFICATION_KEEP_DISMISSED_DAYS: SettingDef(
        key=NOTIFICATION_KEEP_DISMISSED_DAYS,
        group=GROUP_NOTIFICATIONS,
        label="Keep dismissed notifications for (days)",
        kind="count",
        description=(
            "A notification a person dismisses is hidden at once but kept for this long so they can Undo it; a daily job then "
            "deletes it for good."
        ),
        default="1",
    ),
    NOTIFICATION_DELETE_AFTER_DAYS: SettingDef(
        key=NOTIFICATION_DELETE_AFTER_DAYS,
        group=GROUP_NOTIFICATIONS,
        label="Delete notifications after (days)",
        kind="count",
        description=(
            "A daily job deletes every notification this long after it was created, read, unread or dismissed. At least 7, and "
            "never less than the number of days dismissed notifications are kept."
        ),
        default="180",
    ),
    TEAMS_HOLD_WHILE_ACTIVE_MINUTES: SettingDef(
        key=TEAMS_HOLD_WHILE_ACTIVE_MINUTES,
        group=GROUP_TEAMS,
        label="Teams copies wait while the person is active in the app (minutes)",
        kind="off_minutes",
        description="Teams copies wait while the person used the web app this recently; their own delay still applies. 0: off.",
        default="5",
    ),
    TEAMS_PENDING_CHOICE_HOURS: SettingDef(
        key=TEAMS_PENDING_CHOICE_HOURS,
        group=GROUP_TEAMS,
        label="Teams intake: how long a question about which request a message is for waits (hours)",
        kind="count",
        description=(
            "When the bot asks which request a message belongs to and the person never answers, the question and any files "
            "sent with the message are dropped after this long, and the files are deleted from storage."
        ),
        default="24",
    ),
    TEAMS_OFFER_RESOLVED_DAYS: SettingDef(
        key=TEAMS_OFFER_RESOLVED_DAYS,
        group=GROUP_TEAMS,
        label="Teams intake: offer requests resolved within (days)",
        kind="off_days",
        description=(
            "With no open request, the bot offers ones resolved this recently (adding reopens). 0: never offers, unless the "
            "message names one. A shorter auto-close wins."
        ),
        default="2",
    ),
    TEAMS_REPLY_EMAIL_FALLBACK_MINUTES: SettingDef(
        key=TEAMS_REPLY_EMAIL_FALLBACK_MINUTES,
        group=GROUP_TEAMS,
        label="Teams reply: send by email instead after (minutes)",
        kind="count",
        description="Failing Teams replies are retried, doubling the wait; past this many minutes in total, they are emailed. 1 to 240.",
        default="15",
    ),
    REPLY_ATTACH_MAX_MB: SettingDef(
        key=REPLY_ATTACH_MAX_MB,
        group=GROUP_PORTAL,
        label="Agent replies: most attachments on one email to the requester (MB in all)",
        kind="count",
        description="A message over this is refused at preview. Values above 2 are treated as 2, the email limit.",
        default="2",
    ),
    REQUESTER_UPLOAD_TOTAL_MB: SettingDef(
        key=REQUESTER_UPLOAD_TOTAL_MB,
        group=GROUP_PORTAL,
        label="Portal: most files a requester can add to one reply or new request (MB in all)",
        kind="count",
        description="Total for one reply or new request. Each file is also limited to 10 MB. Does not apply to agents.",
        default="25",
    ),
    REPLY_HELD_FILE_HOURS: SettingDef(
        key=REPLY_HELD_FILE_HOURS,
        group=GROUP_PORTAL,
        label="Agent replies: how long files wait for the preview to be confirmed (hours)",
        kind="count",
        description=(
            "Files chosen for an email are kept while the agent checks the preview. If it is never confirmed they are dropped "
            "after this long and deleted from storage."
        ),
        default="24",
    ),
    APPROVAL_LINK_MINUTES: SettingDef(
        key=APPROVAL_LINK_MINUTES,
        group=GROUP_APPROVALS,
        label="How long an emailed approve/decline link works (minutes)",
        kind="minutes",
        description=(
            "Approvers get a link that opens a page where they approve or decline. After this long "
            "the link stops working and they use the portal instead. 20160 is 14 days."
        ),
        default="20160",
    ),
    FEEDBACK_LINK_MINUTES: SettingDef(
        key=FEEDBACK_LINK_MINUTES,
        group=GROUP_RESOLVING,
        label="How long the emailed feedback link works (minutes)",
        kind="minutes",
        description=(
            "The resolution email carries a link where the requester rates how the ticket was handled. It works once, and stops "
            "working after this long. 43200 is 30 days."
        ),
        default="43200",
    ),
    AUTOMATIC_EMAIL_CAP: SettingDef(
        key=AUTOMATIC_EMAIL_CAP,
        group=GROUP_MAIL,
        label="Automatic emails to one ticket's requester, at most per day",
        kind="count",
        description=(
            "Stops a mail loop: automatic emails (approval decisions, 'a ticket was raised for you', the receipt, the chase 'is "
            "this still an issue?') to the same ticket are held back once this many have gone in the last 24 hours. Agent "
            "replies are never counted."
        ),
        default="10",
    ),
    SPLIT_EMAIL_ENABLED: SettingDef(
        key=SPLIT_EMAIL_ENABLED,
        group=GROUP_MAIL,
        label="Split: email the requester when a ticket is split",
        kind="flag",
        description=(
            "On: splitting a ticket emails its requester (copying the followers) to say the request has become separate tickets, "
            "listing each new reference and subject. It goes out even before the ticket is triaged, and counts towards the "
            "automatic email limit above. The wording is under Admin > Email templates (Split notice). Off: nothing is sent."
        ),
        default="on",
    ),
    MERGE_EMAIL_ENABLED: SettingDef(
        key=MERGE_EMAIL_ENABLED,
        group=GROUP_MAIL,
        label="Merge: email the requester when their ticket is merged",
        kind="flag",
        description="On: merged requesters are emailed, even before triage (counts to the email limit). Off: no email.",
        default="on",
    ),
    FORWARD_JOIN_EMAIL_ENABLED: SettingDef(
        key=FORWARD_JOIN_EMAIL_ENABLED,
        group=GROUP_MAIL,
        label="Forwards: email a forwarder whose forward joined an existing ticket",
        kind="flag",
        description=(
            "On: when someone forwards an email with nothing typed above it and that same email is already an open ticket, the "
            "forward joins that ticket (the forwarder follows it) and the forwarder is emailed \"This was already logged as ...\". "
            "It counts towards the automatic email limit above. The wording is under Admin > Email templates (Forward already "
            "logged). Off: the forward still joins the ticket, but nobody is emailed."
        ),
        default="on",
    ),
    FORWARD_RESOLVED_ENABLED: SettingDef(
        key=FORWARD_RESOLVED_ENABLED,
        group=GROUP_MAIL,
        label="Logging a finished job: let an agent forward an email to log it as already resolved",
        kind="flag",
        description="On: an agent's forward starting \"Resolved - <category>\" logs it resolved for the original sender. No emails.",
        default="on",
    ),
    FORWARD_RESOLVED_WORDS: SettingDef(
        key=FORWARD_RESOLVED_WORDS,
        group=GROUP_MAIL,
        label="Logging a finished job: trigger words",
        kind="words",
        description=(
            "The first line of the agent's words must start with one of these as a whole word (capitals do not matter), "
            "followed by the category. Separate them with commas. Blank means no word starts it."
        ),
        default="resolved, done, sorted, fixed, completed",
    ),
    FORWARD_RESOLVED_TRAINING_WORDS: SettingDef(
        key=FORWARD_RESOLVED_TRAINING_WORDS,
        group=GROUP_MAIL,
        label="Logging a finished job: training words",
        kind="words",
        description=(
            "A line of the agent's notes that is only one of these words (capitals and punctuation do not matter) ticks \"Training "
            "would help\" on the resolved ticket, and the line is left out of the notes. It must be the whole line, and it is never "
            "read from the first line. Separate the words with commas. Blank means no word ticks it."
        ),
        default="Training",
    ),
    FORWARD_RESOLVED_TYPE: SettingDef(
        key=FORWARD_RESOLVED_TYPE,
        group=GROUP_MAIL,
        label="Logging a finished job: ticket type",
        kind="ticket_type",
        description="The type given to the ticket when it is triaged: incident, service_request or problem.",
        default="incident",
    ),
    FORWARD_RESOLVED_IMPACT: SettingDef(
        key=FORWARD_RESOLVED_IMPACT,
        group=GROUP_MAIL,
        label="Logging a finished job: impact",
        kind="level",
        description="The impact given to the ticket when it is triaged: low, medium or high.",
        default="low",
    ),
    FORWARD_RESOLVED_URGENCY: SettingDef(
        key=FORWARD_RESOLVED_URGENCY,
        group=GROUP_MAIL,
        label="Logging a finished job: urgency",
        kind="level",
        description="The urgency given to the ticket when it is triaged: low, medium or high.",
        default="low",
    ),
    FORWARD_RESOLVED_NOTE: SettingDef(
        key=FORWARD_RESOLVED_NOTE,
        group=GROUP_MAIL,
        label="Logging a finished job: resolution note when the agent wrote none",
        kind="note",
        description="Used as the resolution notes when nothing is written below the category. {agent} becomes the agent's name.",
        default="Resolved by {agent} on request; logged by forwarding the original email.",
    ),
    INBOUND_MAX_PER_SENDER_HOUR: SettingDef(
        key=INBOUND_MAX_PER_SENDER_HOUR,
        group=GROUP_MAIL,
        label="Inbound mail: most tickets and replies from one sender in an hour",
        kind="count",
        description=(
            "Stops a mail loop: once one sender has made this many tickets and replies in the last hour, their further mail is "
            "set aside (shown under Mail intake) and makes nothing. Set it high rather than off."
        ),
        default="30",
    ),
    INBOUND_MAX_ATTACHMENTS: SettingDef(
        key=INBOUND_MAX_ATTACHMENTS,
        group=GROUP_MAIL,
        label="Inbound mail: most attachments kept from one email",
        kind="count",
        description="Files beyond this many on one email are not kept; the ticket notes which were skipped.",
        default="20",
    ),
    INBOUND_MAX_CC: SettingDef(
        key=INBOUND_MAX_CC,
        group=GROUP_MAIL,
        label="Inbound mail: most To and Cc addresses made followers from one email",
        kind="count",
        description="To and Cc addresses (To first) that follow a ticket an email opens. Not the sender, shared mailbox or never-follow.",
        default="10",
    ),
    ACCEPTED_DOMAINS: SettingDef(
        key=ACCEPTED_DOMAINS,
        group=GROUP_MAIL,
        label="Inbound mail: the organisation's own email domains",
        kind="domains",
        description=(
            "Domains, separated by commas or spaces, that count as inside the organisation when Exchange's own verdict is the "
            "only proof of who sent a mail (used for forwards, and only when Exchange did not stamp the mail as internal). "
            "Blank means the domain of the shared mailbox."
        ),
        default="",
    ),
    TEAMS_MAX_PER_PERSON_HOUR: SettingDef(
        key=TEAMS_MAX_PER_PERSON_HOUR,
        group=GROUP_TEAMS,
        label="Teams intake: most tickets and replies from one person in an hour",
        kind="count",
        description=(
            "Once one person has made this many tickets and replies by messaging the bot in the last hour, their further "
            "messages make nothing (the bot says so once a minute at most). Set it high rather than off."
        ),
        default="30",
    ),
    GRAPH_SUBSCRIPTION_MINUTES: SettingDef(
        key=GRAPH_SUBSCRIPTION_MINUTES,
        group=GROUP_MAIL,
        label="Mail subscription lifetime when created or renewed (minutes)",
        kind="minutes",
        description=(
            "How far ahead the worker asks Microsoft to extend the mailbox subscription each time. Graph allows at most 10070 "
            "minutes for mail (a larger number is cut to that)."
        ),
        default="10000",
    ),
    GRAPH_RENEW_MARGIN_MINUTES: SettingDef(
        key=GRAPH_RENEW_MARGIN_MINUTES,
        group=GROUP_MAIL,
        label="Renew the mail subscription when this little time is left (minutes)",
        kind="minutes",
        description=(
            "The worker renews the subscription once less than this is left, and /health warns below it. "
            "1440 is 24 hours: a worker outage of a day still leaves the subscription alive."
        ),
        default="1440",
    ),
    MAIL_BACKFILL_DAYS: SettingDef(
        key=MAIL_BACKFILL_DAYS,
        group=GROUP_MAIL,
        label="Mail catch-up: how many days back a restarted sync looks",
        kind="count",
        description="Used only if Microsoft loses the catch-up's place. The first run never looks back.",
        default="3",
    ),
    MAILBOX_CHANGES_MINUTES: SettingDef(
        key=MAILBOX_CHANGES_MINUTES,
        group=GROUP_MAILBOX,
        label="Mailbox changes: how often the worker looks for due changes (minutes)",
        kind="minutes",
        description=(
            "How often the worker looks for a mailbox change whose start or end time has come (or one waiting to be tried again). "
            "A change starts or ends within about this long after its time."
        ),
        default="5",
    ),
    MAILBOX_CHANGE_MAX_ATTEMPTS: SettingDef(
        key=MAILBOX_CHANGE_MAX_ATTEMPTS,
        group=GROUP_MAILBOX,
        label="Mailbox changes: attempts before a change is given up (attempts)",
        kind="count",
        description=(
            "How many times the worker tries a start or a removal that fails with a temporary error before it gives up and hands "
            "the ticket to the team. A permanent error is final at once. Nothing is shown to the requester while retries are "
            "pending."
        ),
        default="3",
    ),
    MAILBOX_CHANGE_LEASE_MINUTES: SettingDef(
        key=MAILBOX_CHANGE_LEASE_MINUTES,
        group=GROUP_MAILBOX,
        label="Mailbox changes: how long one change may be in the hands of the worker (minutes)",
        kind="minutes",
        description="Keep above the 10-minute Exchange timeout, with a margin. A dead worker's change is retried after it.",
        default="15",
    ),
    MAILBOX_CHANGE_RETRY_MINUTES: SettingDef(
        key=MAILBOX_CHANGE_RETRY_MINUTES,
        group=GROUP_MAILBOX,
        label="Mailbox changes: wait before trying a failed attempt again (minutes)",
        kind="minutes",
        description=(
            "After a temporary failure the same attempt waits this long, and a little longer each time (this long times the number "
            "of attempts made so far)."
        ),
        default="10",
    ),
    MAILBOX_CHANGE_MAX_DAYS: SettingDef(
        key=MAILBOX_CHANGE_MAX_DAYS,
        group=GROUP_MAILBOX,
        label="Mailbox changes: longest a request may last (days)",
        kind="count",
        description=(
            "The portal refuses a request to forward mail (or share a mailbox) for longer than this, counted from its start to "
            "its end. 365 covers maternity leave."
        ),
        default="365",
    ),
    MAILBOX_TARGET_BLOCKLIST: SettingDef(
        key=MAILBOX_TARGET_BLOCKLIST,
        group=GROUP_MAILBOX,
        label="Mailbox changes: addresses nobody may forward mail to",
        kind="emails",
        description=(
            "Email addresses, separated by commas or spaces, that the portal refuses as the other person of a mailbox change. For "
            "mailboxes hidden from the address book that the people picker cannot hide by itself, such as break-glass and service "
            "accounts. Blank means none."
        ),
        default="",
    ),
    EMAIL_REACTIONS_MINUTES: SettingDef(
        key=EMAIL_REACTIONS_MINUTES,
        group=GROUP_MAIL,
        label="Outlook reactions: how often Sent Items is read (minutes)",
        kind="minutes",
        description=(
            "How often the worker looks at the shared mailbox's Sent Items for reactions people made in Outlook to the emails "
            "the app sent. A reaction shows on the ticket within about this long."
        ),
        default="10",
    ),
    EMAIL_REACTIONS_BACKFILL_DAYS: SettingDef(
        key=EMAIL_REACTIONS_BACKFILL_DAYS,
        group=GROUP_MAIL,
        label="Outlook reactions: how many days of sent mail the first read looks at",
        kind="count",
        description=(
            "The first time the job runs (and if Microsoft discards its place) it reads sent mail from this many days back, so "
            "a reaction to an email sent just before the job was switched on is still found. Later runs carry on from where the "
            "last one stopped."
        ),
        default="14",
    ),
    JOB_LEASE_MINUTES: SettingDef(
        key=JOB_LEASE_MINUTES,
        group=GROUP_OTHER,
        label="Recurring jobs: how long a run may hold its job (minutes)",
        kind="minutes",
        description=(
            "A recurring job (auto-close, chase, reminders) is held by the worker that runs it. If that worker dies mid-run, "
            "the job is free to run again once this long has passed. Set it longer than the slowest job takes."
        ),
        default="10",
    ),
    ACTIVITY_GROUP_MINUTES: SettingDef(
        key=ACTIVITY_GROUP_MINUTES,
        group=GROUP_OTHER,
        label="Group activity steps within (minutes)",
        kind="minutes",
        description=(
            "Team activity folds an agent's steps on one ticket into one card while each is no more than this long after "
            "the one before. When several agents work one ticket within this time they share one card. Only the grouping "
            "changes, never what is recorded."
        ),
        default="30",
    ),
    JOB_RETRY_MINUTES: SettingDef(
        key=JOB_RETRY_MINUTES,
        group=GROUP_OTHER,
        label="Recurring jobs: wait before retrying a failed run (minutes)",
        kind="minutes",
        description="After a failure the job is tried again after this long, or at its next normal time if that is sooner.",
        default="5",
    ),
    JOB_RUN_KEEP_DAYS: SettingDef(
        key=JOB_RUN_KEEP_DAYS,
        group=GROUP_OTHER,
        label="Scheduled job history: days kept (days)",
        kind="count",
        description="A daily job deletes the record of a scheduled job run (Admin > Logs > Job runs) once it started more than this many days ago. Default 30.",
        default="30",
    ),
    JOB_LATE_MINUTES: SettingDef(
        key=JOB_LATE_MINUTES,
        group=GROUP_OTHER,
        label="Recurring jobs: how overdue counts as late (minutes)",
        kind="minutes",
        description=(
            "A job that starts this much after it was due (the worker was down, or a run overran) still "
            "runs once, and the audit log records that it was late."
        ),
        default="3",
    ),
    PRESENCE_CHECK_IN_SECONDS: SettingDef(
        key=PRESENCE_CHECK_IN_SECONDS,
        group=GROUP_TICKET_PAGE,
        label="Ticket presence: check-in interval (seconds)",
        kind="count",
        description="How often open ticket pages check who is there. Shorter means more requests. New pages only.",
        default="15",
    ),
    PRESENCE_GONE_AFTER_SECONDS: SettingDef(
        key=PRESENCE_GONE_AFTER_SECONDS,
        group=GROUP_TICKET_PAGE,
        label="Ticket presence: gone after (seconds)",
        kind="count",
        description="No check-in for this long hides them from the ticket page. Keep at least twice the interval.",
        default="45",
    ),
    NOTE_KEEP_DELETED_DAYS: SettingDef(
        key=NOTE_KEEP_DELETED_DAYS,
        group=GROUP_TICKET_PAGE,
        label="Keep deleted notes for (days)",
        kind="count",
        description=(
            "A note an agent deletes is hidden at once (from the thread, the portal, Team activity and search, with its files) "
            "but kept this long so it can be restored with Undo; a daily job then deletes it, and its files, for good."
        ),
        default="1",
    ),
    SESSION_IDLE_MINUTES: SettingDef(
        key=SESSION_IDLE_MINUTES,
        group=GROUP_SIGN_IN,
        label="Sign-in: idle timeout (minutes)",
        kind="minutes",
        description="A signed-in browser that makes no request for this long is signed out. Blank uses 480.",
        default="480",
    ),
    BREAK_GLASS_IDLE_MINUTES: SettingDef(
        key=BREAK_GLASS_IDLE_MINUTES,
        group=GROUP_SIGN_IN,
        label="Break-glass sign-in: idle timeout (minutes)",
        kind="minutes",
        description=(
            "A break-glass session (the emergency local super admins) that makes no request for this long is signed out. "
            "Shorter than the normal idle timeout on purpose. Blank uses 30."
        ),
        default="30",
    ),
    SESSION_MAX_DAYS: SettingDef(
        key=SESSION_MAX_DAYS,
        group=GROUP_SIGN_IN,
        label="Sign-in: longest a session can last (days)",
        kind="count",
        description="Even an active session ends this long after sign-in, and the person signs in again. More than 365 counts as 365.",
        default="14",
    ),
    EMERGENCY_PASSWORD_MIN_LENGTH: SettingDef(
        key=EMERGENCY_PASSWORD_MIN_LENGTH,
        group=GROUP_SIGN_IN,
        label="Emergency password: shortest allowed (characters)",
        kind="count",
        description=(
            "The least an agent's emergency password (outage mode) may have. Applies to passwords set from now on. The longest "
            "is 72 bytes, a limit of the hashing."
        ),
        default="14",
    ),
    LINK_CODE_MINUTES: SettingDef(
        key=LINK_CODE_MINUTES,
        group=GROUP_SIGN_IN,
        label="Link another account: minutes an emailed code stays valid (minutes)",
        kind="count",
        description="The 6-digit code emailed to prove a second address is yours (My settings > Link another account).",
        default="15",
    ),
    LINK_CODE_ATTEMPTS: SettingDef(
        key=LINK_CODE_ATTEMPTS,
        group=GROUP_SIGN_IN,
        label="Link another account: wrong tries allowed per emailed code (attempts)",
        kind="count",
        description="After this many wrong entries the code no longer works and a new one must be asked for.",
        default="5",
    ),
    LINK_CODE_PER_USER_HOUR: SettingDef(
        key=LINK_CODE_PER_USER_HOUR,
        group=GROUP_SIGN_IN,
        label="Link another account: codes one person may ask for per hour (codes)",
        kind="count",
        description="Stops anyone using the form to email many addresses.",
        default="5",
    ),
    LINK_CODE_PER_ADDRESS_HOUR: SettingDef(
        key=LINK_CODE_PER_ADDRESS_HOUR,
        group=GROUP_SIGN_IN,
        label="Link another account: codes one address may be sent per hour (codes)",
        kind="count",
        description="Across everyone, so one mailbox cannot be flooded.",
        default="3",
    ),
    SESSION_KEEP_DAYS: SettingDef(
        key=SESSION_KEEP_DAYS,
        group=GROUP_SIGN_IN,
        label="Sign-in: days to keep ended sessions (days)",
        kind="count",
        description="A daily job deletes the record of a session this long after it expired or was signed out.",
        default="30",
    ),
    PRESENCE_RETRY_MINUTES: SettingDef(
        key=PRESENCE_RETRY_MINUTES,
        group=GROUP_TEAMS,
        label="Out-of-office lookups: wait before retrying a person who could not be read (minutes)",
        kind="minutes",
        description=(
            "When Graph does not know a person or gives no reading for them, the presence job leaves them "
            "alone for this long before asking again. Default 60 (an hour; decided 3 Nov 2026)."
        ),
        default="60",
    ),
    ENTRA_CHECK_TIME: SettingDef(
        key=ENTRA_CHECK_TIME,
        group=GROUP_SIGN_IN,
        label="Entra account check: time of the nightly run (HH:MM)",
        kind="clock",
        description="Nightly, makes agents and super admins disabled or deleted in Entra inactive. Needs ENTRA_ACCOUNT_CHECK_ENABLED.",
        default="02:00",
    ),
    APPROVAL_DEFAULT_PASS_PERCENT: SettingDef(
        key=APPROVAL_DEFAULT_PASS_PERCENT,
        group=GROUP_APPROVALS,
        label="New request types: share of the group that must approve (percent)",
        kind="vote_percent",
        description="Pre-filled on the New request type form; each type keeps its own number.",
        default="51",
    ),
    APPROVAL_REMINDERS_ENABLED: SettingDef(
        key=APPROVAL_REMINDERS_ENABLED,
        group=GROUP_APPROVALS,
        label="Approval reminders: send them",
        kind="flag",
        description=(
            "On: an approver who has not answered a request is emailed a reminder (and, if the request goes "
            "unanswered for long enough, the super admins are told). Off until staging, like the other "
            "automations; switch it on once mail is proved there."
        ),
        default="off",
    ),
    APPROVAL_REMIND_AFTER_DAYS: SettingDef(
        key=APPROVAL_REMIND_AFTER_DAYS,
        group=GROUP_APPROVALS,
        label="Approval reminders: first reminder after (days)",
        kind="count",
        description="An approver who has not answered is first reminded this many days after the request was sent to them.",
        default="2",
    ),
    APPROVAL_REMIND_EVERY_DAYS: SettingDef(
        key=APPROVAL_REMIND_EVERY_DAYS,
        group=GROUP_APPROVALS,
        label="Approval reminders: repeat every (days)",
        kind="count",
        description=(
            "After the first reminder, an approver who still has not answered is reminded again this many days after the last "
            "one."
        ),
        default="2",
    ),
    APPROVAL_MAX_REMINDERS: SettingDef(
        key=APPROVAL_MAX_REMINDERS,
        group=GROUP_APPROVALS,
        label="Approval reminders: most reminders to one approver",
        kind="count",
        description="Each approver is reminded at most this many times about one request, then left alone.",
        default="3",
    ),
    APPROVAL_ESCALATE_AFTER_DAYS: SettingDef(
        key=APPROVAL_ESCALATE_AFTER_DAYS,
        group=GROUP_APPROVALS,
        label="Approval reminders: tell the super admins after (days)",
        kind="count",
        description=(
            "A request still waiting this many days after it was sent is brought to the super admins' attention in the bell, "
            "once. They can then waive it or chase the approvers."
        ),
        default="7",
    ),
    AUTO_CLOSE_ENABLED: SettingDef(
        key=AUTO_CLOSE_ENABLED,
        group=GROUP_RESOLVING,
        label="Auto-close: close old resolved tickets",
        kind="flag",
        description=(
            "On: a ticket that has stayed Resolved for the number of days below is closed automatically. "
            "Off until staging, like the other automations."
        ),
        default="off",
    ),
    AUTO_CLOSE_AFTER_DAYS: SettingDef(
        key=AUTO_CLOSE_AFTER_DAYS,
        group=GROUP_RESOLVING,
        label="Auto-close: close a resolved ticket after (days)",
        kind="count",
        description=(
            "A ticket Resolved for this many days is closed. A reopen or a reply before then keeps it open. The emailed reopen "
            "link works for the same time (it expires when the ticket auto-closes)."
        ),
        default="7",
    ),
    CHASE_ENABLED: SettingDef(
        key=CHASE_ENABLED,
        group=GROUP_RESOLVING,
        label="Chase: chase tickets waiting on the requester",
        kind="flag",
        description=(
            "On: a ticket in Awaiting user with no reply is chased with an email, and resolved automatically "
            "if there is still no reply. Never applies to tickets With supplier or With MSP. Off until staging."
        ),
        default="off",
    ),
    CHASE_AFTER_DAYS: SettingDef(
        key=CHASE_AFTER_DAYS,
        group=GROUP_RESOLVING,
        label="Chase: send the chase email after (days)",
        kind="count",
        description="A ticket in Awaiting user this long with no reply is emailed \"Is this still an issue?\".",
        default="3",
    ),
    CHASE_RESOLVE_AFTER_DAYS: SettingDef(
        key=CHASE_RESOLVE_AFTER_DAYS,
        group=GROUP_RESOLVING,
        label="Chase: resolve automatically after the chase email (days)",
        kind="count",
        description=(
            "A chased ticket still waiting this many days after the chase email was sent is resolved automatically (the "
            "resolution email says to reply to reopen it)."
        ),
        default="3",
    ),
    ACKNOWLEDGED_WAIT_RESOLVE_DAYS: SettingDef(
        key=ACKNOWLEDGED_WAIT_RESOLVE_DAYS,
        group=GROUP_RESOLVING,
        label="Chase: resolve an acknowledged wait automatically after (days)",
        kind="off_days",
        description="A requester's thumbs-up stops chasing; with no reply, resolves after this many days. 0: never.",
        default="14",
    ),
    REQUIRED_BY_LEAD_DAYS: SettingDef(
        key=REQUIRED_BY_LEAD_DAYS,
        group=GROUP_SERVICE,
        label="Queue lead time (calendar days), when the request type has none",
        kind="count",
        description=(
            "A request with a Due date is ranked in the agents' queue as if it were due this many calendar days before that "
            "date, so work that takes time rises early. Only changes the sorting. A request type can set its own under Admin > "
            "Request types."
        ),
        default="1",
    ),
    DUE_DAYS_BEFORE_REQUIRED_BY: SettingDef(
        key=DUE_DAYS_BEFORE_REQUIRED_BY,
        group=GROUP_SERVICE,
        label="Due date: days before Required by, when the request type has none",
        kind="count",
        description=(
            "A request with a Required by date is due this many calendar days before it (a meeting room needed on the 23rd is "
            "due by the end of the 22nd), in the requester's time zone. A request type can set its own under Admin > Request "
            "types. An agent can move the Due date with a reason."
        ),
        default="1",
    ),
    SCHEDULED_MORNING_HOUR: SettingDef(
        key=SCHEDULED_MORNING_HOUR,
        group=GROUP_SERVICE,
        label="Scheduled tickets: the hour that counts as the morning of the Due date (0 to 23)",
        kind="hour",
        description=(
            "From this hour on the Due date, in the requester's time zone, a Scheduled ticket goes back to Open and its "
            "assignee is told it is due today."
        ),
        default="7",
    ),
    DEFAULT_TIME_ZONE: SettingDef(
        key=DEFAULT_TIME_ZONE,
        group=GROUP_OTHER,
        label="Default time zone",
        kind="time_zone",
        description=(
            "An IANA name such as Europe/London. Shown to anyone whose own time zone is not known: someone who has not signed "
            "in yet, an external sender, a mailbox lookup that failed. Everything is stored in UTC; this only changes how times "
            "are shown. Blank means Europe/London."
        ),
        default="Europe/London",
    ),
    TIME_ZONE_REFRESH_DAYS: SettingDef(
        key=TIME_ZONE_REFRESH_DAYS,
        group=GROUP_OTHER,
        label="Requesters' time zones: read their Outlook mailbox again after (days)",
        kind="count",
        description=(
            "A requester who only uses email has their time zone read from their Outlook mailbox when their first ticket "
            "arrives, and again after this long, so a move is picked up."
        ),
        default="30",
    ),
    TIME_ZONE_RETRY_HOURS: SettingDef(
        key=TIME_ZONE_RETRY_HOURS,
        group=GROUP_OTHER,
        label="Requesters' time zones: try again after a failed lookup after (hours)",
        kind="count",
        description=(
            "Graph did not know the address (an external sender) or the lookup failed. Until it works the default time zone "
            "applies."
        ),
        default="24",
    ),
    MSP_ADDRESS: SettingDef(
        key=MSP_ADDRESS,
        group=GROUP_MSP,
        label="MSP: the address tickets are sent to",
        kind="email",
        description=(
            "The support partner's address. Send to MSP, an escalation to the MSP and the automatic handoff all email it. "
            "Blank (the default) means no MSP is set: Send to MSP is refused and the automatic handoff does nothing."
        ),
        default="",
    ),
    MSP_HANDOFF_HOUR: SettingDef(
        key=MSP_HANDOFF_HOUR,
        group=GROUP_MSP,
        label="MSP: the hour of the automatic handoff (0 to 23)",
        kind="hour",
        description=(
            "Every day from this hour, in the default time zone, open tickets of the teams that are included in the automatic "
            "handoff and due to breach before the next business morning go to the MSP, unless held."
        ),
        default="18",
    ),
    MSP_BUSINESS_MORNING_HOUR: SettingDef(
        key=MSP_BUSINESS_MORNING_HOUR,
        group=GROUP_MSP,
        label="MSP: the hour business starts again, Monday to Friday (0 to 23)",
        kind="hour",
        description=(
            "The automatic handoff takes tickets due to breach before the next morning at this hour (Monday to Friday, bank "
            "holidays below excluded, in the default time zone). It only runs between the handoff hour and then."
        ),
        default="8",
    ),
    MSP_BANK_HOLIDAYS: SettingDef(
        key=MSP_BANK_HOLIDAYS,
        group=GROUP_MSP,
        label="MSP: extra closure days, when there is no business morning",
        kind="dates",
        description="Extra closure dates, on top of gov.uk bank holidays (for example 2026-12-28, separated by commas).",
        default="",
    ),
    BANK_HOLIDAY_REGION: SettingDef(
        key=BANK_HOLIDAY_REGION,
        group=GROUP_MSP,
        label="Bank holidays: gov.uk region",
        kind="region",
        description=(
            "Which gov.uk bank holidays count as non-business days: england-and-wales, scotland or northern-ireland. "
            "A daily job fetches them (the business-day maths never calls gov.uk). The typed list above still adds "
            "extra closure days."
        ),
        default="england-and-wales",
    ),
    BANK_HOLIDAY_FAIL_DAYS: SettingDef(
        key=BANK_HOLIDAY_FAIL_DAYS,
        group=GROUP_MSP,
        label="Bank holidays: fail the fetch job after this many days without a good fetch",
        kind="count",
        description=(
            "A failed fetch keeps the last good list. Once the last good fetch is older than this many days the job shows as "
            "failed on Admin > Scheduled jobs."
        ),
        default="3",
    ),
    MSP_HANDOFF_WARN_MINUTES: SettingDef(
        key=MSP_HANDOFF_WARN_MINUTES,
        group=GROUP_MSP,
        label="MSP: warn the assignee this many minutes before the automatic handoff",
        kind="off_minutes",
        description=(
            "On a handoff day, this long before the handoff hour each assignee of a ticket that would be handed off tonight "
            "gets a bell entry saying so (Hold keeps it). 0 turns the warning off."
        ),
        default="30",
    ),
    MSP_BUSINESS_START: SettingDef(
        key=MSP_BUSINESS_START,
        group=GROUP_MSP,
        label="MSP: business hours start (HH:MM)",
        kind="clock",
        description=(
            "Monday to Friday (bank holidays above excluded), in the default time zone. When the MSP replies and leaves the "
            "user off To and Cc, an agent previews and forwards it during business hours; outside them it is forwarded to the "
            "user automatically, with no preview (an accepted risk)."
        ),
        default="09:00",
    ),
    MSP_BUSINESS_END: SettingDef(
        key=MSP_BUSINESS_END,
        group=GROUP_MSP,
        label="MSP: business hours end (HH:MM)",
        kind="clock",
        description="See the start of business hours. An end before the start makes every moment out of hours.",
        default="17:30",
    ),
    MSP_ATTACH_MAX_MB: SettingDef(
        key=MSP_ATTACH_MAX_MB,
        group=GROUP_MSP,
        label="MSP: most attachments sent with a ticket (MB in all)",
        kind="count",
        description=(
            "Files on the ticket are attached to the email to the MSP up to this total; the rest are listed by name as not "
            "attached. Graph takes a request of about 4 MB and files are sent base64-encoded (a third larger), so a larger "
            "value is treated as 2."
        ),
        default="2",
    ),
    MSP_SUBJECT_PATTERN: SettingDef(
        key=MSP_SUBJECT_PATTERN,
        group=GROUP_MSP,
        label="MSP: the pattern of the subject of the MSP's mail",
        kind="regex",
        description=(
            "A regular expression (Python syntax) for the subject of the MSP's own mail, such as "
            "\"Ticket#7000237/Printer offline -- has been received\". The named group number is the MSP's ticket number and "
            "title is the rest of the subject; the optional group action is the word after \"has been\" (\"received\" marks the "
            "acknowledgement). The default accepts Ticket#123 and Ticket #123. Changing it is only needed if the MSP changes its wording."
        ),
        default=MSP_SUBJECT_PATTERN_DEFAULT,
    ),
    MSP_ACK_MATCH_DAYS: SettingDef(
        key=MSP_ACK_MATCH_DAYS,
        group=GROUP_MSP,
        label="MSP: how many days back an acknowledgement is matched by its title",
        kind="count",
        description=(
            "An acknowledgement without our [INC-n] reference is matched to the one ticket whose email to the MSP, sent in this "
            "many days, has exactly the same subject as its title."
        ),
        default="7",
    ),
    MSP_ACK_ALERT_MINUTES: SettingDef(
        key=MSP_ACK_ALERT_MINUTES,
        group=GROUP_MSP,
        label="MSP: tell the assignee when it has not confirmed a ticket after (minutes)",
        kind="off_minutes",
        description=(
            "When a ticket sent to the MSP has no acknowledgement this many minutes after the email to the MSP was sent, the "
            "assignee (or the team's members when nobody is assigned) gets one bell entry. 0 turns it off."
        ),
        default="30",
    ),
    REACTION_SENTIMENTS: SettingDef(
        key=REACTION_SENTIMENTS,
        group=GROUP_TEAMS,
        label="Reactions: what each one means",
        kind="reaction_map",
        description=(
            "Pairs like like=positive, sad=negative (or neutral). Positive stops reminders and rates a resolution; negative "
            "shows a red chip."
        ),
        default="like=positive, heart=positive, laugh=positive, sad=negative, angry=negative, surprised=neutral",
    ),
    MAX_SUB_TICKETS: SettingDef(
        key=MAX_SUB_TICKETS,
        group=GROUP_OTHER,
        label="Sub-tickets: most on one ticket",
        kind="count",
        description=(
            "The most sub-tickets one ticket can have in all: the parts an agent splits it into and the sub-requests made "
            "automatically from its request type's templates both count."
        ),
        default="10",
    ),
    BULK_RESOLVE_MAX: SettingDef(
        key=BULK_RESOLVE_MAX,
        group=GROUP_RESOLVING,
        label="Bulk resolve: most tickets in one go",
        kind="count",
        description="The most tickets an agent can resolve together with one note.",
        default="50",
    ),
    SR_FIRST_RESPONSE_MINUTES: SettingDef(
        key=SR_FIRST_RESPONSE_MINUTES,
        group=GROUP_SERVICE,
        label="Service request first response target (minutes)",
        kind="minutes",
        description=(
            "How long a service request may wait for its first response when its kind of request has no target of its own "
            "(or it has no kind: an Other request)."
        ),
        default="480",
    ),
    SR_FULFILMENT_DAYS: SettingDef(
        key=SR_FULFILMENT_DAYS,
        group=GROUP_SERVICE,
        label="Service request fulfilment target (days)",
        kind="days",
        description=(
            "How many days a service request may take to fulfil when its kind of request has no target of its own (or it has "
            "no kind: an Other request) and it has no Due date."
        ),
        default="5",
    ),
    PROBLEM_REVIEW_DAYS: SettingDef(
        key=PROBLEM_REVIEW_DAYS,
        group=GROUP_SERVICE,
        label="Problem review interval (days)",
        kind="count",
        description=(
            "A problem has no resolution target, because no one can promise when a cause is found; it has a Next review date "
            "instead, so it is not forgotten. This is how many days ahead that date is set when a ticket becomes a problem, and "
            "what Record a review offers as the next date (the agent can choose another)."
        ),
        default="14",
    ),
    PROBLEM_REVIEW_MAX_DAYS: SettingDef(
        key=PROBLEM_REVIEW_MAX_DAYS,
        group=GROUP_SERVICE,
        label="Problem review: furthest date ahead (days)",
        kind="count",
        description=(
            "The furthest ahead an agent may set a problem's Next review date when recording a review (for example when a "
            "vendor's fix is due in next month's update)."
        ),
        default="90",
    ),
    SLA_AT_RISK_PERCENT: SettingDef(
        key=SLA_AT_RISK_PERCENT,
        group=GROUP_SERVICE,
        label="SLA 'at risk' threshold (percent)",
        kind="percent",
        description="A ticket shows amber when this share of its target time or less is left.",
        default="25",
    ),
    REPORT_MAX_DAYS: SettingDef(
        key=REPORT_MAX_DAYS,
        group=GROUP_DATA,
        label="Reports: longest date range (days)",
        kind="count",
        description="The longest date range a report will run for.",
        default="366",
    ),
    SUBJECT_ACCESS_MAX_MB: SettingDef(
        key=SUBJECT_ACCESS_MAX_MB,
        group=GROUP_DATA,
        label="Subject access export: most attachment data in one export (MB)",
        kind="count",
        description=(
            "Admin > Data protection: the attachments in one person's export are added up to this many megabytes (oldest "
            "first); the rest are listed with their sizes and not included."
        ),
        default="200",
    ),
}


def get_setting(session: Session, key: str) -> str:
    definition = REGISTRY[key]
    row = session.get(Setting, key)
    return row.value if row is not None else definition.default


def get_flag(session: Session, key: str) -> bool:
    """An on/off setting."""
    return get_setting(session, key).strip().lower() != "off"


def get_int_setting(session: Session, key: str) -> Optional[int]:
    value = get_setting(session, key).strip()
    # ASCII digits only: str.isdigit() also accepts characters like a superscript
    # two, which int() then refuses.
    return int(value) if value.isascii() and value.isdigit() else None


def count_setting(session: Session, key: str) -> int:
    """A count setting as a number, falling back to its default if the stored value is not one."""
    value = get_int_setting(session, key)
    return value if value is not None else int(REGISTRY[key].default)


def set_setting(session: Session, key: str, value: str) -> None:
    """Does not commit."""
    if key not in REGISTRY:
        raise KeyError(key)
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
        session.add(row)


def group_definitions(group: str) -> list[SettingDef]:
    """The settings of one group, in the order they are declared."""
    return [d for d in REGISTRY.values() if d.group == group]


def search_definitions(query: str) -> list[SettingDef]:
    """Settings whose label or help text holds every word of the query (any case)."""
    words = query.lower().split()
    return [d for d in REGISTRY.values() if all(w in f"{d.label} {d.description}".lower() for w in words)]
