"""Queuing email out of the shared mailbox (phase 3D). Nothing here commits, and nothing here sends:
the worker's mail job (app/mail.py) builds each email when it goes and sends it.

The places that record a reply, a notice, an approval request or a "ticket raised for you" call
these in the same transaction, so what was recorded and what is emailed cannot disagree. With
MAIL_SENDING off nothing is queued, so switching it on later does not send a backlog.

This module imports no other app module that sends or decides what may be emailed (messages.py
does that), so messages.py can call it without a cycle.
"""

from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.config import settings
from app.models import ApprovalVote, Attachment, Message, OutboundEmail, Ticket, TicketApproval, User, UserRole
from app.notification_settings import APPROVAL_OVERDUE as OVERDUE_EVENT, EMAIL, is_enabled, wants_approval_email
from app.reactions import AWAITING_USER

REPLY = "reply"  # an agent's email to the requester (counts as a first response)
NOTICE = "notice"  # an automatic message to the requester (an approval decision, say)
RAISED_FOR = "raised_for_you"  # "an agent raised a ticket for you"
APPROVAL = "approval"  # asks an approver to approve or decline
APPROVAL_REMINDER = "approval_reminder"  # chases an approver who has not answered
APPROVAL_OVERDUE = "approval_overdue"  # tells a super admin a request has waited too long for its approvers
APPROVAL_WITHDRAWN = "approval_withdrawn"  # tells an approver the requester withdrew the request
ACKNOWLEDGEMENT = "acknowledgement"  # "your issue has been logged", once, for a ticket that arrived by email
MERGE_NOTICE = "merge_notice"  # "your request was merged into INC-8", an automatic notice that goes before triage (messages.EMAIL_BEFORE_TRIAGE, #381)
SPLIT_NOTICE = "split_notice"  # "your request was split into separate tickets", an automatic notice that goes before triage (messages.EMAIL_BEFORE_TRIAGE, `can_email_now`)
CHASE = "chase"  # "is this still an issue?" to the requester of a ticket Awaiting user (app/auto_close_chase.py)
MSP_HANDOFF = "msp_handoff"  # a ticket sent to the MSP (app/msp.py); the text is fixed when it is queued
MSP_RELEASE = "msp_release"  # "no longer needed", to the MSP, when IT resolved, closed or took back a ticket (app/msp_actions.py); the text is fixed when queued
MSP_FORWARD = "msp_forward"  # an MSP message the user was left off, passed on to them (app/msp.py); the text is fixed when queued
EMERGENCY_RESET = "emergency_reset"  # tells an agent their emergency password was cleared when outage mode ended (app/outage.py); about no ticket
REQUESTER_CHANGED = "requester_changed"  # "this ticket is now yours", to the new requester (app/requester_change.py)
MAILBOX_CHANGE = "mailbox_change"  # tells the other person of a scheduled mailbox change it started or stopped (app/mailbox_changes.py); the text is fixed when queued
FORWARD_ALREADY_LOGGED = "forward_already_logged"  # "this was already logged as INC-8", to someone whose empty forward joined an open ticket (#380); to the forwarder, not the requester
FOLLOWER_UPDATE = "follower_update"  # an inbound update passed to someone who was not on the mail it came in; sent before triage too (messages.EMAIL_BEFORE_TRIAGE)
# Every kind above: what `OutboundEmail.kind` may hold (its CHECK constraint, app/models.py; tests/test_schema_values.py).
KINDS = (
    REPLY, NOTICE, RAISED_FOR, APPROVAL, APPROVAL_REMINDER, APPROVAL_OVERDUE, APPROVAL_WITHDRAWN, ACKNOWLEDGEMENT, MERGE_NOTICE,
    SPLIT_NOTICE, CHASE, MSP_HANDOFF, MSP_RELEASE, MSP_FORWARD, EMERGENCY_RESET, REQUESTER_CHANGED, MAILBOX_CHANGE,
    FORWARD_ALREADY_LOGGED, FOLLOWER_UPDATE,
)

# Kinds that go to the requester without an agent having just written them. These are what the
# per-ticket cap counts; an agent's own reply never is.
AUTOMATIC_TO_REQUESTER = (NOTICE, RAISED_FOR, ACKNOWLEDGEMENT, CHASE, SPLIT_NOTICE, MERGE_NOTICE, REQUESTER_CHANGED)


def is_on() -> bool:
    return settings.mail_sending != "off"


def queue_message(session: Session, message: Message, ticket: Ticket, kind: Optional[str] = None) -> Optional[OutboundEmail]:
    """Queues the email for a public outbound message: an agent's reply (it has an author) or an
    automatic notice (it has none), or the kind the caller names (the split notice). One email per message,
    enforced by the database."""
    if not is_on():
        return None
    session.flush()  # the message needs its id
    # The files an agent attached to the reply (app/messages.attach_files) go with it; fixed now, like the MSP's.
    files = session.exec(
        select(Attachment.id).where(Attachment.message_id == message.id, Attachment.is_inline.is_(False)).order_by(Attachment.id)
    ).all()
    row = OutboundEmail(
        kind=kind or (REPLY if message.author_user_id is not None else NOTICE),
        ticket_id=ticket.id,
        message_id=message.id,
        to_address=ticket.requester_email,
        attachment_ids=list(files) or None,
    )
    session.add(row)
    return row


def queue_raised_for(session: Session, ticket: Ticket) -> Optional[OutboundEmail]:
    """Queues "an agent raised a ticket for you". Whether the person is to be told is asked again
    when it is sent (raising.should_tell_requester), so a later opt-out wins."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(kind=RAISED_FOR, ticket_id=ticket.id, to_address=ticket.requester_email)
    session.add(row)
    return row


def queue_requester_changed(session: Session, ticket: Ticket) -> Optional[OutboundEmail]:
    """Queues the email telling the new requester a ticket is now theirs. Only the one agent's tick asks for it; nothing
    goes to the old requester. Whether it is still right to send is asked again when it is built (mail.py)."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(kind=REQUESTER_CHANGED, ticket_id=ticket.id, to_address=ticket.requester_email)
    session.add(row)
    return row


def queue_approval(session: Session, vote: ApprovalVote, approver: User) -> Optional[OutboundEmail]:
    """Queues the email asking one voter (one email per member). The link in it is made when it is sent.
    Nothing is queued for someone who switched these emails off; the request still shows in their portal."""
    return _queue_to_approver(session, APPROVAL, vote, approver)


def _queue_to_approver(session: Session, kind: str, vote: ApprovalVote, approver: User) -> Optional[OutboundEmail]:
    """The one rule for an email that asks an approver (the request or a reminder): mail on, and the person
    wants approval emails. Nothing else decides who is asked."""
    if not is_on() or not wants_approval_email(session, approver):
        return None
    session.flush()
    approval = session.get(TicketApproval, vote.approval_id)
    row = OutboundEmail(kind=kind, ticket_id=approval.ticket_id, vote_id=vote.id, to_address=approver.email)
    session.add(row)
    return row


def queue_approval_reminder(session: Session, vote: ApprovalVote, approver: User) -> Optional[OutboundEmail]:
    """Queues a reminder to one voter who has not answered (app/approval_reminders.py decides when). None
    when mail is off or the person switched approval emails off; the caller then does not count a reminder.
    Whether it is still wanted is asked again when it is sent."""
    return _queue_to_approver(session, APPROVAL_REMINDER, vote, approver)


def queue_approval_withdrawn(session: Session, vote: ApprovalVote, approver: User) -> Optional[OutboundEmail]:
    """Queues "the request you were asked to approve was withdrawn" for one voter who had not answered.
    Only for a voter whose approval email was sent, and it follows the same preference as that email (wants_approval_email)."""
    if not is_on() or not wants_approval_email(session, approver):
        return None
    session.flush()
    asked = session.exec(
        select(OutboundEmail.id).where(
            OutboundEmail.kind == APPROVAL, OutboundEmail.vote_id == vote.id, OutboundEmail.sent_at.is_not(None)
        ).limit(1)
    ).first()
    if asked is None:
        return None  # the approval email never went out (the one still queued is dropped), so there is nothing to take back
    approval = session.get(TicketApproval, vote.approval_id)
    row = OutboundEmail(kind=APPROVAL_WITHDRAWN, ticket_id=approval.ticket_id, vote_id=vote.id, to_address=approver.email)
    session.add(row)
    return row


def queue_approval_overdue(session: Session, ticket: Ticket, admin: User) -> Optional[OutboundEmail]:
    """Queues the "this request has waited too long" email to one super admin (app/approval_reminders.py decides
    when, once per approval). None when mail is off or they switched it off in their notification settings. Whether
    it is still wanted is asked again when it is sent (mail.build_approval_overdue_mail)."""
    if not is_on() or admin.role != UserRole.SUPER_ADMIN or not is_enabled(session, admin, OVERDUE_EVENT, EMAIL):
        return None
    session.flush()
    row = OutboundEmail(kind=APPROVAL_OVERDUE, ticket_id=ticket.id, to_address=admin.email)
    session.add(row)
    return row


def queue_acknowledgement(session: Session, ticket: Ticket, cc: Optional[list[str]] = None) -> Optional[OutboundEmail]:
    """Queues the one "your issue has been logged" receipt for a ticket opened by someone's email.
    A deliberate exception to "no email until triaged": it carries no ticket content (see
    mail.build_acknowledgement_mail). The caller decides the mail came from a real person
    (inbound.py does, after its loop guards); this only makes sure a ticket is told once. `cc` is the followers
    added from the opening email (#375), decided now and kept on the row, so a later change to the follower list
    changes nobody's copy; the requester and duplicates are dropped."""
    if not is_on():
        return None
    session.flush()
    already = session.exec(
        select(OutboundEmail.id).where(OutboundEmail.ticket_id == ticket.id, OutboundEmail.kind == ACKNOWLEDGEMENT)
    ).first()
    if already is not None:
        return None
    requester = ticket.requester_email.strip().lower()
    copied = [a for a in dict.fromkeys(a.strip().lower() for a in cc or []) if a and a != requester]
    row = OutboundEmail(
        kind=ACKNOWLEDGEMENT, ticket_id=ticket.id, to_address=ticket.requester_email, cc=", ".join(copied) or None
    )
    session.add(row)
    return row


def queue_emergency_reset(session: Session, user: User) -> Optional[OutboundEmail]:
    """Queues "outage mode has ended, set a new emergency password" for one agent. Whether it is still wanted
    is asked again when it is sent (mail.build_emergency_reset_mail)."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(kind=EMERGENCY_RESET, ticket_id=None, to_address=user.email)
    session.add(row)
    return row


def queue_chase(session: Session, ticket: Ticket) -> Optional[OutboundEmail]:
    """Queues the "is this still an issue?" email (app/auto_close_chase.py decides when and only once per
    wait). Whether it is still wanted is asked again when it is sent (mail.build_chase_mail)."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(kind=CHASE, ticket_id=ticket.id, to_address=ticket.requester_email, reaction_kind=AWAITING_USER)
    session.add(row)
    return row


def queue_forward_already_logged(session: Session, ticket: Ticket, to_address: str) -> Optional[OutboundEmail]:
    """Queues "this was already logged as {reference}" to the forwarder whose empty forward joined the ticket (#380). Whether to
    send it at all is the caller's (the admin setting); whether it is still wanted is asked again when it is sent."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(kind=FORWARD_ALREADY_LOGGED, ticket_id=ticket.id, to_address=to_address.strip().lower())
    session.add(row)
    return row


def queue_follower_update(session: Session, ticket: Ticket, message: Message, to_address: str) -> Optional[OutboundEmail]:
    """Queues one person's copy of an inbound update (app/follower_updates.py picks who). One per
    person per message, enforced by the database, so a replay queues nothing. Whether they are still
    to be told, and whether the message is one the requester may see, is asked again when it is sent."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(
        kind=FOLLOWER_UPDATE, ticket_id=ticket.id, about_message_id=message.id, to_address=to_address.strip().lower()
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        return None
    return row


def queue_mailbox_change_mail(
    session: Session, ticket: Ticket, to_address: str, subject: str, body: str
) -> Optional[OutboundEmail]:
    """Queues the "mailbox access started / stopped" email to the other person of a scheduled mailbox change, with the
    text built by app/mailbox_changes.py from the admin templates. It is about the request ticket but is not a message on it
    (the person is not the requester and must not see the ticket). None when mail is off."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(
        kind=MAILBOX_CHANGE, ticket_id=ticket.id, to_address=to_address.strip().lower(), subject=subject, body=body,
    )
    session.add(row)
    return row


def queue_msp_handoff(
    session: Session, ticket: Ticket, to_address: str, cc: list[str], subject: str, body: str,
    attachment_ids: Optional[list[int]] = None,
) -> Optional[OutboundEmail]:
    """Queues the email to the MSP with the text built by app/msp.py (the one the agent previewed, or the preview is shown again): unlike
    the other kinds it is not rebuilt when sent, since the thread then would differ from what was agreed to go.
    None when mail is off."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(
        kind=MSP_HANDOFF, ticket_id=ticket.id, to_address=to_address, cc=", ".join(cc) or None, subject=subject, body=body,
        attachment_ids=list(attachment_ids or []) or None,
    )
    session.add(row)
    return row


def queue_msp_release(
    session: Session, ticket: Ticket, to_address: str, cc: list[str], subject: str, body: str
) -> Optional[OutboundEmail]:
    """Queues the "no longer needed" email to the MSP with the text built by app/msp_actions.py (the one the agent
    previewed), under the same subject as the handoff so their system files it on their ticket. Unlike the handoff it
    is sent whatever the ticket's status is now (it is about the ticket having left the MSP). None when mail is off."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(
        kind=MSP_RELEASE, ticket_id=ticket.id, to_address=to_address, cc=", ".join(cc) or None, subject=subject, body=body,
    )
    session.add(row)
    return row


def queue_msp_forward(
    session: Session, ticket: Ticket, message: Message, to_address: str, subject: str, body: str,
    attachment_ids: Optional[list[int]] = None,
) -> Optional[OutboundEmail]:
    """Queues the user's copy of a message from the MSP that left them off, with the text built by app/msp.py (the
    one an agent previewed, or the one the out-of-hours forward sent without a preview). One per message, enforced by
    the database, so a replay forwards nothing twice. None when mail is off."""
    if not is_on():
        return None
    session.flush()
    row = OutboundEmail(
        kind=MSP_FORWARD, ticket_id=ticket.id, about_message_id=message.id, to_address=to_address.strip().lower(),
        subject=subject, body=body, attachment_ids=list(attachment_ids or []) or None,
    )
    session.add(row)
    return row
