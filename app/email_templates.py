"""Admin-managed wording for the emails the app sends by itself (phase 4T).

The registry below is the one place a template exists: its key, what it is for, the
placeholders it may use and its default subject and body. A later email adds one entry to
REGISTRY and calls `render_template` where it builds the mail; the admin page, the preview,
the validation and the reset all follow from the entry.

Only the rows an admin has changed are stored (`EmailTemplate`). A template with no row uses
the default in this file, so a better default shipped later reaches everyone who never edited
it, and "reset to default" is deleting the row.

Rendering is plain placeholder substitution, one pass: `{name}` is replaced by its value and
nothing else happens. No Jinja, no formatting mini-language, and a value is never scanned for
more placeholders, so a requester's words containing `{link}` stay as written. A placeholder
that is unknown for the template, or missing where the template needs it, cannot be saved.

The signed approval link is never stored: the body holds only `{link}`, and the link is made
and put in at send time (app/mail.py). A pasted address of the approval page is refused.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Session, select

from app.models import EmailTemplate, Ticket

log = logging.getLogger("app.email_templates")

MAX_SUBJECT_LENGTH = 200
MAX_BODY_LENGTH = 10000
LONG_DESCRIPTION = 160  # characters; a longer description sits in a help section on the editor page
_TOKEN = re.compile(r"\{([^{}]*)\}")

# What stands in for the link in the copy of an approval email kept on the outbox row.
LINK_LEFT_OUT = "[answer link left out]"
# The framing around the requester's own words in an approval email. It is code, not template
# text: it says the words are theirs and not IT's, beside a genuine link.
REQUEST_BLOCK = "What they wrote (the requester's own words, not from IT):\n---\n{words}\n---"


class TemplateError(ValueError):
    """A reason a template cannot be saved, worded for the admin."""


@dataclass(frozen=True)
class TemplateDef:
    key: str
    label: str
    description: str
    body_default: str
    body_placeholders: dict[str, str]  # name -> what it stands for
    sample: dict[str, str]  # values for the preview
    # None: the subject is not the template's. The email goes under the ticket's own subject
    # ("[INC-1042] Printer jam"), whose reference is what threads replies back (messages.mail_subject).
    subject_default: Optional[str] = None
    subject_placeholders: dict[str, str] = field(default_factory=dict)
    required: tuple[str, ...] = ()  # body placeholders that must appear
    may_be_blank: bool = False  # an admin may empty the text, which drops that line (the email header lines)
    subject_required: tuple[str, ...] = ()  # subject placeholders that must appear
    # One line for the list of templates (#468); the editor page shows the full `description`. Empty: the first sentence.
    summary: str = ""

    @property
    def list_summary(self) -> str:
        """The one line shown in the list: `summary`, else the description's first sentence."""
        if self.summary:
            return self.summary
        return re.split(r"(?<=[.!?])\s", self.description.strip(), maxsplit=1)[0]

    @property
    def long_description(self) -> bool:
        """Long enough that the editor page tucks it under a help section, with the summary as the lede."""
        return len(self.description) > LONG_DESCRIPTION

    @property
    def has_more(self) -> bool:
        """Whether the description says more than the list's one line."""
        return self.description.strip() != self.list_summary

    @property
    def subject_editable(self) -> bool:
        return self.subject_default is not None


_COMMON = {
    "reference": "the ticket reference, such as INC-1042",
    "ticket_number": "the ticket number, such as 1042",
    "subject": "the ticket's subject",
}
_COMMON_SAMPLE = {"reference": "INC-1042", "ticket_number": "1042", "subject": "Printer on floor 2 is jammed"}

REGISTRY: dict[str, TemplateDef] = {
    d.key: d
    for d in (
        TemplateDef(
            key="header_agent",
            label="Email header: an agent wrote it",
            description=(
                "The first line of the header at the top of an email an agent sent to the requester (a reply, the resolution "
                "email, the closing email). It says who sent it. The name is the one recorded on the message. "
                "Leave it empty to drop the line. If this line and the reply line are both empty, the header is left out altogether."
            ),
            summary="The first header line on an email an agent sent.",
            body_default="{agent} from IT Support replied to {reference}.",
            body_placeholders={"agent": "the name of the agent who wrote it", "reference": _COMMON["reference"]},
            sample={"agent": "Sam Jones", "reference": "INC-1042"},
            may_be_blank=True,
        ),
        TemplateDef(
            key="header_automatic",
            label="Email header: an automatic notice",
            description=(
                "The first line of the header at the top of an automatic notice to the requester (an approval decision, "
                "\"sent to the MSP\", the automatic resolution after a chase). Leave it empty to drop the line."
            ),
            summary="The first header line on an automatic notice.",
            body_default="IT Support sent an update on {reference}.",
            body_placeholders={"reference": _COMMON["reference"]},
            sample={"reference": "INC-1042"},
            may_be_blank=True,
        ),
        TemplateDef(
            key="header_reply",
            label="Email header: please reply",
            description=(
                "The line under it, on every email that has the header (including the acknowledgement, the chase and "
                "\"raised for you\", which have no first line). A dividing rule follows the header and is fixed. "
                "The reference is the one in the subject. Leave it empty to drop the line."
            ),
            summary="The header line that asks the person to reply.",
            body_default="Please reply to this email to respond, keeping [{reference}] in the subject.",
            body_placeholders={"reference": _COMMON["reference"]},
            sample={"reference": "INC-1042"},
            may_be_blank=True,
        ),
        TemplateDef(
            key="agent_signature",
            label="Agent signature",
            description=(
                "The signature at the bottom of an email an agent sends under their own name: Reply to user, the resolution and "
                "closing emails, and the emails to the MSP. Automatic emails carry none. It is plain text, and a web address "
                "in it becomes a link when the email is a reply. {job_title} is the agent's Entra job title; if it is blank its "
                "line is left out. Leave it empty for no signature."
            ),
            summary="The signature at the bottom of an agent's email.",
            body_default=(
                "{agent_name}\n{job_title}\n\nTel: +44 (0)207 404 9390\nFax: +44 (0)207 404 8995\n"
                "Web: vardags.com (https://vardags.com/?utm_source=sig)"
            ),
            body_placeholders={"agent_name": "the sending agent's name", "job_title": "the sending agent's job title from Entra"},
            sample={"agent_name": "Sam Jones", "job_title": "IT Support Analyst"},
            may_be_blank=True,
        ),
        TemplateDef(
            key="raised_for",
            label="Raised for you",
            description="Sent to a person when an agent raises a ticket on their behalf.",
            summary="Sent when an agent raises a ticket on someone's behalf.",
            body_default=(
                "{raised_by} has raised a ticket for you with IT Support.\n\n"
                "Reference: {reference}\nSubject: {subject}\n\n{request_text}"
            ),
            body_placeholders={
                **_COMMON,
                "raised_by": "the name of the agent who raised it",
                "request_text": "what was written on the ticket (left out if nothing was)",
            },
            sample={**_COMMON_SAMPLE, "raised_by": "Alex Agent", "request_text": "The printer shows a paper jam error."},
        ),
        TemplateDef(
            key="requester_changed",
            label="Ticket now yours (end user changed)",
            description=(
                "Sent to the new end user when an agent changes who a ticket is for and ticks \"Email the new end user\". "
                "Nothing is sent to the previous end user. It carries only the reference and subject: what they may read of the "
                "ticket is what the portal shows any requester."
            ),
            summary="Sent to the new end user when an agent changes who a ticket is for.",
            body_default=(
                "IT Support has made you the person this ticket is for.\n\n"
                "Reference: {reference}\nSubject: {subject}"
            ),
            body_placeholders={**_COMMON},
            sample={**_COMMON_SAMPLE},
        ),
        TemplateDef(
            key="acknowledgement",
            label="Acknowledgement",
            description=(
                "Sent once to the person who emails IT, when their email opens a ticket, copying the colleagues and forwarder who were on that email; the same words are the bot's answer when a "
                "message in Teams opens one. It is only a receipt: "
                "keep it free of ticket content, a queue position or a promised time (an emailed ticket has no "
                "priority until it is triaged). It goes out under the ticket's own subject."
            ),
            summary="Sent once to the person who emails IT, when their email opens a ticket.",
            body_default="This issue has been logged as {reference} with IT. We'll be in touch.",
            body_placeholders={"reference": _COMMON["reference"], "ticket_number": _COMMON["ticket_number"]},
            sample={"reference": "INC-1042", "ticket_number": "1042"},
        ),
        TemplateDef(
            key="forward_already_logged",
            label="Forward already logged",
            description=(
                "Sent to someone who forwarded an email to IT with nothing typed above it, when that same email was already an open "
                "ticket: their forward joined it and they now follow it. {reference} and {subject} are that ticket's. It goes out "
                "under the ticket's own subject, so a reply finds the ticket, and counts towards the automatic email limit. "
                "The switch is under Admin > Settings (Mail)."
            ),
            summary="Sent to someone who forwarded an email that was already a ticket.",
            body_default=(
                "This was already logged as {reference} ({subject}). You now follow it. "
                "Reply to this email to add to it."
            ),
            body_placeholders=_COMMON,
            sample=_COMMON_SAMPLE,
        ),
        TemplateDef(
            key="split_notice",
            label="Split notice",
            description=(
                "Sent to the requester, copying the followers, when an agent splits their ticket into separate tickets. "
                "It goes out even before the ticket is triaged, and says only that the request was split and what the new "
                "tickets are called (the reference and subject of each). {reference} and {subject} are the original ticket's, "
                "which stays open and keeps this conversation. The switch is under Admin > Settings (Mail). "
                "The subject must keep {reference}, so a reply finds its ticket."
            ),
            subject_default="[{reference}] {subject}",
            subject_placeholders=_COMMON,
            subject_required=("reference",),
            summary="Sent to the requester when an agent splits their ticket.",
            body_default=(
                "Your request {reference} ({subject}) covered more than one issue, so we have split it into separate tickets "
                "so that each can be dealt with on its own:\n\n{new_tickets}\n\n"
                "You do not need to do anything. Reply to this email to add to any of them; we will see which one you mean."
            ),
            body_placeholders={
                **_COMMON,
                "new_tickets": "one line for each new ticket: its reference and subject",
            },
            required=("new_tickets",),
            sample={
                **_COMMON_SAMPLE,
                "new_tickets": "SR-1043 Replace the keyboard\nINC-1044 Printer on floor 2 is jammed",
            },
        ),
        TemplateDef(
            key="merge_notice",
            label="Merge notice",
            description=(
                "Sent to the requester of each merged ticket when an agent merges it into another (once per person, even when "
                "two of their tickets were merged). It goes out even before the ticket is triaged, and says only that the request was "
                "merged and which ticket it is now handled on. {reference} and {subject} are the merged ticket's; {survivor_reference} "
                "and {survivor_subject} are the ticket that was kept. The switch is under Admin > Settings (Mail). "
                "The subject must keep {reference}, so a reply finds its ticket."
            ),
            subject_default="[{reference}] {subject}",
            subject_placeholders=_COMMON,
            subject_required=("reference",),
            summary="Sent to the requester of each ticket an agent merges into another.",
            body_default=(
                "Your request {reference} ({subject}) is the same issue as {survivor_reference} ({survivor_subject}), which IT Support is "
                "already working on, so we have merged the two.\n\n"
                "You do not need to do anything. Reply to this email to add to {survivor_reference}; your reply will reach the same people."
            ),
            body_placeholders={
                **_COMMON,
                "survivor_reference": "the reference of the ticket it was merged into",
                "survivor_subject": "that ticket's subject",
            },
            required=("survivor_reference",),
            sample={
                **_COMMON_SAMPLE,
                "survivor_reference": "INC-1030",
                "survivor_subject": "Printer on floor 2 jams on every print",
            },
        ),
        TemplateDef(
            key="follower_update",
            label="Follower update",
            description=(
                "Sent to each follower (and the requester, when a follower wrote it) who was not already sent an update "
                "that someone emailed or commented on a ticket. It goes out under the ticket's own subject, so a reply "
                "still finds the ticket."
            ),
            summary="Sent to each follower when a ticket they follow is updated.",
            body_default=(
                "{sender} has added an update to {reference} ({subject}):\n\n{message_text}\n\n"
                "You are receiving this because you follow this ticket. Reply to this email to add to it."
            ),
            body_placeholders={
                **_COMMON,
                "sender": "who wrote the update",
                "message_text": "what they wrote",
            },
            required=("message_text",),
            sample={**_COMMON_SAMPLE, "sender": "sam@example.com", "message_text": "It is still jamming after the restart."},
        ),
        TemplateDef(
            key="resolution",
            label="Resolution email",
            description=(
                "Sent to the requester, copying the followers, when an agent resolves a ticket. It goes out under the "
                "ticket's own subject, so a reply still finds the ticket."
            ),
            summary="Sent to the requester when an agent resolves a ticket.",
            body_default=(
                "Your ticket {reference} has been resolved.\n\n"
                "What was done:\n{resolution_notes}\n\n"
                "If this has not fixed the problem, tell us or reopen the ticket.\n"
                "Reopen this ticket: {reopen_link}\n"
                "Tell us how we did: {feedback_link}"
            ),
            body_placeholders={
                **_COMMON,
                "resolution_notes": "what the agent wrote when resolving the ticket",
                "reopen_link": "a personal link that reopens the ticket (made when the email is sent; works once)",
                "feedback_link": "a personal link to rate how the ticket was handled (made when the email is sent; works once)",
            },
            required=("resolution_notes",),
            sample={
                **_COMMON_SAMPLE,
                "resolution_notes": "Cleared the paper jam and replaced the roller.",
                "reopen_link": "https://tickets.example.org/reopen/(a personal link, made when sent)",
                "feedback_link": "https://tickets.example.org/feedback/(a personal link, made when sent)",
            },
        ),
        TemplateDef(
            key="closed",
            label="Closed email",
            description=(
                "Sent to the requester, copying the followers, when an agent closes a ticket that was not resolved "
                "first (the closing notes are required). It goes out under the ticket's own subject. It has no "
                "reopen link: only a resolved ticket can be reopened, and a reply to a closed ticket opens a new "
                "ticket linked to this one. A ticket that was resolved first, then closed, gets no closed email: "
                "it already had the resolution email."
            ),
            summary="Sent to the requester when an agent closes a ticket that was not resolved first.",
            body_default=(
                "Your ticket {reference} has been closed.\n\n"
                "Why it was closed:\n{closing_notes}\n\n"
                "If you still need help, your reply will open a new ticket linked to this one.\n"
                "Tell us how we did: {feedback_link}"
            ),
            body_placeholders={
                **_COMMON,
                "closing_notes": "what the agent wrote when closing the ticket",
                "feedback_link": "a personal link to rate how the ticket was handled (made when the email is sent; works once)",
            },
            required=("closing_notes",),
            sample={
                **_COMMON_SAMPLE,
                "closing_notes": "This was a duplicate of a request we already completed.",
                "feedback_link": "https://tickets.example.org/feedback/(a personal link, made when sent)",
            },
        ),
        TemplateDef(
            key="chase",
            label="Chase: is this still an issue?",
            description=(
                "Sent when a ticket has been waiting on the requester (Awaiting user) with no reply for the number "
                "of days set under Settings. It goes out under the ticket's own subject, so a reply finds the ticket "
                "and cancels the chase. If there is still no reply, the ticket is then resolved automatically."
            ),
            summary="Sent when a ticket has waited on the requester with no reply.",
            body_default=(
                "We are waiting to hear back from you about {reference} ({subject}). Is this still an issue?\n\n"
                "Let us know. If we do not hear from you in the next {days} days, "
                "we will assume it is sorted and resolve the ticket (you can reopen it by replying)."
            ),
            body_placeholders={**_COMMON, "days": "how many days until the ticket is resolved automatically"},
            sample={**_COMMON_SAMPLE, "days": "3"},
        ),
        TemplateDef(
            key="mailbox_reply_notice",
            label="Reply to a finished mailbox request",
            description=(
                "Sent once to the requester when they reply by email to a request that has finished and changed a mailbox "
                "(forwarding, Full access, Send As). Such a request is not reopened by a reply, so this tells them to make a "
                "new request. It goes out under the ticket's own subject, so it threads with the rest, and never twice for "
                "the same ticket. A thank-you reply (see Thanks rules) gets nothing. {link} is the portal's new-request form "
                "with their request filled in again."
            ),
            summary="Sent when someone replies to a mailbox request that has finished.",
            body_default=(
                "This request has finished, so your reply did not reopen it. To set it up again, make a new request: {link}"
            ),
            body_placeholders={**_COMMON, "link": "the link to make a new request (the form is filled in from this one)"},
            required=("link",),
            sample={**_COMMON_SAMPLE, "link": "https://tickets.example.org/portal/new?again=1042"},
        ),
        TemplateDef(
            key="auto_resolve_note",
            label="Automatic resolution note",
            description=(
                "The resolution notes written on a ticket that is resolved automatically (no agent resolved it). "
                "They then go into the resolution email like an agent's notes."
            ),
            summary="The resolution notes on a ticket that is resolved automatically.",
            body_default=(
                "No reply was received after {days} days, so this ticket has been resolved automatically."
            ),
            body_placeholders={**_COMMON, "days": "how many days we waited for a reply"},
            sample={**_COMMON_SAMPLE, "days": "3"},
        ),
        TemplateDef(
            key="approval_request",
            label="Approval request",
            description="Sent to each approver of a service request. The link is made when the email is sent.",
            subject_default="[{reference}] Approval needed: {subject}",
            subject_placeholders=_COMMON,
            summary="Sent to each approver of a service request.",
            body_default=(
                "{requester_email} has asked for something that needs your approval.\n\n"
                "Reference: {reference}\nSubject: {subject}\n\n{request_block}\n\n{link}\n\n"
                "Open the link to approve or decline. Opening it decides nothing.\n"
                "The link works for {link_days} days."
            ),
            body_placeholders={
                **_COMMON,
                "requester_email": "who asked",
                "request_block": "the requester's own words, set apart and marked as theirs (left out if none)",
                "link": "the personal link to answer from, made when the email is sent",
                "link_days": "how many days the link works",
            },
            required=("link",),
            subject_required=("reference",),  # the [INC-n] that lets a reply find its ticket
            sample={
                **_COMMON_SAMPLE,
                "requester_email": "sam@example.com",
                "request_block": REQUEST_BLOCK.format(words="Please install the design software on my laptop."),
                "link": "https://tickets.example.org/approvals/(a personal link, signed when sent)",
                "link_days": "14",
            },
        ),
        TemplateDef(
            key="approval_reminder",
            label="Approval reminder",
            description=(
                "Sent to an approver who has not answered, after the delay set under Settings. Only while the "
                "request is still waiting; the link is made when the email is sent."
            ),
            subject_default="[{reference}] Reminder, approval needed: {subject}",
            subject_placeholders=_COMMON,
            summary="Sent to an approver who has not answered.",
            body_default=(
                "This is a reminder: {requester_email} asked for something that still needs your approval "
                "({days_waiting} days ago).\n\n"
                "Reference: {reference}\nSubject: {subject}\n\n{request_block}\n\n{link}\n\n"
                "Open the link to approve or decline. Opening it decides nothing.\n"
                "The link works for {link_days} days."
            ),
            body_placeholders={
                **_COMMON,
                "requester_email": "who asked",
                "request_block": "the requester's own words, set apart and marked as theirs (left out if none)",
                "link": "the personal link to answer from, made when the email is sent",
                "link_days": "how many days the link works",
                "days_waiting": "how many days ago the request was sent to this approver",
            },
            required=("link",),
            subject_required=("reference",),  # the [INC-n] that lets a reply find its ticket
            sample={
                **_COMMON_SAMPLE,
                "requester_email": "sam@example.com",
                "request_block": REQUEST_BLOCK.format(words="Please install the design software on my laptop."),
                "link": "https://tickets.example.org/approvals/(a personal link, signed when sent)",
                "link_days": "14",
                "days_waiting": "3",
            },
        ),
        TemplateDef(
            key="approval_overdue",
            label="Approval overdue (to super admins)",
            description=(
                "Sent once to each super admin when a request has waited for its approvers longer than the "
                "escalation delay set under Settings. Super admins can switch it off on their notification settings."
            ),
            subject_default="[{reference}] Approval overdue: {subject}",
            subject_placeholders=_COMMON,
            summary="Sent to each super admin when a request has waited too long for its approvers.",
            body_default=(
                "{reference} ({subject}) has waited {days_waiting} days for approval. {unanswered} approver(s) "
                "have not answered.\n\nYou can chase the approvers or waive the approval on the ticket: {ticket_link}"
            ),
            body_placeholders={
                **_COMMON,
                "days_waiting": "how many days the request has waited",
                "unanswered": "how many approvers have not answered",
                "ticket_link": "the link to the ticket in the app",
            },
            subject_required=("reference",),
            sample={**_COMMON_SAMPLE, "days_waiting": "5", "unanswered": "2", "ticket_link": "https://tickets.example.org/tickets/1042"},
        ),
        TemplateDef(
            key="emergency_password_reset",
            label="Emergency password cleared",
            description=(
                "Sent to each agent whose emergency password was used during an outage when outage mode is switched "
                "off. The password was cleared, so they are asked to set a new one. It is about no ticket, so it has "
                "no reference."
            ),
            subject_default="Outage mode has ended: set a new emergency password",
            summary="Sent to agents whose emergency password was used, when outage mode ends.",
            body_default=(
                "Hello {name},\n\nOutage mode has ended. The emergency password you used during it has been "
                "cleared and you have been signed out of any emergency session.\n\n"
                "Please set a new one now, so you have it ready for the next outage: {settings_link}"
            ),
            body_placeholders={"name": "the agent's name", "settings_link": "the link to the emergency password page"},
            required=("settings_link",),
            sample={"name": "Alex Agent", "settings_link": "https://tickets.example.org/settings/emergency-password"},
        ),
        TemplateDef(
            key="link_code",
            label="Link another account: code",
            description=(
                "Sent to a second address when a signed-in person asks to link it to their account (My settings > Link another "
                "account). It carries the 6-digit code to type in. The code is never kept on the sent-mail record. It is "
                "about no ticket, so it has no reference."
            ),
            subject_default="Your code to link this address",
            summary="Sent to a second address when someone asks to link it to their account.",
            body_default=(
                "Hello,\n\n{name} asked to link this email address to their account in the IT support system.\n\n"
                "The code is: {code}\n\nIt works for {minutes} minutes. If this was not you or anyone you know, ignore this "
                "email and nothing will be linked."
            ),
            body_placeholders={
                "name": "the name of the person asking", "code": "the 6-digit code", "minutes": "how long the code works",
            },
            required=("code",),
            sample={"name": "Alex Agent", "code": "123456", "minutes": "15"},
        ),
        TemplateDef(
            key="approval_withdrawn",
            label="Approval withdrawn",
            description="Sent to each approver who had not answered when the requester withdrew the request.",
            subject_default="[{reference}] Withdrawn: {subject}",
            subject_placeholders=_COMMON,
            summary="Sent to each approver who had not answered when the request was withdrawn.",
            body_default=(
                "{requester_email} has withdrawn the request {reference} ({subject}).\n\n"
                "You do not need to answer it, and any link to approve or decline it no longer does anything."
            ),
            body_placeholders={**_COMMON, "requester_email": "who withdrew the request"},
            subject_required=("reference",),
            sample={**_COMMON_SAMPLE, "requester_email": "sam@example.com"},
        ),
        TemplateDef(
            key="msp_handoff",
            label="Send to MSP (to the MSP)",
            description=(
                "Sent to the support partner (the MSP address under Settings) when a ticket is sent to them, by an agent or "
                "by the automatic handoff. It opens with the end user's details and who asked, then the reference, priority, "
                "SLA, category and the conversation. It goes out under the ticket's own subject, so the reference in it "
                "lets replies find the ticket. {conversation} holds the thread (or only the original request) with internal "
                "notes marked as such; ticket events are never sent."
            ),
            summary="Sent to the support partner when a ticket is sent to them.",
            body_default=(
                "End user: {end_user}\nRequested by: {requested_by}\n\n"
                "Reference: {reference}\nSubject: {subject}\nPriority: {priority}\nSLA: {sla_due}\nCategory: {category}\n"
                "Why it is being sent: {reason}\n\n{conversation}\n\n{attachments}\n\n"
                "Please deal with the end user directly, copy the IT mailbox, and keep {reference} in the subject of every email."
            ),
            body_placeholders={
                **_COMMON,
                "end_user": "the requester's name and email address",
                "requested_by": "the agent who sent it, or the automatic handoff",
                "priority": "the ticket's priority (P1 to P4, or not set)",
                "sla_due": "when the first response and the resolution are due (a problem says its next review day instead of a resolution)",
                "category": "the ticket's category",
                "reason": "why it is being sent",
                "conversation": "the thread, or only the original request, as the agent chose (the automatic handoff sends the thread)",
                "attachments": "which files are attached to the email and which are only listed by name because they are too large (left out if none)",
            },
            required=("conversation",),
            sample={
                **_COMMON_SAMPLE,
                "end_user": "Sam Smith (sam@example.com)",
                "requested_by": "Alex Agent (alex@example.com)",
                "priority": "P2",
                "sla_due": "first response by 4 Nov 17:30 GMT; resolution by 5 Nov 09:00 GMT",
                "category": "Hardware / Printer",
                "reason": "Needs an engineer on site.",
                "conversation": "The thread:\n\n--- 4 Nov 09:12 GMT, from the user (sam@example.com) ---\nThe printer shows a paper jam error.",
                "attachments": "Attached to this email:\n- jam.jpg (120 KB)",
            },
        ),
        TemplateDef(
            key="msp_no_longer_needed",
            label="MSP: no longer needed (to the MSP)",
            description=(
                "Sent to the support partner when IT resolves or closes a ticket that is with them, or takes it back "
                "from them, so they can stop work. It goes out under the ticket's own subject, the same as the handoff, so "
                "their system files it on their ticket. {msp_ticket_text} is their own ticket number when we know it."
            ),
            summary="Sent to the support partner when a ticket with them is resolved, closed or taken back.",
            body_default=(
                "{reference}{msp_ticket_text}: {outcome}, no action needed.\n\n"
                "Please close it on your side and do not contact the end user about it. If work has already been done, "
                "reply to this email and keep {reference} in the subject."
            ),
            body_placeholders={
                **_COMMON,
                "outcome": "what IT did: resolved by IT, closed by IT or taken back by IT",
                "msp_ticket_text": "the MSP's own ticket number, worded ' (MSP ticket 7000237)' (empty if not known)",
            },
            required=("outcome",),
            sample={**_COMMON_SAMPLE, "outcome": "resolved by IT", "msp_ticket_text": " (MSP ticket 7000237)"},
        ),
        TemplateDef(
            key="msp_forward",
            label="Forwarded MSP message (to the user)",
            description=(
                "Sent to the user when the support partner replied about their ticket and left them off To and Cc: an agent "
                "previews and forwards it in business hours, and it goes automatically, with no preview, out of hours. "
                "{msp_message} is the partner's own new text. It goes out under the ticket's own subject, so the user's "
                "reply finds the ticket."
            ),
            summary="Sent to the user when the support partner replied and left them off the email.",
            body_default=(
                "Our support partner ({msp_name}) replied about your ticket {reference} without copying you, so we are "
                "passing it on:\n\n{msp_message}\n\n{attachments}\n\n"
                "Reply to this email and your answer is added to the ticket."
            ),
            body_placeholders={
                **_COMMON,
                "msp_name": "the address the support partner wrote from",
                "msp_message": "what the support partner wrote",
                "attachments": "which of the partner's files are attached to this email and which are too large to attach (left out if none)",
            },
            required=("msp_message",),
            sample={
                **_COMMON_SAMPLE,
                "msp_name": "support@msp.example",
                "msp_message": "We have booked an engineer for Thursday morning.",
                "attachments": "Attached to this email:\n- quote.pdf (90 KB)",
            },
        ),
        TemplateDef(
            key="msp_sent_notice",
            label="Notice: sent to the MSP",
            description="Told to the requester when their ticket has gone to the support partner.",
            body_default=(
                "Your ticket {reference} has been passed to our support partner, who will help you directly. "
                "Please keep {reference} in the subject of any email about it."
            ),
            body_placeholders=dict(_COMMON),
            sample=dict(_COMMON_SAMPLE),
        ),
        TemplateDef(
            key="approval_approved",
            label="Notice: request approved",
            description="Told to the requester when their request has been approved.",
            body_default="Your request has been approved. IT will pick it up.",
            body_placeholders=dict(_COMMON),
            sample=dict(_COMMON_SAMPLE),
        ),
        TemplateDef(
            key="approval_declined",
            label="Notice: request declined",
            description="Told to the requester when their request was declined and closed.",
            body_default="Your request was not approved, so it has been closed.{reason_text}",
            body_placeholders={**_COMMON, "reason_text": "the approvers' reasons, worded as ' Reason: ...' (empty if none)"},
            sample={**_COMMON_SAMPLE, "reason_text": " Reason: Not in this year's budget."},
        ),
        TemplateDef(
            key="approval_waived",
            label="Notice: approval waived",
            description="Told to the requester when a super admin lets a request through without the remaining approvals.",
            summary="Told to the requester when a super admin lets a request through.",
            body_default="Your request is going ahead: IT has let it through without waiting for further approval.",
            body_placeholders=dict(_COMMON),
            sample=dict(_COMMON_SAMPLE),
        ),
        TemplateDef(
            key="mailbox_started_requester",
            label="Mailbox change: started (to the mailbox owner)",
            description=(
                "Sent to the person whose mailbox was changed when a scheduled mailbox change (mail forwarding, Full access or "
                "Send As) has been made. It goes under the request's own subject. {change} is the sentence for the kind of change "
                "(for forwarding: 'Mail sent to you is now going to Jane Smith as well'); {copy_text} says a copy of forwarded mail stays in the mailbox and that a rule whose name starts with IT Support forwarding now appears in their Outlook rules (deleting or turning it off stops the forward; "
                "empty for the other kinds); {link} opens the request, where they can stop "
                "it early."
            ),
            summary="Sent to the person whose mailbox was changed, when the scheduled change starts.",
            body_default="{change}, until {until}.\n\n{copy_text}\n\nStop it early: {link}",
            body_placeholders={
                **_COMMON, "change": "what is now in place, as a sentence", "target": "the other person's name",
                "until": "when it ends, in the owner's time zone", "copy_text": "that a copy stays in their mailbox and the Outlook rule that now exists (empty for other kinds)",
                "link": "a link to the request",
            },
            required=("until",),
            sample={
                **_COMMON_SAMPLE, "change": "Mail sent to you is now going to Jane Smith as well", "target": "Jane Smith",
                "until": "12 Jan 2027 17:00 GMT", "copy_text": "A copy stays in your mailbox. A rule whose name starts with \"IT Support forwarding\" now appears in your Outlook rules; if you delete or turn off this rule, the forwarding stops.",
                "link": "https://tickets.example/portal/1042",
            },
        ),
        TemplateDef(
            key="mailbox_started_target",
            label="Mailbox change: started (to the other person)",
            description=(
                "Sent to the person a scheduled mailbox change was set up for (who the mail is forwarded to, or who was given access) "
                "when it has been made. {change} is the sentence for the kind of change. It is never sent to anyone else, and "
                "not when the change failed."
            ),
            subject_default="Mailbox access from {owner}",
            subject_placeholders={"owner": "the mailbox owner's name"},
            summary="Sent to the person a scheduled mailbox change was set up for, when it starts.",
            body_default="{change}, until {until}.\n\nThis was set up by {owner}. If you were not expecting it, tell IT Support.",
            body_placeholders={
                "owner": "the mailbox owner's name", "change": "what is now in place, as a sentence",
                "until": "when it ends, in the recipient's time zone", "kind": "what was set up (mail forwarding, Full access or Send As)",
            },
            required=("until",),
            sample={
                "owner": "Alex Doe", "change": "Mail sent to Alex Doe is now going to you as well",
                "until": "12 Jan 2027 17:00 GMT", "kind": "mail forwarding",
            },
        ),
        TemplateDef(
            key="mailbox_stopped_requester",
            label="Mailbox change: stopped (to the mailbox owner)",
            description=(
                "Sent to the person whose mailbox was changed when the scheduled change has ended and been taken out (or they "
                "stopped it early). It goes under the request's own subject. {change} is the sentence for the kind of change "
                "(for forwarding: 'Forwarding your mail to Jane Smith has stopped')."
            ),
            summary="Sent to the person whose mailbox was changed, when the change has ended.",
            body_default="{change}. Your mailbox is back to how it was.",
            body_placeholders={**_COMMON, "change": "what has stopped, as a sentence", "target": "the other person's name"},
            sample={**_COMMON_SAMPLE, "change": "Forwarding your mail to Jane Smith has stopped", "target": "Jane Smith"},
        ),
        TemplateDef(
            key="mailbox_stopped_target",
            label="Mailbox change: stopped (to the other person)",
            description="Sent to the person a scheduled mailbox change was set up for when it has stopped. {change} is the sentence for the kind of change.",
            subject_default="Mailbox access from {owner} has ended",
            subject_placeholders={"owner": "the mailbox owner's name"},
            summary="Sent to the person a mailbox change was set up for, when it has stopped.",
            body_default="{change}.",
            body_placeholders={"owner": "the mailbox owner's name", "change": "what has stopped, as a sentence"},
            sample={"owner": "Alex Doe", "change": "Mail sent to Alex Doe is no longer going to you"},
        ),
        TemplateDef(
            key="mailbox_could_not_start_requester",
            label="Mailbox change: could not start (to the mailbox owner)",
            description=(
                "Sent to the person whose mailbox was to be changed when the change could not be made, after the retries. It "
                "says nothing was changed and that IT has the request. It never carries the Exchange error: that stays in the "
                "internal note. It goes under the request's own subject."
            ),
            summary="Sent to the person whose mailbox was to change, when the change could not be made.",
            body_default=(
                "We could not make the change you asked for on the mailbox, so nothing has been changed. "
                "IT Support has your request {reference} and will be in touch."
            ),
            body_placeholders=dict(_COMMON),
            sample=dict(_COMMON_SAMPLE),
        ),
        TemplateDef(
            key="mailbox_cancelled_requester",
            label="Mailbox change: cancelled by IT (to the mailbox owner)",
            description="Sent to the person whose mailbox was to be changed when an agent cancels the request after it could not be made. It goes under the request's own subject.",
            summary="Sent to the person whose mailbox was to change, when an agent cancels the request.",
            body_default="Your request {reference} has been cancelled by IT Support. Nothing was changed on the mailbox.",
            body_placeholders=dict(_COMMON),
            sample=dict(_COMMON_SAMPLE),
        ),
        TemplateDef(
            key="mailbox_full_access_started_target",
            label="Mailbox change: Full access started (to the other person)",
            description=(
                "Sent to the person who was given Full access to someone's mailbox, once it has been made. It is the same as "
                "'Mailbox change: started (to the other person)' for the other kinds, with a line that the mailbox can take a short "
                "while to appear in Outlook. {change} is the sentence for the kind of change."
            ),
            subject_default="Mailbox access from {owner}",
            subject_placeholders={"owner": "the mailbox owner's name"},
            summary="Sent to the person given Full access to a mailbox, once it has been made.",
            body_default=(
                "{change}, until {until}.\n\nIt can take a short while to appear in Outlook.\n\n"
                "This was set up by {owner}. If you were not expecting it, tell IT Support."
            ),
            body_placeholders={
                "owner": "the mailbox owner's name", "change": "what is now in place, as a sentence",
                "until": "when it ends, in the recipient's time zone", "kind": "what was set up (Full access)",
            },
            required=("until",),
            sample={
                "owner": "Alex Doe", "change": "You now have Full access to Alex Doe's mailbox",
                "until": "12 Jan 2027 17:00 GMT", "kind": "Full access",
            },
        ),
        TemplateDef(
            key="mailbox_part_could_not_start_requester",
            label="Mailbox change: one part could not start (to the mailbox owner)",
            description=(
                "Sent to the person whose mailbox was to be changed when one of the changes on a request that asked for two (Full "
                "access and Send As) could not be made, after the retries. {kind} names the one that failed. It never carries the "
                "Exchange error. It goes under the request's own subject."
            ),
            summary="Sent when one of two changes on a mailbox request could not be made.",
            body_default=(
                "We could not make the {kind} change you asked for on the mailbox, so that part has not been made. Anything else "
                "on your request is unaffected by this. IT Support has your request {reference} and will be in touch."
            ),
            body_placeholders={**_COMMON, "kind": "which change could not be made (Full access or Send As)"},
            sample={**_COMMON_SAMPLE, "kind": "Send As"},
        ),
        TemplateDef(
            key="mailbox_part_cancelled_requester",
            label="Mailbox change: one part cancelled by IT (to the mailbox owner)",
            description=(
                "Sent to the person whose mailbox was to be changed when an agent cancels one of the changes on a request that asked "
                "for two (Full access and Send As) after it could not be made. {kind} names the one cancelled. It goes under the "
                "request's own subject."
            ),
            summary="Sent when an agent cancels one of two changes on a mailbox request.",
            body_default="IT Support has cancelled the {kind} part of your request {reference}. Nothing was changed on the mailbox for it.",
            body_placeholders={**_COMMON, "kind": "which change was cancelled (Full access or Send As)"},
            sample={**_COMMON_SAMPLE, "kind": "Send As"},
        ),
        TemplateDef(
            key="mailbox_cancelled_by_owner_requester",
            label="Mailbox change: cancelled by the mailbox owner (to the requester)",
            description=(
                "Sent to the requester of a change to someone else's mailbox when the OWNER of that mailbox cancels it before it "
                "starts, from their page in the portal. {what} says what was cancelled: the whole request, or one part of it. It goes "
                "under the request's own subject."
            ),
            summary="Sent to the requester when the mailbox owner cancels a change before it starts.",
            body_default="{owner}, the owner of the mailbox, has cancelled {what} before it started. Nothing was changed on the mailbox.",
            body_placeholders={
                **_COMMON, "owner": "the name of the mailbox owner",
                "what": "what was cancelled, for example 'your request INC-1042' or 'the Send As part of your request INC-1042'",
            },
            sample={**_COMMON_SAMPLE, "owner": "Sam Lee", "what": "your request INC-1042"},
        ),
        TemplateDef(
            key="mailbox_setup_owner",
            label="Mailbox changes: set up, asked for by another person (to the mailbox owner)",
            description=(
                "Sent ONCE to the owner of a mailbox when changes that SOMEONE ELSE asked for on their mailbox (forwarding, Full access "
                "or Send As) are set up: after an approval, or when an agent sets them up from a ticket. {changes} lists every change "
                "(the person, what they get and when it starts and ends); {approved_by} says who approved it; {stop_link} is the owner's page "
                "in the portal where they can Stop now or Cancel a change (or they can ask IT Support). The owner gets no email "
                "when each change starts or ends; the people given access do. Never sent for a request about the person's own mailbox: "
                "that person asked for it themselves and was told by the acknowledgement."
            ),
            subject_default="Changes have been set up on your mailbox",
            subject_placeholders={},
            summary="Sent once to a mailbox owner when changes someone else asked for are made.",
            body_default=(
                "These changes have been set up on your mailbox:\n\n{changes}\n\n{requested_by} asked for this and {approved_by}.\n\n"
                "Each person is told by email when their change starts and ends.\n\n"
                "To stop a change before it ends, open {stop_link} and choose Stop now (or Cancel, if it has not started yet), or ask IT "
                "Support to stop it. If you were not expecting this, tell IT Support."
            ),
            body_placeholders={
                "changes": "one line for each change: the person, what they get, and when it starts and ends, in the owner's time zone",
                "requested_by": "the name of the person who asked", "approved_by": "who approved it, for example 'it was approved by Sam Lee (IT Support)'",
                "stop_link": "the owner's page in the portal where they can stop or cancel a change on their own mailbox",
            },
            required=("changes",),
            sample={
                "changes": "- Hodhan Ali: Full access, from 7 Dec 2026 09:00 until 8 Dec 2026 17:00 GMT\n- Andy Lee: Full access, from 9 Dec 2026 09:00 until 9 Dec 2026 17:00 GMT",
                "requested_by": "Jane Smith", "approved_by": "it was approved by Sam Lee (IT Support)",
                "stop_link": "https://tickets.example.com/portal/mailbox-access",
            },
        ),
        TemplateDef(
            key="mailbox_expired_requester",
            label="Mailbox change: approved too late (to the requester)",
            description=(
                "Sent to the requester of a change to someone else's mailbox when it was approved only after its end time had passed, "
                "so it was not made. It goes under the request's own subject."
            ),
            summary="Sent to the requester when a change was approved after its end time.",
            body_default=(
                "Your request {reference} was approved too late: the end time you chose had already passed, so nothing was "
                "changed. Please make a new request if you still need it."
            ),
            body_placeholders=dict(_COMMON),
            sample=dict(_COMMON_SAMPLE),
        ),
        TemplateDef(
            key="legal_privacy",
            label="Privacy page (Teams app)",
            description=(
                "Not an email: the text of the privacy page at /legal/privacy, which the Teams app's manifest points at. Blank "
                "lines separate paragraphs; plain text only. No placeholders. Until it is written it says so."
            ),
            summary="Not an email: the text of the privacy page.",
            body_default='This privacy page has not been written yet. Until it is, ask IT Support how your data is used when you use the IT Support Teams app.',
            body_placeholders={},
            sample={},
        ),
        TemplateDef(
            key="legal_terms",
            label="Terms of use page (Teams app)",
            description=(
                "Not an email: the text of the terms page at /legal/terms, which the Teams app's manifest points at. Blank "
                "lines separate paragraphs; plain text only. No placeholders. Until it is written it says so."
            ),
            summary="Not an email: the text of the terms page.",
            body_default='These terms of use have not been written yet. Until they are, ask IT Support how the IT Support Teams app may be used.',
            body_placeholders={},
            sample={},
        ),
    )
}


# Who a template is for: the admin list groups by this (9L). Every key in REGISTRY must be here, in one group
# (tests/test_email_templates.py fails for one that is not).
AUDIENCES: tuple[tuple[str, str, str], ...] = (
    ("requester", "Requesters", "Emails and notices to the person who raised a ticket, and to the people copied on it."),
    ("agent", "Agents, approvers and the support partner", "Emails to the people who work on or approve a request."),
    ("admin", "Admins", "Emails to super admins."),
    ("legal", "Legal pages", "Not emails: the Teams app's privacy and terms pages."),
)
AUDIENCE_OF: dict[str, str] = {
    "raised_for": "requester", "requester_changed": "requester", "acknowledgement": "requester", "forward_already_logged": "requester", "split_notice": "requester", "merge_notice": "requester", "follower_update": "requester", "resolution": "requester",
    "closed": "requester", "chase": "requester", "auto_resolve_note": "requester", "mailbox_reply_notice": "requester", "link_code": "requester",
    "msp_forward": "requester", "msp_sent_notice": "requester", "approval_approved": "requester",
    "approval_declined": "requester", "approval_waived": "requester",
    "mailbox_started_requester": "requester", "mailbox_started_target": "requester", "mailbox_stopped_requester": "requester",
    "mailbox_stopped_target": "requester", "mailbox_could_not_start_requester": "requester", "mailbox_cancelled_requester": "requester",
    "mailbox_full_access_started_target": "requester", "mailbox_part_could_not_start_requester": "requester",
    "mailbox_part_cancelled_requester": "requester", "mailbox_setup_owner": "requester", "mailbox_cancelled_by_owner_requester": "requester",
    "mailbox_expired_requester": "requester",
    "header_agent": "requester", "header_automatic": "requester", "header_reply": "requester",
    "agent_signature": "agent",
    "approval_request": "agent", "approval_reminder": "agent", "approval_withdrawn": "agent",
    "emergency_password_reset": "agent", "msp_handoff": "agent", "msp_no_longer_needed": "agent",
    "approval_overdue": "admin",
    "legal_privacy": "legal", "legal_terms": "legal",
}


def definition(key: str) -> TemplateDef:
    try:
        return REGISTRY[key]
    except KeyError:
        raise TemplateError("There is no email template with that key")


def _check_text(text: str, allowed: dict[str, str], what: str) -> None:
    unknown = sorted({m.group(1) for m in _TOKEN.finditer(text) if m.group(1) not in allowed})
    if unknown:
        listed = ", ".join("{" + n + "}" for n in unknown)
        raise TemplateError(f"The {what} uses {listed}, which this email cannot fill in")


def _lines(text: Optional[str]) -> str:
    """Browsers post text areas with CRLF line ends; the defaults and the stored text use LF."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def ticket_values(ticket: Ticket) -> dict[str, str]:
    """The values of the placeholders every template shares (_COMMON). Callers add their own."""
    return {"reference": ticket.reference, "ticket_number": str(ticket.number), "subject": ticket.subject}


def validate(defn: TemplateDef, subject: Optional[str], body: str) -> tuple[Optional[str], str]:
    """The cleaned subject (None when the template has none of its own) and body, or TemplateError."""
    body = _lines(body).strip()
    if not body and not defn.may_be_blank:
        raise TemplateError("The email needs some text")
    if len(body) > MAX_BODY_LENGTH:
        raise TemplateError(f"The text can be at most {MAX_BODY_LENGTH} characters")
    _check_text(body, defn.body_placeholders, "text")
    if "/approvals/" in body.lower():
        raise TemplateError("Approval links cannot be written into a template; use {link}, which is made when the email is sent")
    if "feedback_link" in defn.body_placeholders and ("/feedback/" in body.lower() or "/reopen/" in body.lower()):
        raise TemplateError("Feedback and reopen links cannot be written into a template; use {feedback_link} and {reopen_link}, which are made when the email is sent")
    for name in defn.required:
        if "{" + name + "}" not in body:
            raise TemplateError("The text must include {" + name + "}")
    if not defn.subject_editable:
        return None, body
    subject = " ".join((subject or "").split())
    if not subject:
        raise TemplateError("The email needs a subject")
    if len(subject) > MAX_SUBJECT_LENGTH:
        raise TemplateError(f"The subject can be at most {MAX_SUBJECT_LENGTH} characters")
    _check_text(subject, defn.subject_placeholders, "subject")
    for name in defn.subject_required:
        if "{" + name + "}" not in subject:
            raise TemplateError("The subject must include {" + name + "}")
    return subject, body


def render_text(text: str, values: dict[str, str]) -> str:
    """Substitutes `{name}` once, leaving anything unknown as written. A placeholder alone on its
    line whose value is empty takes the line, and the blank line before it, with it."""
    for name, value in values.items():
        if value == "":
            text = re.sub(r"(?:\n[ \t]*)?\n[ \t]*\{" + re.escape(name) + r"\}[ \t]*(?=\n|$)", "", text)
    return _TOKEN.sub(lambda m: values.get(m.group(1), m.group(0)), text).strip()


@dataclass
class Rendered:
    subject: Optional[str]  # None: use the ticket's own subject line
    body: str


def current_text(session: Session, key: str) -> tuple[Optional[str], str]:
    """The subject and body now in force: the admin's if saved (and still valid), else the default."""
    defn = definition(key)
    row = session.get(EmailTemplate, key)
    if row is not None:
        try:
            return validate(defn, row.subject, row.body)
        except TemplateError as error:
            # A placeholder removed from the registry since the admin saved. Better the default
            # than no email.
            log.warning("Email template %s no longer validates (%s); using the default", key, error)
    return defn.subject_default, defn.body_default


def render_template(session: Session, key: str, values: dict[str, str]) -> Rendered:
    subject, body = current_text(session, key)
    return Rendered(
        subject=render_text(subject, values) if subject is not None else None,
        body=render_text(body, values),
    )


def render_preview(defn: TemplateDef, subject: Optional[str], body: str) -> Rendered:
    """What the text would look like with sample data. Raises TemplateError if it is not valid."""
    subject, body = validate(defn, subject, body)
    return Rendered(
        subject=render_text(subject, defn.sample) if subject is not None else None,
        body=render_text(body, defn.sample),
    )


def is_customised(session: Session, key: str) -> bool:
    return session.get(EmailTemplate, key) is not None


def customised_keys(session: Session) -> set[str]:
    """The keys of every template that differs from its default, in one query (for the list page)."""
    return set(session.exec(select(EmailTemplate.key)).all())


def save_template(session: Session, key: str, subject: Optional[str], body: str, editor_email: str) -> Optional[EmailTemplate]:
    """Saves the admin's wording. Returns None, storing nothing, if it equals the default (so the
    template keeps following the default). Does not commit."""
    defn = definition(key)
    subject, body = validate(defn, subject, body)
    row = session.get(EmailTemplate, key)
    if (subject, body) == (defn.subject_default, defn.body_default):
        if row is not None:
            session.delete(row)
        return None
    if row is None:
        row = EmailTemplate(key=key, subject="", body="", updated_by=editor_email)
    row.subject, row.body, row.updated_by = subject or "", body, editor_email
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    return row


def reset_template(session: Session, key: str) -> bool:
    """Back to the default. True if there was anything to reset. Does not commit."""
    definition(key)
    row = session.get(EmailTemplate, key)
    if row is None:
        return False
    session.delete(row)
    return True
