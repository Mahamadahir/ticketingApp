"""Building and sending the emails that app/outbox.py queued (phase 3D).

An email is built when it is sent, not when it is queued, and the rules are asked again then:
- A reply or notice goes only if its message is one the requester may see (messages.py decides
  that, as for the portal) and the ticket is triaged.
- "A ticket was raised for you" goes only if the person is still to be told (the Settings switch
  and their own choice, raising.should_tell_requester), so an opt-out made after queuing wins.
- An approval email goes only while that approval is pending and the ticket still waits for it. Its
  link is signed at send time, so it has its full life however long the email waited, and it is
  never stored: the row keeps the text with the link left out.
- Automatic emails to one person on a ticket (the requester, or a follower told of an update) are capped per day (a setting) to stop a mail loop; over the cap an email is held back until the count allows it, not lost.

The sender is one row at a time, committed as it goes, so an email that went is never sent again
because a later one failed. Delivery is still at least once: if the process dies between Graph
accepting a message and the commit, that one email goes again. Retries back off like the Teams outbox
(app/teams.py), whose limits it shares.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import httpx
from sqlalchemy import or_
from sqlmodel import Session, func, select

from app.action_links import put_links_in
from app.approval_links import make_token
from app.approvals import PENDING, WITHDRAWN, current_approval, voters_yet_to_vote
from app.config import settings
from app.email_templates import LINK_LEFT_OUT, REQUEST_BLOCK, current_text, render_template, render_text, ticket_values
from app.followers import is_follower
from app.graph_client import graph_client
from app.messages import (
    HEADER_AGENT, HEADER_AUTOMATIC, HEADER_REPLY_ONLY, about_text, agent_signature, can_email_now, email_header, in_a_split, is_triaged, mail_subject,
    requester_visible_messages, with_signature,
)
from app import emergency, outage
from app.never_follow import is_listed
from app.approvals import may_answer
from app.notification_settings import APPROVAL_OVERDUE as APPROVAL_OVERDUE_EVENT, EMAIL, FOLLOWER_UPDATE as FOLLOWER_UPDATE_EVENT, is_enabled, wants_approval_email
from app.identity import person_for_address
from app.forwards import is_forward_message, requester_text
from app.mail_display import mail_text
from app.mail_threading import THREADED_KINDS, claim_sent_copy, reply_target
from app.models import (
    Attachment,
    Message,
    MessageDirection,
    MessageVisibility,
    OutboundEmail,
    Ticket,
    ApprovalVote,
    TicketApproval,
    TicketStatus,
    User,
    UserRole,
)
from app.pending_files import has_pending
from app.outbox import MERGE_NOTICE, ACKNOWLEDGEMENT, EMERGENCY_RESET, MAILBOX_CHANGE, MSP_FORWARD, MSP_HANDOFF, MSP_RELEASE, APPROVAL, APPROVAL_OVERDUE, APPROVAL_REMINDER, APPROVAL_WITHDRAWN, AUTOMATIC_TO_REQUESTER, CHASE, FOLLOWER_UPDATE, FORWARD_ALREADY_LOGGED, NOTICE, SPLIT_NOTICE, RAISED_FOR, REPLY, REQUESTER_CHANGED
from app.raising import should_tell_requester
from app.settings_store import APPROVAL_LINK_MINUTES, AUTOMATIC_EMAIL_CAP, CHASE_RESOLVE_AFTER_DAYS, FORWARD_JOIN_EMAIL_ENABLED, MERGE_EMAIL_ENABLED, REGISTRY, SPLIT_EMAIL_ENABLED, get_flag, get_int_setting
from app.storage import get_storage
from app.person_data import is_placeholder_address
from app.teams import MAX_ATTEMPTS, MAX_BACKOFF_MINUTES, Unsendable

log = logging.getLogger("app.mail")

BATCH = 20
CAP_WINDOW = timedelta(hours=24)
NOT_READY_WAIT = timedelta(minutes=10)  # how long an email that cannot go yet waits before the next look
FILES_WAIT = timedelta(minutes=10)  # the longest mail about a message waits for its files to be stored (#551, app/pending_files.py)
FILES_RECHECK = timedelta(seconds=15)
NOT_READY_LIMIT = timedelta(days=3)  # after this long since it was queued, it is given up on
WAITING_FOR_FILES = "Waiting for the message's files to be stored"
HELD_BACK = "Held back: the limit on automatic emails to this person on this ticket was reached"  # the row's last_error while held (the thread shows it, #349)
MAX_QUOTED = 1500  # characters of the requester's own words put into an email to someone else
# A 4xx means Graph refused the message itself, which retrying cannot fix, except: 401 and 403 are
# a misconfigured or not yet consented app, fixed on the Azure side while the email waits; 408 and
# 429 are "try later".
RETRYABLE_CLIENT_ERRORS = (401, 403, 408, 429)


class NotReady(Exception):
    """Raised by a builder when the email cannot go yet but may later (a setting is missing, the ticket
    is not triaged yet). The message is kept on the row and the email is looked at again every ten
    minutes without using up its tries; after three days it is given up on."""


@dataclass
class Mail:
    to: str
    cc: list[str]
    subject: str
    body: str  # what is sent
    record: str  # what is kept on the row: the same, minus anything secret
    automatic: bool  # true for mail nobody just wrote, so receivers should not auto-reply to it
    reference: str
    files: list[tuple[str, str, bytes]] = field(default_factory=list)  # (name, content type, bytes) attached to it
    # #350: the Graph id of the message to send this as a reply to (app/mail_threading.py decides, deliver_mail sets it just before
    # sending); None sends a fresh email. `thread_note` is set by the sender when the reply was refused or the message gone and the
    # email went fresh instead.
    reply_to: Optional[str] = None
    thread_note: Optional[str] = None
    reply_gone: bool = False  # the reply failed because the target message is gone (404, 410): only then is it never tried again


def _ticket_of(session: Session, row: OutboundEmail) -> Ticket:
    ticket = session.get(Ticket, row.ticket_id)
    if ticket is None:
        raise Unsendable("Ticket not found")
    return ticket


def _guard_recipient(row: OutboundEmail) -> None:
    mailbox = settings.graph_shared_mailbox.strip().lower()
    if not row.to_address.strip():
        raise Unsendable("No address to send to")
    if mailbox and row.to_address.strip().lower() == mailbox:
        raise Unsendable("The address is the shared mailbox itself (a loop)")
    if is_placeholder_address(row.to_address):
        # The placeholder an anonymised requester's tickets carry (app/anonymisation.py): nobody is there to tell.
        raise Unsendable("The person was anonymised")


def _with_about(session: Session, ticket: Ticket, body: str) -> str:
    """A part of a split request names itself, as the preview shows."""
    return f"{about_text(ticket)}\n\n{body}" if in_a_split(session, ticket) else body


def own_first_message(session: Session, ticket: Ticket) -> Optional[Message]:
    """The requester's first message on this ticket itself (not the shared conversation of a split
    request, whose earliest message belongs to the original)."""
    return session.exec(
        select(Message)
        .where(
            Message.ticket_id == ticket.id,
            Message.direction == MessageDirection.INBOUND,
            Message.visibility == MessageVisibility.PUBLIC,
        )
        .order_by(Message.created_at, Message.id)
        .limit(1)
    ).first()


def quoted(text: str) -> str:
    """The requester's words, cut to a sensible length, for an email that is not to them."""
    text = text.strip()
    return text if len(text) <= MAX_QUOTED else text[:MAX_QUOTED].rstrip() + " [cut short]"


def build_message_mail(session: Session, row: OutboundEmail) -> Mail:
    """A reply or notice: the recorded message, to the requester, copying who the message recorded."""
    ticket = _ticket_of(session, row)
    message = session.get(Message, row.message_id) if row.message_id else None
    if message is None:
        raise Unsendable("Message not found")
    if not is_triaged(ticket):
        raise NotReady("The ticket has not been triaged yet, so it cannot be emailed")
    if message.id not in {m.id for m in requester_visible_messages(session, ticket)}:
        raise Unsendable("The requester may not see this message")
    _guard_recipient(row)
    # The header (who sent it, how to reply) is built now, like the rest, from the name recorded on the message, and is
    # part of what the outbound-mail record keeps. It is not stored on the message.
    header = email_header(session, ticket, HEADER_AGENT if row.kind == REPLY else HEADER_AUTOMATIC, message.sender)
    record = header + _with_about(session, ticket, message.body)
    files, missing = _read_files(session, row, ticket)  # an agent's attachments; the text stays the message's own
    if missing:
        record += "\n\nNOTE: these files could NOT be attached: " + ", ".join(missing) + ". Ask the IT mailbox for them."
    if row.kind == REPLY:
        # An agent's own email ends with their signature (#400), built now from the name recorded on the message and the job title stored on
        # the user (no Graph call). It is in what the row keeps ("as sent") and never on the message; automatic emails carry none.
        author = session.get(User, message.author_user_id) if message.author_user_id else None
        record = with_signature(record, agent_signature(session, message.sender, author.job_title if author else None))
    return Mail(
        to=row.to_address,
        cc=[a.strip() for a in (message.cc or "").split(",") if a.strip()],
        subject=mail_subject(session, ticket),
        # The resolution email's feedback and reopen links are made now and never kept: the row keeps the markers.
        body=put_links_in(session, ticket, record),
        record=record,
        automatic=row.kind == NOTICE,
        reference=ticket.reference,
        files=files,
    )


def build_split_notice_mail(session: Session, row: OutboundEmail) -> Mail:
    """"Your request was split": the recorded message (the admin template, filled in when the ticket was split) to the
    requester, copying who it recorded, under the subject of the same template. It does not wait for triage
    (messages.can_email_now decides which kinds do not). Asked again now: the switch is still on, and the ticket is not
    already finished (held by the cap or retried, it could arrive after the answer). The header is the automatic notice's."""
    ticket = _ticket_of(session, row)
    message = session.get(Message, row.message_id) if row.message_id else None
    if message is None:
        raise Unsendable("Message not found")
    if not can_email_now(ticket, row.kind):
        raise NotReady("The ticket has not been triaged yet, so it cannot be emailed")
    if not get_flag(session, SPLIT_EMAIL_ENABLED):
        raise Unsendable("The email about a split is switched off")
    if ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        raise Unsendable("The ticket is already resolved or closed")
    if message.id not in {m.id for m in requester_visible_messages(session, ticket)}:
        raise Unsendable("The requester may not see this message")
    _guard_recipient(row)
    subject = render_template(session, "split_notice", ticket_values(ticket)).subject or mail_subject(session, ticket)
    text = email_header(session, ticket, HEADER_AUTOMATIC) + message.body
    return Mail(
        to=row.to_address, cc=[a.strip() for a in (message.cc or "").split(",") if a.strip()], subject=subject,
        body=text, record=text, automatic=True, reference=ticket.reference,
    )


def build_merge_notice_mail(session: Session, row: OutboundEmail) -> Mail:
    """"Your request was merged" (#381): the recorded message (the admin template, filled in when the tickets were merged) to the
    requester of the merged ticket, under the subject of the same template (the merged ticket's own reference, so it threads into
    their conversation). Unlike the split notice the ticket is Closed by then, so that is not a reason to hold it back. It does not
    wait for triage, and is asked again now whether the switch is still on."""
    ticket = _ticket_of(session, row)
    message = session.get(Message, row.message_id) if row.message_id else None
    if message is None:
        raise Unsendable("Message not found")
    if not can_email_now(ticket, row.kind):
        raise NotReady("The ticket has not been triaged yet, so it cannot be emailed")
    if not get_flag(session, MERGE_EMAIL_ENABLED):
        raise Unsendable("The email about a merge is switched off")
    if message.id not in {m.id for m in requester_visible_messages(session, ticket)}:
        raise Unsendable("The requester may not see this message")
    _guard_recipient(row)
    subject = render_template(session, "merge_notice", ticket_values(ticket)).subject or mail_subject(session, ticket)
    text = email_header(session, ticket, HEADER_AUTOMATIC) + message.body
    return Mail(
        to=row.to_address, cc=[], subject=subject, body=text, record=text, automatic=True, reference=ticket.reference,
    )


def build_raised_for_mail(session: Session, row: OutboundEmail) -> Mail:
    ticket = _ticket_of(session, row)
    if not should_tell_requester(session, ticket.requester_email):
        raise Unsendable("The person is not to be told any more")
    _guard_recipient(row)
    creator = session.get(User, ticket.created_by_id) if ticket.created_by_id else None
    first = own_first_message(session, ticket)
    header = email_header(session, ticket, HEADER_REPLY_ONLY)
    rendered = render_template(session, "raised_for", {
        **ticket_values(ticket),
        "raised_by": creator.display_name if creator else "IT Support",
        "request_text": requester_text(first) if first else "",
    })
    return Mail(
        to=row.to_address, cc=[], subject=rendered.subject or mail_subject(session, ticket),
        body=header + rendered.body, record=header + rendered.body, automatic=True, reference=ticket.reference,
    )


def build_requester_changed_mail(session: Session, row: OutboundEmail) -> Mail:
    """"This ticket is now yours", to the person an agent made its end user. Like the receipt it carries only the reference
    and subject; what they may read of the ticket is what the portal shows (messages.requester_visible_messages). Dropped if
    the ticket has since moved to someone else, or is finished."""
    ticket = _ticket_of(session, row)
    if ticket.requester_email.strip().lower() != row.to_address.strip().lower():
        raise Unsendable("The ticket is no longer this person's")
    if ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        raise Unsendable("The ticket is already resolved or closed")
    _guard_recipient(row)
    header = email_header(session, ticket, HEADER_REPLY_ONLY)
    rendered = render_template(session, "requester_changed", ticket_values(ticket))
    return Mail(
        to=row.to_address, cc=[], subject=rendered.subject or mail_subject(session, ticket),
        body=header + rendered.body, record=header + rendered.body, automatic=True, reference=ticket.reference,
    )


def build_acknowledgement_mail(session: Session, row: OutboundEmail) -> Mail:
    """The receipt for an emailed ticket. Unlike every other mail to a requester it does not wait for
    triage: it says only that the request was logged, so it shows nothing hidden. It uses the ticket's
    own subject so a reply finds the ticket, and quotes nothing."""
    ticket = _ticket_of(session, row)
    if ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        # Held by the cap or retried for days, it could arrive after the answer; "will be updated" would be wrong.
        raise Unsendable("The ticket is already resolved or closed")
    _guard_recipient(row)
    rendered = render_template(session, "acknowledgement", ticket_values(ticket))
    text = email_header(session, ticket, HEADER_REPLY_ONLY) + rendered.body
    return Mail(
        to=row.to_address, cc=[a.strip() for a in (row.cc or "").split(",") if a.strip()], subject=mail_subject(session, ticket),
        body=text, record=text, automatic=True, reference=ticket.reference,
    )


def build_forward_already_logged_mail(session: Session, row: OutboundEmail) -> Mail:
    """"This was already logged as {reference}", to the forwarder whose empty forward joined the ticket (#380). Carries only the
    reference and subject. Asked again now: the switch is still on and the ticket is not already finished. Goes under the ticket's
    own subject, as a reply to the forward when it can (app/mail_threading.py)."""
    ticket = _ticket_of(session, row)
    if not get_flag(session, FORWARD_JOIN_EMAIL_ENABLED):
        raise Unsendable("The email to a forwarder whose forward joined a ticket is switched off")
    if ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        raise Unsendable("The ticket is already resolved or closed")
    _guard_recipient(row)
    rendered = render_template(session, "forward_already_logged", ticket_values(ticket))
    text = email_header(session, ticket, HEADER_REPLY_ONLY) + rendered.body
    return Mail(
        to=row.to_address, cc=[], subject=mail_subject(session, ticket), body=text, record=text, automatic=True, reference=ticket.reference,
    )


def build_chase_mail(session: Session, row: OutboundEmail) -> Mail:
    """"Is this still an issue?" Asked again now: the ticket is still waiting on the requester (a reply, a status
    change or a resolve since the chase was queued cancels it) and is triaged. Goes under the ticket's own subject."""
    ticket = _ticket_of(session, row)
    if ticket.status != TicketStatus.AWAITING_USER or ticket.chased_at is None:
        raise Unsendable("The ticket is no longer waiting on the requester")
    if not is_triaged(ticket):
        raise NotReady("The ticket has not been triaged yet, so it cannot be emailed")
    _guard_recipient(row)
    days = get_int_setting(session, CHASE_RESOLVE_AFTER_DAYS) or int(REGISTRY[CHASE_RESOLVE_AFTER_DAYS].default)
    body = email_header(session, ticket, HEADER_REPLY_ONLY) + _with_about(
        session, ticket, render_template(session, "chase", {**ticket_values(ticket), "days": str(days)}).body
    )
    return Mail(
        to=row.to_address, cc=[], subject=mail_subject(session, ticket),
        body=body, record=body, automatic=True, reference=ticket.reference,
    )


def build_follower_update_mail(session: Session, row: OutboundEmail) -> Mail:
    """An update from the requester or a follower, passed to someone who was not on the mail. Asked
    again now: the requester may see the message, the person still follows the ticket (or is its
    requester), is not on the never-follow list and has not turned these off. It does not wait for
    triage (`messages.EMAIL_BEFORE_TRIAGE`), so `can_email_now` is asked with its kind."""
    ticket = _ticket_of(session, row)
    message = session.get(Message, row.about_message_id) if row.about_message_id else None
    if message is None:
        raise Unsendable("Message not found")
    if not can_email_now(ticket, row.kind):
        raise NotReady("The ticket has not been triaged yet, so it cannot be emailed")
    if message.id not in {m.id for m in requester_visible_messages(session, ticket)}:
        raise Unsendable("The requester may not see this message")
    _guard_recipient(row)
    to = row.to_address.strip().lower()
    if to != ticket.requester_email.lower() and not is_follower(session, ticket, to, include_internal=False):
        raise Unsendable("The person no longer follows the ticket")
    if is_listed(session, to):
        raise Unsendable("The address is on the never-follow list")
    account = person_for_address(session, to)
    if account is not None and not is_enabled(session, account, FOLLOWER_UPDATE_EVENT, EMAIL):
        raise Unsendable("The person turned these updates off in their notification settings")
    if is_forward_message(session, ticket, message):
        # Belt and braces (#380): a forward is never a reply and so never reaches here; if one is recorded on a ticket anyway its text
        # (written for IT, with the whole forwarded email under it) is never relayed.
        raise Unsendable("A forwarded email is never passed on to followers")
    rendered = render_template(session, "follower_update", {
        **ticket_values(ticket), "sender": message.sender, "message_text": mail_text(message.body),
    })
    body = _with_about(session, ticket, rendered.body)
    return Mail(
        to=row.to_address, cc=[], subject=mail_subject(session, ticket),
        body=body, record=body, automatic=True, reference=ticket.reference,
    )


def build_approval_mail(session: Session, row: OutboundEmail, template: str = "approval_request") -> Mail:
    ticket = _ticket_of(session, row)
    vote = session.get(ApprovalVote, row.vote_id) if row.vote_id else None
    approval = session.get(TicketApproval, vote.approval_id) if vote is not None else None
    if vote is None or approval is None:
        raise Unsendable("Approval not found")
    if vote.decision != PENDING or approval.status != PENDING or ticket.status != TicketStatus.AWAITING_APPROVAL:
        raise Unsendable("The request no longer needs this approval")
    if not may_answer(session, approval, vote):  # a group member, or the mailbox owner added for the request (#311)
        raise Unsendable("The person is no longer in the approval group")
    approver = session.get(User, vote.voter_id)
    if approver is None:
        raise Unsendable("Approver not found")
    if not wants_approval_email(session, approver):
        raise Unsendable("The person turned approval emails off in their notification settings")
    _guard_recipient(row)
    if not settings.public_base_url:
        raise NotReady("PUBLIC_BASE_URL is not set, so the email has no link to answer from")
    link = f"{settings.public_base_url.rstrip('/')}/approvals/{make_token(vote.id)}"
    days = round((get_int_setting(session, APPROVAL_LINK_MINUTES) or 20160) / 1440)
    first = own_first_message(session, ticket)
    values = {
        **ticket_values(ticket),
        "requester_email": ticket.requester_email,
        # Their words, not IT's: said so, set apart and cut, since they sit beside a genuine link.
        "request_block": REQUEST_BLOCK.format(words=quoted(requester_text(first))) if first else "",
        "link_days": str(days),
    }
    if template == "approval_reminder":
        values["days_waiting"] = str(max(0, (datetime.now(timezone.utc) - vote.created_at).days))
    subject, text = current_text(session, template)
    # The row keeps the text with the link left out; the link is never stored.
    return Mail(
        to=row.to_address, cc=[], subject=render_text(subject, values),
        body=render_text(text, {**values, "link": link}), record=render_text(text, {**values, "link": LINK_LEFT_OUT}),
        automatic=True, reference=ticket.reference,
    )


def build_approval_reminder_mail(session: Session, row: OutboundEmail) -> Mail:
    """The reminder: every check of the approval email (still pending, still a member, still wants the email),
    with the reminder wording."""
    return build_approval_mail(session, row, "approval_reminder")


def build_approval_withdrawn_mail(session: Session, row: OutboundEmail) -> Mail:
    """Tells an approver the request they were asked about was withdrawn. Asked again now: it is still
    withdrawn and the person still wants approval emails."""
    ticket = _ticket_of(session, row)
    vote = session.get(ApprovalVote, row.vote_id) if row.vote_id else None
    approval = session.get(TicketApproval, vote.approval_id) if vote is not None else None
    if vote is None or approval is None:
        raise Unsendable("Approval not found")
    if approval.status != WITHDRAWN:
        raise Unsendable("The request was not withdrawn")
    approver = session.get(User, vote.voter_id)
    if approver is None:
        raise Unsendable("Approver not found")
    if not wants_approval_email(session, approver):
        raise Unsendable("The person turned approval emails off in their notification settings")
    _guard_recipient(row)
    values = {**ticket_values(ticket), "requester_email": ticket.requester_email}
    subject, text = current_text(session, "approval_withdrawn")
    body = render_text(text, values)
    return Mail(
        to=row.to_address, cc=[], subject=render_text(subject, values),
        body=body, record=body, automatic=True, reference=ticket.reference,
    )


def build_approval_overdue_mail(session: Session, row: OutboundEmail) -> Mail:
    """Tells a super admin a request has waited too long. Asked again now: the approval is still pending, the
    person is still an active super admin and still wants the email."""
    ticket = _ticket_of(session, row)
    approval = current_approval(session, ticket)
    if approval is None or approval.status != PENDING or ticket.status != TicketStatus.AWAITING_APPROVAL:
        raise Unsendable("The request is no longer waiting for approval")
    admin = session.exec(select(User).where(func.lower(User.email) == row.to_address.strip().lower())).first()
    if admin is None or admin.role != UserRole.SUPER_ADMIN or not admin.is_active:
        raise Unsendable("The person is not an active super admin")
    if not is_enabled(session, admin, APPROVAL_OVERDUE_EVENT, EMAIL):
        raise Unsendable("The person turned this email off in their notification settings")
    _guard_recipient(row)
    base = settings.public_base_url.rstrip("/")
    values = {
        **ticket_values(ticket),
        "days_waiting": str(max(0, (datetime.now(timezone.utc) - approval.created_at).days)),
        "unanswered": str(len(voters_yet_to_vote(session, approval))),
        "ticket_link": f"{base}/tickets/{ticket.number}" if base else "(open the ticket in the app)",
    }
    subject, text = current_text(session, "approval_overdue")
    body = render_text(text, values)
    return Mail(
        to=row.to_address, cc=[], subject=render_text(subject, values),
        body=body, record=body, automatic=True, reference=ticket.reference,
    )


def build_emergency_reset_mail(session: Session, row: OutboundEmail) -> Mail:
    """Tells an agent their emergency password was cleared. Asked again now: they are still an active agent, outage
    mode is off and they have not already set a new one."""
    person = session.exec(select(User).where(func.lower(User.email) == row.to_address.strip().lower())).first()
    if person is None or not person.is_active or not emergency.may_hold_one(person):
        raise Unsendable("The person is not an active agent")
    if person.emergency_password_hash:
        raise Unsendable("They have already set a new emergency password")
    if outage.is_on(session):
        raise NotReady("Outage mode is on again; the email waits until it is off")  # not given up on: the reset is still owed
    _guard_recipient(row)
    base = settings.public_base_url.rstrip("/")
    values = {
        "name": person.display_name,
        "settings_link": f"{base}/settings/emergency-password" if base else "(open Settings > Emergency password in the app)",
    }
    subject, text = current_text(session, "emergency_password_reset")
    body = render_text(text, values)
    return Mail(
        to=row.to_address, cc=[], subject=render_text(subject, values),
        body=body, record=body, automatic=True, reference="none",
    )


def send_now(mail: Mail, send: Optional[Callable[[Mail], None]] = None) -> None:
    """Sends one email at once, outside the outbox. Only for an email whose secret must not be stored, so it cannot
    be queued (the link code, 6E): a failure is raised to the caller, who tells the person. `send` is for tests."""
    if settings.mail_sending == "off":
        raise Unsendable("Email sending is switched off")
    to = mail.to.strip().lower()
    mailbox = settings.graph_shared_mailbox.strip().lower()
    if not to or (mailbox and to == mailbox):
        raise Unsendable("No usable address to send to")
    if send is None:
        if settings.mail_sending == "dev":
            log.info("Dev mail sink: to %s, subject %r\n%s", mail.to, mail.subject, mail.body)  # the dev sink shows the text
            send = record_only
        elif settings.graph_configured and settings.graph_shared_mailbox:
            send = send_through_graph
        else:
            raise Unsendable("Email is not configured in this process")
    send(mail)


def send_link_code(
    session: Session, address: str, code: str, name: str, minutes: int, send: Optional[Callable[[Mail], None]] = None
) -> None:
    """Emails the 6-digit code that proves a second address is the signed-in person's (app/linked_identities.py)
    from the shared mailbox, with the admin-managed `link_code` template. The sent-mail record is not kept: the
    code is a secret and is stored only hashed."""
    values = {"name": name, "code": code, "minutes": str(minutes)}
    subject, text = current_text(session, "link_code")
    body = render_text(text, values)
    send_now(
        Mail(
            to=address, cc=[], subject=render_text(subject, values), body=body, record="(link code, not kept)",
            automatic=True, reference="none",
        ),
        send,
    )


def _read_files(session: Session, row: OutboundEmail, ticket: Ticket) -> tuple[list[tuple[str, str, bytes]], list[str]]:
    """The files the row names (`attachment_ids`, fixed when it was queued) read from storage, and the names of those that
    could not be read: that must not stop the email, so it is logged and the caller says plainly what was not attached."""
    files, missing = [], []
    ids = list(row.attachment_ids or [])
    if not ids:
        return files, missing
    storage = get_storage()
    for item in session.exec(
        select(Attachment).where(Attachment.id.in_(ids), Attachment.ticket_id == ticket.id).order_by(Attachment.id)
    ).all():
        try:
            files.append((item.filename, item.content_type, storage.read(item.blob_key)))
        except Exception:
            log.exception("Email %s: attachment %s could not be read from storage", row.id, item.id)
            missing.append(item.filename)
    return files, missing


def _with_files(session: Session, row: OutboundEmail, ticket: Ticket) -> tuple[str, list[tuple[str, str, bytes]]]:
    """An MSP email's text (its body lists the files as attached) and its files; a file that could not be read is named
    in a note added to the text."""
    files, missing = _read_files(session, row, ticket)
    body = row.body or ""
    if missing:
        body += "\n\nNOTE: these files, listed above as attached, could NOT be attached: " + ", ".join(missing) + ". Ask the IT mailbox for them."
    return body, files


def build_msp_handoff_mail(session: Session, row: OutboundEmail) -> Mail:
    """The email to the MSP. The text was fixed when the ticket was sent (app/msp.py), so this only checks the
    ticket is still with the MSP (an agent may have taken it back before the email went) and that there is
    somewhere to send it."""
    ticket = _ticket_of(session, row)
    if ticket.status != TicketStatus.WITH_MSP:
        raise Unsendable("The ticket is no longer with the MSP")
    if not row.body or not row.subject:
        raise Unsendable("The email has no text")
    _guard_recipient(row)
    body, files = _with_files(session, row, ticket)
    return Mail(
        to=row.to_address, cc=[a.strip() for a in (row.cc or "").split(",") if a.strip()], subject=row.subject,
        body=body, record=body, automatic=False, reference=ticket.reference, files=files,
    )


def build_msp_release_mail(session: Session, row: OutboundEmail) -> Mail:
    """The "no longer needed" email to the MSP. The text was fixed when it was queued (app/msp_actions.py); the ticket
    is no longer with the MSP by then, so only the text and the address are checked."""
    ticket = _ticket_of(session, row)
    if not row.body or not row.subject:
        raise Unsendable("The email has no text")
    _guard_recipient(row)
    return Mail(
        to=row.to_address, cc=[a.strip() for a in (row.cc or "").split(",") if a.strip()], subject=row.subject,
        body=row.body, record=row.body, automatic=False, reference=ticket.reference,
    )


def build_msp_forward_mail(session: Session, row: OutboundEmail) -> Mail:
    """An MSP message passed on to the user it left off. The text was fixed when it was queued (app/msp.py); this
    only checks the message is still one that was forwarded (it is public then) and that there is someone to send to."""
    ticket = _ticket_of(session, row)
    message = session.get(Message, row.about_message_id) if row.about_message_id else None
    if message is None or message.msp_forward != "forwarded" or message.visibility != MessageVisibility.PUBLIC:
        raise Unsendable("The message from the MSP is no longer one to pass on")
    if not row.body or not row.subject:
        raise Unsendable("The email has no text")
    _guard_recipient(row)
    body, files = _with_files(session, row, ticket)
    # automatic: it can go with no agent having looked at it, so receiving servers are told not to auto-reply.
    return Mail(
        to=row.to_address, cc=[], subject=row.subject, body=body, record=body, automatic=True,
        reference=ticket.reference, files=files,
    )


def build_mailbox_change_mail(session: Session, row: OutboundEmail) -> Mail:
    """The started or stopped email to the other person of a mailbox change. The text was fixed when it was queued (the admin
    templates, app/mailbox_changes.py); this only checks there is text and someone to send to. It carries no ticket content."""
    ticket = _ticket_of(session, row)
    if not row.body or not row.subject:
        raise Unsendable("The email has no text")
    _guard_recipient(row)
    return Mail(
        to=row.to_address, cc=[], subject=row.subject, body=row.body, record=row.body, automatic=True,
        reference=ticket.reference,
    )


# One builder per kind: it turns the row into the email, or raises Unsendable (never) or NotReady
# (not yet). A new kind of email is one builder and one entry here; the sending is shared.
BUILDERS: dict[str, Callable[[Session, OutboundEmail], Mail]] = {
    REPLY: build_message_mail,
    NOTICE: build_message_mail,
    SPLIT_NOTICE: build_split_notice_mail,
    MERGE_NOTICE: build_merge_notice_mail,
    RAISED_FOR: build_raised_for_mail,
    REQUESTER_CHANGED: build_requester_changed_mail,
    APPROVAL: build_approval_mail,
    APPROVAL_REMINDER: build_approval_reminder_mail,
    APPROVAL_OVERDUE: build_approval_overdue_mail,
    APPROVAL_WITHDRAWN: build_approval_withdrawn_mail,
    ACKNOWLEDGEMENT: build_acknowledgement_mail,
    CHASE: build_chase_mail,
    MSP_HANDOFF: build_msp_handoff_mail,
    MSP_RELEASE: build_msp_release_mail,
    MSP_FORWARD: build_msp_forward_mail,
    MAILBOX_CHANGE: build_mailbox_change_mail,
    FOLLOWER_UPDATE: build_follower_update_mail,
    FORWARD_ALREADY_LOGGED: build_forward_already_logged_mail,
    EMERGENCY_RESET: build_emergency_reset_mail,
}


# Kinds with an allowance of their own, counted per recipient (see cap_release).
PER_RECIPIENT_ALLOWANCE = (FOLLOWER_UPDATE, APPROVAL_REMINDER, MSP_FORWARD, FORWARD_ALREADY_LOGGED)


def automatic_cap(session: Session) -> int:
    return get_int_setting(session, AUTOMATIC_EMAIL_CAP) or 10


def cap_release(session: Session, row: OutboundEmail, now: datetime) -> Optional[datetime]:
    """None if this email may go. Otherwise when it may: this person has already had the most automatic
    emails of this sort allowed in the last 24 hours on this ticket, and the earliest moment the count
    drops below the limit is returned, so the email is held back, not lost. Counts those actually sent.
    Two separate allowances: the requester's own automatic mail (notices, receipts), and follower updates,
    counted per recipient, so a chatty follower cannot hold back the requester's resolution or approval
    notice, and each follower has a count of their own. Approval reminders are counted the same way, per approver."""
    if row.kind not in AUTOMATIC_TO_REQUESTER and row.kind not in PER_RECIPIENT_ALLOWANCE:
        return None
    kinds = (row.kind,) if row.kind in PER_RECIPIENT_ALLOWANCE else AUTOMATIC_TO_REQUESTER
    sent = session.exec(
        select(OutboundEmail.sent_at).where(
            OutboundEmail.ticket_id == row.ticket_id,
            OutboundEmail.kind.in_(kinds),
            func.lower(OutboundEmail.to_address) == row.to_address.strip().lower(),
            OutboundEmail.sent_at.is_not(None),
            OutboundEmail.sent_at >= now - CAP_WINDOW,
        ).order_by(OutboundEmail.sent_at)
    ).all()
    limit = automatic_cap(session)
    if len(sent) < limit:
        return None
    return sent[len(sent) - limit] + CAP_WINDOW


def describe_failure(error: Exception) -> str:
    """Why a send failed, without the address (httpx and Graph put it in their messages)."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"Graph answered {error.response.status_code}"
    return type(error).__name__


def is_permanent(error: Exception) -> bool:
    return (
        isinstance(error, httpx.HTTPStatusError)
        and 400 <= error.response.status_code < 500
        and error.response.status_code not in RETRYABLE_CLIENT_ERRORS
    )


def reply_was_refused(error: Exception) -> bool:
    """A reply that Graph will not make: the replied-to message is gone (404) or Graph refused the call (other 4xx). Those go as a
    fresh email instead. Not 401 (the app is not signed in, a fresh send would fail the same way) nor 408 and 429 (try later)."""
    return (
        isinstance(error, httpx.HTTPStatusError)
        and 400 <= error.response.status_code < 500
        and error.response.status_code not in (401, 408, 429)
    )


def send_through_graph(mail: Mail) -> None:
    headers = {"X-Ticket-Reference": mail.reference}
    if mail.automatic:
        headers["X-Auto-Response-Suppress"] = "All"  # tell the receiving Exchange not to auto-reply
    extra = {"attachments": mail.files} if mail.files else {}  # an MSP handoff or forward, or an agent reply with files
    if mail.reply_to:
        # A reply in the ticket's conversation (#350): the text is the `comment`, so the earlier mail is quoted below it.
        try:
            graph_client.reply_to_message(mail.reply_to, mail.to, mail.subject, mail.body, cc=mail.cc, headers=headers, **extra)
            return
        except Exception as error:
            if not reply_was_refused(error):
                raise  # other failures retry as any send does
            mail.thread_note = f"Sent as a new email: the reply was not possible ({describe_failure(error)})"
            mail.reply_gone = error.response.status_code in (404, 410)
    graph_client.send_mail(mail.to, mail.subject, mail.body, cc=mail.cc, headers=headers, **extra)


def record_only(mail: Mail) -> None:
    """The dev sink: nothing leaves the machine. The row keeps the text for /admin/outbound-mail."""


def give_up(row: OutboundEmail, reason: str) -> None:
    row.attempts = MAX_ATTEMPTS
    row.last_error = reason


def _next_due(session: Session, now: datetime) -> Optional[OutboundEmail]:
    return session.exec(
        select(OutboundEmail)
        .where(
            OutboundEmail.sent_at.is_(None),
            OutboundEmail.attempts < MAX_ATTEMPTS,
            or_(OutboundEmail.next_attempt_at.is_(None), OutboundEmail.next_attempt_at <= now),
        )
        .order_by(OutboundEmail.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()


def _learn_sent_id(session: Session, row: OutboundEmail, recent_sent: Callable[[], list[dict]]) -> None:
    """Best effort, after the email is committed as sent: read the newest Sent Items messages and note the id of this one's copy, so the
    next email can reply to it. A failure changes nothing (the email-reactions job finds the id on its next run)."""
    try:
        if claim_sent_copy(session, row, recent_sent()):
            session.commit()
    except Exception:
        session.rollback()
        log.warning("Email %s: could not read its Sent Items id", row.id)


def deliver_mail(
    session: Session,
    send: Optional[Callable[[Mail], None]] = None,
    limit: int = BATCH,
    now: Optional[datetime] = None,
    recent_sent: Optional[Callable[[], list[dict]]] = None,
) -> tuple[int, int]:
    """Sends the oldest queued emails that are due, up to `limit`, one at a time and committing after
    each. Returns (sent, failed). A failure waits longer each time and is given up on at once when
    Graph refuses the message itself; a row that can never go (Unsendable, over the cap) is given up
    with its reason. With MAIL_SENDING off it does nothing. `recent_sent` reads the newest Sent Items messages, to learn the Graph id of
    the copy of what just went (#350); by default Graph's, and only when sending through Graph."""
    if settings.mail_sending == "off":
        return 0, 0
    if send is None:
        if settings.mail_sending == "dev":
            send = record_only
        elif settings.graph_configured and settings.graph_shared_mailbox:
            send = send_through_graph
            recent_sent = recent_sent or graph_client.recent_sent_items
        else:
            log.warning("Emails are waiting but GRAPH_* and GRAPH_SHARED_MAILBOX are not all set in this process")
            return 0, 0
    now = now or datetime.now(timezone.utc)
    sent = failed = 0
    for _ in range(limit):
        row = _next_due(session, now)
        if row is None:
            break
        row_id = row.id
        builder = BUILDERS.get(row.kind)
        try:
            if builder is None:
                raise Unsendable("Unknown kind")
            release = cap_release(session, row, now) if row.cap_override_at is None else None  # "Send anyway" (#349): this row only
            if release is not None:
                # Held back until the day's count allows it: not a failure and no try used.
                row.last_error = HELD_BACK
                row.next_attempt_at = release
                session.add(row)
                session.commit()
                continue
            if now - row.created_at < FILES_WAIT and has_pending(session, row.message_id, row.about_message_id):
                # The message came with files the worker has not stored yet: the mail goes with them, or without after FILES_WAIT.
                # Not a failure and no try used.
                row.last_error = WAITING_FOR_FILES
                row.next_attempt_at = now + FILES_RECHECK
                session.add(row)
                session.commit()
                continue
            mail = builder(session, row)
            if row.kind in THREADED_KINDS:
                # The latest email on the ticket every recipient was already on, else a fresh email (app/mail_threading.py).
                mail.reply_to = reply_target(session, row, [mail.to, *mail.cc])
        except Unsendable as reason:
            give_up(row, str(reason))
            failed += 1
        except NotReady as reason:
            if now - row.created_at > NOT_READY_LIMIT:
                give_up(row, f"Gave up after {NOT_READY_LIMIT.days} days: {reason}")
                failed += 1
            else:
                row.last_error = str(reason)
                row.next_attempt_at = now + NOT_READY_WAIT
        except Exception as error:
            # A bug or a database error on this one email must not block the ones behind it: the
            # failed transaction is rolled back and the row backs off like any other failure.
            log.exception("Email %s could not be built", row_id)
            session.rollback()
            row = session.get(OutboundEmail, row_id)
            row.attempts += 1
            row.last_error = f"Could not be built: {type(error).__name__}"
            row.next_attempt_at = now + timedelta(minutes=min(2**row.attempts, MAX_BACKOFF_MINUTES))
            failed += 1
        else:
            try:
                send(mail)
            except Exception as error:
                row.attempts += 1
                row.last_error = describe_failure(error)
                if is_permanent(error):
                    row.attempts = MAX_ATTEMPTS
                else:
                    row.next_attempt_at = now + timedelta(minutes=min(2**row.attempts, MAX_BACKOFF_MINUTES))
                log.warning("Email %s failed (attempt %s): %s", row.id, row.attempts, row.last_error)
                failed += 1
            else:
                # What was sent is kept only for an email that went, so a failed row never shows
                # text that nobody received.
                row.subject, row.cc, row.body = mail.subject, ", ".join(mail.cc) or None, mail.record
                row.sent_at = datetime.now(timezone.utc)
                row.last_error = None
                # A target that failed for another reason (a bad attachment, say) is not kept: it must stay usable (reply_target).
                keep = mail.reply_to if not mail.thread_note or mail.reply_gone else None
                row.reply_to_graph_id, row.thread_note = keep, mail.thread_note
                if row.kind in (REPLY, NOTICE):
                    # What a reaction to it means (#299), decided now like a Teams message's kind: an agent's email is queued before the
                    # status it sets, so the ticket's status only settles by the time it goes.
                    from app.reactions import kind_of_requester_message

                    ticket = session.get(Ticket, row.ticket_id) if row.ticket_id else None
                    row.reaction_kind = kind_of_requester_message(ticket) if ticket is not None else None
                sent += 1
        session.add(row)
        session.commit()  # now, so an email that went is recorded even if the next one fails
        if row.sent_at is not None and row.graph_message_id is None and row.kind in THREADED_KINDS and recent_sent is not None:
            _learn_sent_id(session, row, recent_sent)
    return sent, failed
