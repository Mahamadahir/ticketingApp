"""Everything about the messages on a ticket: emailing the requester, internal
notes, what the requester is allowed to see, and the agent timeline.

Rules that live here and nowhere else:
- Only requester_visible_messages may feed the portal or outbound mail. It
  returns PUBLIC messages only, so an internal note cannot reach either.
- A ticket cannot be emailed until it is triaged (`can_email_now`). Notes can be added any time. The exceptions are
  the kinds in `EMAIL_BEFORE_TRIAGE`: the split notice (an automatic "your request was split" that says nothing hidden)
  and the follower update (what the requester or another follower wrote, passed on to a follower who was not on it).
  Both are sent whether or not the ticket is triaged yet.
- Which messages show on which ticket of a split request (_shared_conversation), the
  one thread subject (thread_subject) and the "About:" line (about_labels).
- What a requester is told about a ticket's state, in plain words: `requester_status` (the one mapping from the
  internal status to the wording and chip tone, used on every portal page) and `requester_last_update` (the
  "last update" line of My requests). Both are built from requester-visible facts only.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func
from sqlmodel import Session, select

from app.attachments import NewFile, store_attachment
from app.audit import log_action
from app.followers import copyable_followers
from app.models import (
    FINISHED_STATUSES,
    Message,
    MessageDirection,
    MessageVisibility,
    Ticket,
    TicketEvent,
    TicketStatus,
    TicketType,
    User,
)
from app.request_questions import answer_rows
from app.notifications import notify_agent_emailed, notify_reply, withdraw_mentions
from app.outbox import FOLLOWER_UPDATE, MERGE_NOTICE, SPLIT_NOTICE
from app.settings_store import AUTO_CLOSE_AFTER_DAYS, AUTO_CLOSE_ENABLED, MERGE_EMAIL_ENABLED, SPLIT_EMAIL_ENABLED, count_setting, get_flag
from app.sla import note_first_response
from app.ticket_types import scheduled_date
from app.time_zones import format_long_date, relative_time
from app.reply_channel import AGENT, EMAIL, MESSAGE_CHANNELS, PORTAL, SYSTEM, TEAMS_CHANNEL, queue_reply, route_for
from app.storage import Storage, get_storage
from app.ticket_service import NotTriaged, record_event
from app.visibility import Access, is_untriaged, ticket_access, visible_ticket_condition


def is_triaged(ticket: Ticket) -> bool:
    # One definition of "untriaged", shared with access control (visibility.py),
    # so the two cannot disagree. A ticket is triaged once someone saves the triage
    # panel (triaged_at); the per-inbox routing change narrows it in the same place.
    return not is_untriaged(ticket)


def _record(
    session: Session,
    ticket: Ticket,
    *,
    sender: str,
    body: str,
    direction: MessageDirection,
    visibility: MessageVisibility,
    channel: str,
    author_user_id: Optional[int] = None,
    cc: Optional[str] = None,
    visible_note: bool = False,
) -> Message:
    """The one place a Message is built, so the invariants cannot drift: an
    internal note is always agents-only, any new message touches the ticket, and every message records its
    channel (required, so a new way of creating one cannot forget it; tests/test_message_channel.py guards that
    nothing else builds a Message)."""
    if direction == MessageDirection.INTERNAL and visibility != MessageVisibility.AGENTS_ONLY:
        raise ValueError("An internal message must be agents-only")
    if channel not in MESSAGE_CHANNELS:
        raise ValueError(f"Unknown channel {channel}")

    message = Message(
        ticket_id=ticket.id,
        sender=sender,
        body=body,
        direction=direction,
        visibility=visibility,
        author_user_id=author_user_id,
        cc=cc,
        channel=channel,
        visible_note=visible_note,
    )
    session.add(message)
    ticket.updated_at = datetime.now(timezone.utc)
    session.add(ticket)
    return message


# Outbox kinds (app/outbox.py) that go to the requester even though the ticket is not triaged. A deliberate exception to "no
# email until triaged", decided here and nowhere else: the split notice carries only the new references and subjects the
# requester themselves caused, and is sent when an agent splits an untriaged ticket (#259). The follower update is the
# second (#378): it only passes on what the requester or another follower wrote (never IT's own content), so holding it
# would leave followers out of the conversation. The merge notice is the third (#381): it only says which ticket the request
# was merged into, and the merged ticket may never have been triaged. The acknowledgement is the other automatic receipt that
# does not wait; it has its own builder and carries no ticket content.
EMAIL_BEFORE_TRIAGE = (SPLIT_NOTICE, FOLLOWER_UPDATE, MERGE_NOTICE)


def can_email_now(ticket: Ticket, kind: Optional[str] = None) -> bool:
    """Whether an email of this outbox kind may go to the requester of this ticket now: once it is triaged, or at any
    time for a kind in EMAIL_BEFORE_TRIAGE."""
    return is_triaged(ticket) or kind in EMAIL_BEFORE_TRIAGE


class EmptyEmail(ValueError):
    """The agent tried to email the requester with nothing to say."""


class UnknownRecipient(ValueError):
    """The agent asked to copy an address that is not a follower of the ticket."""


def _copied_followers(session: Session, ticket: Ticket, cc_emails: Optional[list[str]]) -> list:
    """Who an email on this ticket copies: every follower, or only those the agent left
    ticked (internal followers are always copied). The one place this is worked out, so the
    preview and the email that is then sent cannot disagree."""
    candidates = copyable_followers(session, ticket)
    if cc_emails is None:
        return candidates
    wanted = {address.strip().lower() for address in cc_emails}
    unknown = wanted - {f.email for f in candidates}
    if unknown:
        raise UnknownRecipient(", ".join(sorted(unknown)))
    return [f for f in candidates if f.is_internal or f.email in wanted]


@dataclass
class EmailPreview:
    """What email_requester would send, for the "are you sure?" step. Nothing is recorded."""

    to: str
    cc: list[str]
    subject: str
    about: Optional[str]
    body: str
    status_after: Optional[TicketStatus] = None  # the status sending would set; None: left as it is
    by_teams: bool = False  # the message would go to the requester's chat with the bot
    also_email: bool = True  # and by email (always, unless it goes to Teams only)
    files: Optional[list] = None  # (name, size) of each file that would be attached, set by the caller that holds them
    header: str = ""  # the header the email starts with (email_header), "" when it goes to Teams only; not part of `body`
    signature: str = ""  # the agent's signature (agent_signature), "" when it goes to Teams only; not part of `body`, which is what is recorded

    @property
    def body_as_sent(self) -> str:
        """The text as the email will carry it (the body, then the signature), for the preview."""
        return with_signature(self.body, self.signature)


# The statuses an agent may pick when emailing the requester or adding a note. New is left only by
# triage, Awaiting approval only by the approvers, and Resolved and Closed only by the Resolve
# action (app/resolution.py), so none of those is offered.
STATUS_CHOICES = (
    TicketStatus.OPEN,
    TicketStatus.IN_PROGRESS,
    TicketStatus.AWAITING_USER,
    TicketStatus.WITH_SUPPLIER,
    TicketStatus.WITH_MSP,
    TicketStatus.SCHEDULED,
)


class BadStatusChoice(Exception):
    """The status asked for cannot be set from an email or a note."""


def status_choices(session: Session, ticket: Ticket) -> list[TicketStatus]:
    """The statuses the Reply to user and Add note dropdowns offer for this ticket; empty means no
    dropdown and the status is left alone: an untriaged ticket, one waiting for approval, a
    finished one, or an original whose status follows its sub-tickets (app/splitting.py)."""
    from app.splitting import has_sub_tickets

    if not is_triaged(ticket) or ticket.status not in STATUS_CHOICES or has_sub_tickets(session, ticket):
        return []
    return list(STATUS_CHOICES)


def default_status_after_email(ticket: Ticket) -> TicketStatus:
    """Emailing the user normally means we are now waiting on them, so Open and In progress default
    to Awaiting user. With supplier, With MSP, Scheduled and Awaiting user stay as they are."""
    if ticket.status in (TicketStatus.OPEN, TicketStatus.IN_PROGRESS):
        return TicketStatus.AWAITING_USER
    return ticket.status


def chosen_status(
    session: Session, ticket: Ticket, requested: Optional[str], default: TicketStatus
) -> Optional[TicketStatus]:
    """The status an email or note should move the ticket to, or None to leave it. requested is the
    dropdown's value ("" or None: not sent, so the default applies, which is how a request without the
    dropdown still behaves). Anything not offered for this ticket is refused."""
    choices = status_choices(session, ticket)
    requested = (requested or "").strip()
    if not requested:
        target = default if choices else ticket.status
    else:
        try:
            target = TicketStatus(requested)
        except ValueError:
            raise BadStatusChoice("That is not a status")
        if target != ticket.status and target not in choices:
            raise BadStatusChoice(f"The status cannot be set to {target.value.replace('_', ' ')} here")
    return None if target == ticket.status else target


def preview_email(
    session: Session,
    ticket: Ticket,
    body: str,
    cc_emails: Optional[list[str]] = None,
    next_status: Optional[str] = None,
    author: Optional[User] = None,
) -> EmailPreview:
    """Checks an email exactly as email_requester does and returns what it would send. `author` is the agent who
    would send it (named in the header)."""
    if not is_triaged(ticket):
        raise NotTriaged()
    if not body.strip():
        raise EmptyEmail()
    chosen = _copied_followers(session, ticket, cc_emails)
    status_after = chosen_status(session, ticket, next_status, default_status_after_email(ticket))
    route = route_for(session, ticket, automatic=False, copies_followers=bool(chosen))
    return EmailPreview(
        to=ticket.requester_email,
        cc=[f.email for f in chosen],
        subject=mail_subject(session, ticket),
        about=about_text(ticket) if in_a_split(session, ticket) else None,
        body=body,
        status_after=status_after,
        by_teams=route.teams,
        also_email=route.email,
        # Shown only when it goes by email; a Teams-only reply carries no header.
        header=email_header(session, ticket, HEADER_AGENT, author.display_name if author else None) if route.email else "",
        signature=agent_signature(session, author.display_name, author.job_title) if author is not None and route.email else "",
    )


def reply_hint(session: Session, ticket: Ticket, requester_name: Optional[str], candidates: list) -> str:
    """The line above the Reply to user form: where the reply will go, worked out by the same `route_for` the preview uses, with
    every follower copied (how the form starts). The preview stays the final word, since unticking followers can change the route."""
    followers = len(candidates)
    route = route_for(session, ticket, automatic=False, copies_followers=followers > 0)
    plural = "" if followers == 1 else "s"
    if not route.teams:
        return f"Goes to {ticket.requester_email} by email and is copied to {followers} follower{plural}."
    name = requester_name or ticket.requester_email
    copied = f", copied to {followers} follower{plural}" if followers else ""
    hint = f"Goes to {name} in Teams and by email{copied}." if route.email else f"Goes to {name} in Teams."
    # Internal followers are always copied and cannot be unticked, so with one the advice would not work.
    can_untick_all = not any(f.is_internal for f in candidates)
    if followers and can_untick_all and route.email and not route_for(session, ticket, automatic=False, copies_followers=False).email:
        hint += " Leave everyone unticked to send it only in Teams."  # the copy to followers is what adds the email
    return hint


def in_a_split(session: Session, ticket: Ticket) -> bool:
    """Whether the ticket is a part of a split request, or the original of one."""
    return ticket.split_from_id is not None or session.exec(
        select(Ticket.id).where(Ticket.split_from_id == ticket.id).limit(1)
    ).first() is not None


def email_requester(
    session: Session, ticket: Ticket, author: User, body: str, cc_emails: Optional[list[str]] = None,
    bell: bool = True, files: Optional[list[NewFile]] = None, storage: Optional[Storage] = None,
) -> Message:
    """A public message from an agent to the requester. Records it and queues the email
    (app/outbox.py); the worker sends it (app/mail.py).

    Every follower is copied unless the agent unticks them for this email: pass
    cc_emails as the addresses to copy (None means all of them). Unticking does not
    remove anyone as a follower. Internal followers are agents and are always
    copied. The list is recorded on the message, so the timeline shows exactly who
    received it even if the followers change later. The requester and the followers with an account get a bell
    entry (#130) unless bell is False: the caller then tells them itself, or says something more specific
    (the status it sets next, the resolution).

    `files` are the agent's attachments (already checked by app/reply_files.py): stored on the new message before the
    email is queued, so the email carries them (app/outbox.queue_message), and the Teams copy points to the portal
    (app/teams.requester_message_post). The reply route records where it went on the message (`channel`)."""
    if not is_triaged(ticket):
        raise NotTriaged()
    if not body.strip():
        raise EmptyEmail()

    chosen = _copied_followers(session, ticket, cc_emails)
    cc = ", ".join(f.email for f in chosen) or None
    note_first_response(ticket, datetime.now(timezone.utc))
    # Where it will go is decided now (the same rule `queue_reply` applies below, in this transaction) and recorded on the message.
    route = route_for(session, ticket, automatic=False, copies_followers=bool(cc))
    message = _record(
        session, ticket, sender=author.display_name, body=body, author_user_id=author.id,
        direction=MessageDirection.OUTBOUND, visibility=MessageVisibility.PUBLIC, cc=cc,
        channel=TEAMS_CHANNEL if route.teams else EMAIL,
    )
    attach_files(session, ticket, message, author, files, storage)
    queue_reply(session, message, ticket)
    if bell:
        notify_agent_emailed(session, ticket, author.email)
    return message


def attach_files(
    session: Session, ticket: Ticket, message: Message, author: User, files: Optional[list[NewFile]],
    storage: Optional[Storage] = None,
) -> list:
    """Stores an agent's files on the message they wrote, each through `store_attachment` (the one place a file is checked).
    The files were checked when chosen, so a refusal here is a bug and propagates. Adds rows; the caller commits."""
    if not files:
        return []
    session.flush()  # the message needs its id
    storage = storage or get_storage()
    return [
        store_attachment(session, storage, ticket=ticket, filename=item.filename, data=item.data, message=message, uploaded_by=author)
        for item in files
    ]


def record_notice(
    session: Session, ticket: Ticket, body: str, copy_followers: bool = False, kind: Optional[str] = None
) -> Message:
    """An automatic public message to the requester (an approval decision, say). Not an agent's
    email, so it does not count as a first response. It is queued as an email too. Followers are
    copied only when copy_followers is set (an automatic resolution does), by the same rule as an
    agent's email. `kind` is the outbox kind when it is not the plain notice (the split notice)."""
    cc = None
    if copy_followers:
        cc = ", ".join(f.email for f in _copied_followers(session, ticket, None)) or None
    message = _record(
        session, ticket, sender="IT Support (automatic)", body=body,
        direction=MessageDirection.OUTBOUND, visibility=MessageVisibility.PUBLIC, cc=cc, channel=SYSTEM,
    )
    queue_reply(session, message, ticket, kind)
    return message


def record_system_note(session: Session, ticket: Ticket, body: str) -> Message:
    """An internal note written by the system (no author): agents only, never shown to the requester or emailed. Used where the
    app has something for the team that must not reach the requester, such as a raw Exchange error (app/mailbox_changes.py).
    Does not commit."""
    return _record(
        session, ticket, sender="IT Support (automatic)", body=body,
        direction=MessageDirection.INTERNAL, visibility=MessageVisibility.AGENTS_ONLY, channel=SYSTEM,
    )


def record_split_notice(session: Session, original: Ticket, parts: list[Ticket]) -> Optional[Message]:
    """The automatic "your request was split" notice to the requester of `original`, listing each new part's reference and
    subject, copying the followers like any email on the ticket. Nothing when the `split_email_enabled` setting is off.
    It is recorded on the original (so its timeline and the requester's portal show it) and queued like any notice, so it
    counts towards the automatic email cap, and it is allowed before triage (EMAIL_BEFORE_TRIAGE). The words are the admin
    template `split_notice`, filled in now. Does not commit."""
    from app.email_templates import render_template, ticket_values  # here, as email_header does

    if not parts or not get_flag(session, SPLIT_EMAIL_ENABLED):
        return None
    listing = "\n".join(f"{part.reference} {part.subject}" for part in parts)
    body = render_template(session, "split_notice", {**ticket_values(original), "new_tickets": listing}).body
    return record_notice(session, original, body, copy_followers=True, kind=SPLIT_NOTICE)


def merge_notice_text(session: Session, merged: list[Ticket], survivor: Ticket) -> tuple[str, str]:
    """(subject, body) of the merge notice for one requester whose tickets `merged` were merged into `survivor`: the admin template
    `merge_notice` filled in, and a line naming each further ticket of the same person. The one place the text is made, so the preview
    on the merge page and the email cannot differ."""
    from app.email_templates import render_template, ticket_values  # here, as email_header does

    first = merged[0]
    values = {**ticket_values(first), "survivor_reference": survivor.reference, "survivor_subject": survivor.subject}
    rendered = render_template(session, "merge_notice", values)
    body = rendered.body
    if len(merged) > 1:
        body += "\n\nThe same applies to your other requests: " + "; ".join(f"{t.reference} ({t.subject})" for t in merged[1:]) + "."
    return rendered.subject, body


def record_merge_notice(session: Session, merged: list[Ticket], survivor: Ticket) -> Optional[Message]:
    """The automatic "your request was merged" notice (#381) to the requester of `merged[0]`, about it and, when the same requester had
    more than one ticket merged, about each (one email per person). It says which ticket their request is handled on now and that a
    reply there reaches IT Support; it is recorded on the first merged ticket (so its timeline and the requester's portal show it)
    and queued like any notice: counted towards the automatic email cap, allowed before triage (EMAIL_BEFORE_TRIAGE), under the
    merged ticket's own reference so it threads into the conversation the requester already has. Nothing when `merge_email_enabled`
    is off. The words are the admin template `merge_notice`, filled in now. Does not commit."""
    if not merged or not get_flag(session, MERGE_EMAIL_ENABLED):
        return None
    _, body = merge_notice_text(session, merged, survivor)
    return record_notice(session, merged[0], body, copy_followers=False, kind=MERGE_NOTICE)


def add_note(
    session: Session, ticket: Ticket, author: User, body: str, files: Optional[list[NewFile]] = None,
    storage: Optional[Storage] = None,
) -> Message:
    """An internal note. Allowed at any stage and does not triage the ticket. Its files stay with the note: agents only
    (app/visibility.may_view_attachment), never in the portal or an email."""
    note = _record(
        session, ticket, sender=author.display_name, body=body, author_user_id=author.id,
        direction=MessageDirection.INTERNAL, visibility=MessageVisibility.AGENTS_ONLY, channel=AGENT,
    )
    attach_files(session, ticket, note, author, files, storage)
    return note


def add_visible_note(
    session: Session, ticket: Ticket, author: User, body: str, files: Optional[list[NewFile]] = None,
    storage: Optional[Storage] = None,
) -> Message:
    """An agent's note the requester may see in the portal (#254, "Visible to the requester"), for a small update that does
    not need an email. It is an outbound public message, so `requester_visible_messages` (the portal, followers) is what
    shows it, and it waits there until the ticket is triaged. It is deliberately NOT queued as mail, not sent to Teams, never
    rings the requester's bell and does not count as the first response (that stays an email): the point of it is a quiet
    entry in the portal. Its files are shown to the requester with it."""
    note = _record(
        session, ticket, sender=author.display_name, body=body, author_user_id=author.id,
        direction=MessageDirection.OUTBOUND, visibility=MessageVisibility.PUBLIC, channel=AGENT, visible_note=True,
    )
    attach_files(session, ticket, note, author, files, storage)
    return note


EVENT_NOTE_VISIBILITY = "note_visibility_changed"  # to_value: visible or hidden (never the note's words: the note may be deleted later)


class NoteError(Exception):
    """A note action that cannot go ahead (not a note, already deleted, nothing to undo), worded for the agent."""


def is_note(message: Message) -> bool:
    """An agent's note: an internal one, or a visible-to-the-requester one. Never an email or a message from the requester."""
    return message.direction == MessageDirection.INTERNAL or message.visible_note


def set_note_visible(session: Session, ticket: Ticket, note: Message, actor: User, visible: bool) -> bool:
    """Shows an internal note to the requester in the portal, or hides a visible note again (#255). It is the same state
    `add_visible_note` writes (an outbound public message with `visible_note`), so what the requester sees is still decided by
    `requester_visible_messages`, including the rule that a visible note waits until the ticket is triaged. Nothing is emailed,
    sent to Teams or put in anyone's bell. Records a ticket event and an audit entry. Returns False when it already was so.
    Who may do it is `visibility.may_manage_note`; the route asks. Does not commit."""
    if not is_note(note) or note.ticket_id != ticket.id:
        raise NoteError("Only a note can be shown or hidden")
    if note.deleted_at is not None:
        raise NoteError("That note was deleted")
    if note.visible_note == visible:
        return False
    if visible:
        note.direction, note.visibility, note.visible_note = MessageDirection.OUTBOUND, MessageVisibility.PUBLIC, True
    else:
        note.direction, note.visibility, note.visible_note = MessageDirection.INTERNAL, MessageVisibility.AGENTS_ONLY, False
    session.add(note)
    record_event(session, ticket, EVENT_NOTE_VISIBILITY, actor.email, to_value="visible" if visible else "hidden")
    log_action(session, actor.email, "ticket", ticket.id, "note_made_visible" if visible else "note_hidden", f"message {note.id}")
    return True


def delete_note(session: Session, ticket: Ticket, note: Message, actor: User, now: Optional[datetime] = None) -> bool:
    """Deletes a note with Undo (#255): sets `deleted_at` and `deleted_by_id` and nothing else is removed yet (the `note-purge`
    job removes it, and its files, after "Keep deleted notes for" days). From then on every reader of messages leaves it out and
    its files are not served; the unread @mention notifications that came from it are withdrawn (dismissed, with their unsent Teams
    copies), and Undo does not bring those back. Audit entry. Returns False when it was already deleted. Does not commit."""
    if not is_note(note) or note.ticket_id != ticket.id:
        raise NoteError("Only a note can be deleted")
    if note.deleted_at is not None:
        return False
    note.deleted_at = now or datetime.now(timezone.utc)
    note.deleted_by_id = actor.id
    session.add(note)
    session.flush()
    withdraw_mentions(session, note, note.deleted_at)
    log_action(session, actor.email, "ticket", ticket.id, "note_deleted", f"message {note.id}")
    return True


def undo_delete_note(session: Session, ticket: Ticket, note: Message, actor: User) -> bool:
    """Brings a deleted note back, while the row still exists (before the purge). Audit entry. Returns False when it was not
    deleted. Does not commit."""
    if note.ticket_id != ticket.id:
        raise NoteError("No such note")
    if note.deleted_at is None:
        return False
    note.deleted_at = None
    note.deleted_by_id = None
    session.add(note)
    log_action(session, actor.email, "ticket", ticket.id, "note_restored", f"message {note.id}")
    return True


def record_inbound(
    session: Session,
    ticket: Ticket,
    *,
    sender: str,
    body: str,
    channel: str,
    author_user_id: Optional[int] = None,
    reply_by: Optional[str] = None,
) -> Message:
    """A message from the requester (portal comment, mail, or the Teams bot). Always public: the requester wrote it and
    may see it. `channel` is where it came from (email, portal, teams), or agent for a ticket an agent logged for someone.

    reply_by is the email of the person replying: pass it for a reply on an existing ticket and the
    assigned agent is notified (whatever the status). Leave it out for the message a ticket is
    created with, which tells nobody."""
    message = _record(
        session, ticket, sender=sender, body=body, author_user_id=author_user_id,
        direction=MessageDirection.INBOUND, visibility=MessageVisibility.PUBLIC, channel=channel,
    )
    if reply_by is not None:
        notify_reply(session, ticket, reply_by)
    return message


def record_msp_message(
    session: Session, ticket: Ticket, *, sender: str, body: str, forward: str
) -> Message:
    """A message from the MSP (app/msp.py decides `forward`: "not_needed" when the requester was on the mail, so they
    already have it, or "pending" when the MSP left them off). One that the requester has is public, like any message
    they may see; one they were left off is agents-only until it is forwarded (app/msp.forward_message flips it). It
    is not an agent's email, so it is never queued as mail, and not a first response. The assigned agent is told, as
    for any update from outside."""
    visible = forward not in ("pending", "internal")
    message = _record(
        session, ticket, sender=sender, body=body, direction=MessageDirection.OUTBOUND, channel=EMAIL,
        visibility=MessageVisibility.PUBLIC if visible else MessageVisibility.AGENTS_ONLY,
    )
    message.msp_forward = forward
    if forward != "internal":  # an acknowledgement tells nobody
        notify_reply(session, ticket, sender)
    return message


def _sub_tickets(session: Session, ticket: Ticket, viewer=None) -> list[Ticket]:
    """The sub-tickets of this ticket, oldest first. With a viewer (user, access context) only
    those they could open; without one, all of them (the requester's own conversation)."""
    query = select(Ticket).where(Ticket.split_from_id == ticket.id).order_by(Ticket.id)
    if viewer is not None:
        condition = visible_ticket_condition(*viewer)
        if condition is not None:
            query = query.where(condition)
    return list(session.exec(query).all())


def _shared_conversation(session: Session, ticket: Ticket, viewer=None) -> list[Ticket]:
    """The other tickets whose public messages also show on this one. One request split
    into parts is one conversation for the requester: the original's emails and the
    requester's replies show on every open sub-ticket, and a sub-ticket's messages show on
    the original. They are stored once and shown by this rule, never copied. Siblings do not
    see each other's, and internal notes never cross (callers take PUBLIC messages only).
    A finished sub-ticket no longer shows the original's conversation."""
    if ticket.split_from_id is not None:
        original = session.get(Ticket, ticket.split_from_id)
        if original is None or ticket.status in FINISHED_STATUSES:
            return []
        if viewer is not None and ticket_access(viewer[0], original, viewer[1]) < Access.READ:
            return []  # an agent sees the original's conversation only if their team can open it
        return [original]
    return _sub_tickets(session, ticket, viewer)


_PUBLIC = (
    Message.visibility == MessageVisibility.PUBLIC,
    Message.direction != MessageDirection.INTERNAL,
)


def requester_visible_messages(session: Session, ticket: Ticket) -> list[Message]:
    """The only messages the requester may see, in time order. Public only, and
    never an internal note even if one were wrongly marked public. A ticket that was
    split shows its family's shared conversation (see _shared_conversation).
    An agent's visible note (`add_visible_note`) waits here until its ticket is triaged, as every message to the
    requester does; this is the only place that rule is written. A deleted note (#255) is never shown to the requester,
    whatever it was before. A deleted note that was visible therefore falls to `not_requester_visible_messages`, which is
    where the subject access export lists it (still, until the purge)."""
    family = [ticket, *_shared_conversation(session, ticket)]
    query = select(Message).where(Message.ticket_id.in_([t.id for t in family]), Message.deleted_at.is_(None), *_PUBLIC)
    untriaged = [t.id for t in family if not is_triaged(t)]
    if untriaged:
        query = query.where(~(Message.visible_note.is_(True) & Message.ticket_id.in_(untriaged)))
    return list(session.exec(query.order_by(Message.created_at, Message.id)).all())


EXCERPT_LENGTH = 200


def latest_message_id(session: Session, ticket: Ticket) -> int:
    """The newest message on this ticket (0 for none). The agent page carries it in a hidden field, so the send can tell what
    was posted after the page loaded (`posts_since`)."""
    return session.exec(select(func.max(Message.id)).where(Message.ticket_id == ticket.id)).one() or 0


def posts_since(session: Session, ticket: Ticket, agent: User, seen: int) -> list[Message]:
    """What other agents posted on this ticket after the page the agent has open was loaded (`seen` is the newest message id
    that page showed): emails to the requester and internal notes, never the agent's own and never an automatic notice. An
    email counts only if it is one the requester may see (`requester_visible_messages`), so the warning cannot show a
    requester-hidden message as if it had gone out. This ticket's own messages only: a part of a split request is not told
    about its siblings' mail."""
    emailed = {m.id for m in requester_visible_messages(session, ticket) if m.ticket_id == ticket.id and m.id > seen}
    later = session.exec(
        select(Message)
        .where(
            Message.ticket_id == ticket.id, Message.id > seen, Message.author_user_id.is_not(None), Message.author_user_id != agent.id,
            Message.deleted_at.is_(None),
        )
        .order_by(Message.id)
    ).all()
    return [
        m for m in later
        if m.direction == MessageDirection.INTERNAL or m.visible_note or (m.direction == MessageDirection.OUTBOUND and m.id in emailed)
    ]


def excerpt(text: str, length: int = EXCERPT_LENGTH) -> str:
    """The start of a message on one line, for a warning."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= length else flat[: length - 1].rstrip() + "..."


def not_requester_visible_messages(session: Session, ticket: Ticket) -> list[Message]:
    """The ticket's own messages the requester may NOT see (internal notes, MSP mail not yet forwarded), the exact
    complement of `requester_visible_messages` for this ticket. For the subject access export only, which lists
    them apart for the data protection lead (app/subject_access.py); never shown or sent to a requester."""
    visible = {m.id for m in requester_visible_messages(session, ticket)}
    return [
        m for m in session.exec(select(Message).where(Message.ticket_id == ticket.id).order_by(Message.created_at, Message.id)).all()
        if m.id not in visible
    ]


def requester_visible_answers(session: Session, ticket: Ticket) -> list[dict]:
    """The form answers the requester may see in the portal (label and display text), in the question order. The
    answers are what the requester (or the agent, for them) gave about their own request, so all of them are
    shown; nothing agent-only is stored with them. Kept here with the other requester-visible rules."""
    return [{"label": row["label"], "display": row["display"]} for row in answer_rows(session, ticket)]


@dataclass(frozen=True)
class RequesterStatus:
    """A ticket's status as the requester reads it. `label` is the short wording for a chip, `tone` its colour pair
    (the `t-<tone>` chip class), `sentence` the full wording where there is room, which carries the date for Scheduled
    and the reopen window for Resolved."""

    label: str
    tone: str
    sentence: str
    reopen_note: str = ""  # the " \u00b7 you can reopen it until ..." part of a Resolved sentence, for a line that adds its own date


# The one mapping from the internal status to what the requester is told: (wording, chip tone). Requesters never see
# the partner, so With supplier and With MSP read as the work going on. Resolved, Closed and Scheduled get their dates
# in `requester_status`. Every portal page uses this; agents keep the internal names.
REQUESTER_STATUS_WORDING = {
    TicketStatus.NEW: ("Received", "gray"),
    TicketStatus.OPEN: ("Being worked on", "blue"),
    TicketStatus.IN_PROGRESS: ("Being worked on", "blue"),
    TicketStatus.AWAITING_USER: ("Waiting for your reply", "amber"),
    TicketStatus.AWAITING_APPROVAL: ("Waiting for approval", "blue"),
    TicketStatus.WITH_SUPPLIER: ("Being worked on", "blue"),
    TicketStatus.WITH_MSP: ("Being worked on", "blue"),
    TicketStatus.SCHEDULED: ("Scheduled", "gray"),
    TicketStatus.RESOLVED: ("Resolved", "green"),
    TicketStatus.CLOSED: ("Closed", "gray"),
}


def requester_kind(ticket: Ticket, request_type_name: Optional[str]) -> str:
    """The kind of request, in the requester's words: the request type's name when it was raised as one, else "Service
    request" or "Problem report". A Major Incident or Problem is an agents' category, so the requester reads it as a
    problem report."""
    if request_type_name:
        return request_type_name
    return "Service request" if ticket.type == TicketType.SERVICE_REQUEST else "Problem report"


def reopen_deadline(session: Session, ticket: Ticket) -> Optional[datetime]:
    """When a Resolved ticket stops being reopenable: the moment auto-close will close it. None when it is not
    Resolved, when auto-close is off (it can be reopened until someone closes it) or when the resolution time is unknown."""
    if ticket.status != TicketStatus.RESOLVED or ticket.resolved_at is None or not get_flag(session, AUTO_CLOSE_ENABLED):
        return None
    resolved_at = ticket.resolved_at if ticket.resolved_at.tzinfo else ticket.resolved_at.replace(tzinfo=timezone.utc)
    return resolved_at + timedelta(days=count_setting(session, AUTO_CLOSE_AFTER_DAYS))


def _reopen_clause(session: Session, ticket: Ticket, zone: str, can_reopen: bool) -> str:
    """" · you can reopen it until 17 November" (or without the date), for the person who may reopen; else nothing."""
    if not can_reopen or ticket.status != TicketStatus.RESOLVED:
        return ""
    until = reopen_deadline(session, ticket)
    return " \u00b7 you can reopen it" + (f" until {format_long_date(until, zone)}" if until else "")


FOLLOWER_WAITING_LABEL = "Waiting for a reply"


def requester_status(
    session: Session, ticket: Ticket, zone: str, *, can_reopen: bool = False, is_requester: bool = True
) -> RequesterStatus:
    """The ticket's status in the requester's words (see REQUESTER_STATUS_WORDING). `zone` is the viewer's time zone,
    for the dates; `can_reopen` is whether this viewer may reopen it (the requester, not a follower), which decides
    whether a Resolved ticket says so. A follower (`is_requester` False) is not the one being waited for, so Awaiting
    user reads "Waiting for a reply" to them on every portal page (the request page and My requests)."""
    if ticket.merged_into_id is not None:
        # A merged ticket (#381) is Closed underneath, but to the requester it is the same request, handled on another ticket.
        target = session.get(Ticket, ticket.merged_into_id)
        label = f"Merged into {target.reference}" if target is not None else "Merged"
        return RequesterStatus(label, "gray", label, "")
    label, tone = REQUESTER_STATUS_WORDING[ticket.status]
    if ticket.status == TicketStatus.AWAITING_USER and not is_requester:
        label = FOLLOWER_WAITING_LABEL
    sentence, note = label, ""
    if ticket.status == TicketStatus.SCHEDULED and scheduled_date(ticket) is not None:
        sentence = f"Scheduled for {format_long_date(scheduled_date(ticket), zone)}"
    elif ticket.status == TicketStatus.RESOLVED:
        note = _reopen_clause(session, ticket, zone, can_reopen)
        sentence = label + note
    return RequesterStatus(label, tone, sentence, note)


@dataclass(frozen=True)
class Step:
    """One step of the progress bar on the request page. `state` is done, current or todo; `tone` colours the current bar."""

    label: str
    state: str
    tone: str = "blue"

    @property
    def sr(self) -> str:
        """What a screen reader adds after the label: the bar's colour alone says nothing to it."""
        return {"done": " (done)", "current": " (current step)"}.get(self.state, " (not yet)")


def requester_steps(ticket: Ticket, status: RequesterStatus, *, viewer_is_requester: bool = True) -> list[Step]:
    """The progress steps of the request page: Received, Being worked on, Waiting for you (only while the ticket is
    Awaiting user), Resolved. Waiting for approval and Scheduled take the place of Being worked on while the ticket is in
    them. Built from the requester's wording only (`status`), so With MSP and With supplier read as Being worked on. A
    follower is not the one being waited for, so their step reads "Waiting for a reply"."""
    working = "Being worked on"
    if ticket.status == TicketStatus.AWAITING_APPROVAL:
        working = "Waiting for approval"
    elif ticket.status == TicketStatus.SCHEDULED:
        working = status.sentence  # "Scheduled for Thursday 12 November"
    labels = ["Received", working] + (["Waiting for you" if viewer_is_requester else "Waiting for a reply"] if ticket.status == TicketStatus.AWAITING_USER else []) + ["Resolved"]
    if ticket.status == TicketStatus.NEW:
        current = 0
    elif ticket.status in (TicketStatus.RESOLVED, TicketStatus.CLOSED):
        current = len(labels) - 1
    else:
        current = len(labels) - 2 if ticket.status == TicketStatus.AWAITING_USER else 1
    tone = {"amber": "amber", "green": "green"}.get(status.tone, "blue")
    if ticket.status == TicketStatus.CLOSED:
        labels[-1] = "Closed"
    return [
        Step(label, "done" if i < current else "current" if i == current else "todo", tone if i == current else "blue")
        for i, label in enumerate(labels)
    ]


def it_support_label(display_name: Optional[str]) -> str:
    """How the requester reads an agent: "Sam from IT Support", from the first word of their display name; plain "IT Support"
    when there is no name, or the name is an address (an account with no real name), which is never shown to a requester."""
    words = (display_name or "").split()
    if not words or "@" in words[0]:
        return "IT Support"
    return f"{words[0]} from IT Support"


def _approval_progress(session: Session, ticket: Ticket) -> str:
    """"Waiting for 1 of 2 approvals": the approvals still wanted of the number that settles the request. Never says who."""
    from app.approvals import PENDING, APPROVED, current_approval, tally, votes_needed, votes_of

    approval = current_approval(session, ticket)
    if approval is None or approval.status != PENDING:
        return "Waiting for approval"
    needed = votes_needed(approval.pass_percent, approval.voters, approval.any_one)
    approved = tally([vote for vote, _ in votes_of(session, approval)])[0]
    if needed <= 1:
        return "Waiting for approval"
    return f"Waiting for {max(needed - approved, 1)} of {needed} approvals"


def requester_last_update(
    session: Session, ticket: Ticket, zone: str, my_emails: set[str], *, can_reopen: bool = False, now: Optional[datetime] = None,
    viewer_id: Optional[int] = None, status: Optional[RequesterStatus] = None,
) -> str:
    """The one-line "last update" on My requests: "IT Support replied 2 hours ago", "Waiting for 1 of 2 approvals",
    "Scheduled for Thursday 12 November", "Resolved on 3 November \u00b7 you can reopen it until 10 November". Built only
    from what the requester may see: their visible messages (never a note or MSP mail they have not been given, and
    never who at the partner wrote), the approval count and the dates on the ticket. Who wrote a reply is not named.
    `viewer_id` and `my_emails` tell the person's own reply from someone else's; `status` is the `requester_status` already
    worked out for the row, so it is not worked out twice."""
    now = now or datetime.now(timezone.utc)
    status = status or requester_status(session, ticket, zone, can_reopen=can_reopen)
    if ticket.status == TicketStatus.AWAITING_APPROVAL:
        return _approval_progress(session, ticket)
    if ticket.status == TicketStatus.SCHEDULED and scheduled_date(ticket) is not None:
        return status.sentence
    if ticket.status == TicketStatus.RESOLVED and ticket.resolved_at is not None:
        return f"Resolved on {format_long_date(ticket.resolved_at, zone)}" + status.reopen_note
    if ticket.status == TicketStatus.CLOSED:
        closed = ticket.closed_at or ticket.updated_at
        return f"Closed on {format_long_date(closed, zone)}"
    visible = requester_visible_messages(session, ticket)
    last = visible[-1] if visible else None
    # The request itself is the first message (an inbound one): with nothing after it, the ticket is just received.
    if last is None or (len(visible) == 1 and last.direction == MessageDirection.INBOUND):
        return f"Received {relative_time(ticket.created_at, now)}"
    if last.direction == MessageDirection.OUTBOUND:
        return f"IT Support replied {relative_time(last.created_at, now)}"
    mine = (viewer_id is not None and last.author_user_id == viewer_id) or (last.sender or "").strip().lower() in my_emails
    who = "You replied" if mine else "A reply was added"
    return f"{who} {relative_time(last.created_at, now)}"


def thread_subject(session: Session, ticket: Ticket) -> str:
    """The subject every email in the family goes out under, so the requester's mail client
    keeps them in one conversation: the original's. Used when mail is sent (phase 3)."""
    if ticket.split_from_id is not None:
        original = session.get(Ticket, ticket.split_from_id)
        if original is not None:
            return original.subject
    return ticket.subject


def mail_subject(session: Session, ticket: Ticket) -> str:
    """The subject of every email about this ticket: "[INC-1042] Printer jam". The reference in
    brackets is what lets a reply be matched back to the ticket, so it is the family's: a part of a
    split request goes out under its original's reference and subject, one conversation for the
    requester. The preview shows exactly this."""
    return f"[{mail_reference(session, ticket)}] {thread_subject(session, ticket)}"


HEADER_RULE = "________________________________"  # fixed in code, not a template
HEADER_AGENT = "agent"  # "Sam Jones from IT Support replied to INC-1042."
HEADER_AUTOMATIC = "automatic"  # "IT Support sent an update on INC-1042."
HEADER_REPLY_ONLY = "reply_only"  # the email says who it is from itself: only "Please reply to this email..."


def mail_reference(session: Session, ticket: Ticket) -> str:
    """The reference in the subject (see mail_subject): a part of a split request uses its original's."""
    if ticket.split_from_id is not None:
        original = session.get(Ticket, ticket.split_from_id)
        if original is not None:
            return original.reference
    return ticket.reference


def email_header(session: Session, ticket: Ticket, kind: str, agent: Optional[str] = None) -> str:
    """The short header at the top of an email to a requester: who sent it, to reply to this email, then a rule
    ("" when the admin has blanked every line, so no rule either). Ends with a newline. The one place it is built, used by
    the preview (preview_email) and the email that is sent (app/mail.py), so they cannot differ. `agent` is the name recorded on
    the message (Message.sender), never the user's current display name. The reference is the subject's."""
    from app.email_templates import render_template

    values = {"reference": mail_reference(session, ticket), "agent": (agent or "").strip() or "IT Support"}
    lines = []
    if kind == HEADER_AGENT:
        lines.append(render_template(session, "header_agent", values).body)
    elif kind == HEADER_AUTOMATIC:
        lines.append(render_template(session, "header_automatic", values).body)
    lines.append(render_template(session, "header_reply", values).body)
    lines = [line for line in lines if line.strip()]
    return "\n".join(lines + [HEADER_RULE]) + "\n\n" if lines else ""


def agent_signature(session: Session, name: Optional[str], job_title: Optional[str]) -> str:
    """The text signature of an email an agent sends under their own name (the "Agent signature" template, #400): "" when the admin
    has emptied it. The title is the one stored on the user (Entra), never looked up here. Only the agent's own emails get one:
    Reply to user, resolve, close and the MSP emails an agent sends, and their previews; never an automatic email."""
    from app.email_templates import render_template

    return render_template(
        session, "agent_signature", {"agent_name": (name or "").strip() or "IT Support", "job_title": (job_title or "").strip()}
    ).body


def with_signature(body: str, signature: str) -> str:
    """The body, one blank line, then the signature. The blank line that keeps Exchange's disclaimer apart comes after it
    (graph_client.end_with_blank_line), so nothing is added here."""
    return f"{body.rstrip()}\n\n{signature}" if signature else body


def about_text(ticket: Ticket) -> str:
    """The "About:" line naming the part an email is about. The one place its wording lives."""
    return f"About: {ticket.reference} {ticket.subject}"


def about_labels(session: Session, messages: list[Message]) -> dict[int, str]:
    """For outgoing emails that belong to a split request, the line naming the part it is
    about ("About: SR-14 Replace keyboard"), keyed by message id. Emails on a ticket that
    was never split get none."""
    outbound = [m for m in messages if m.direction == MessageDirection.OUTBOUND]
    if not outbound:
        return {}
    tickets = {
        t.id: t
        for t in session.exec(select(Ticket).where(Ticket.id.in_({m.ticket_id for m in outbound}))).all()
    }
    originals = set(
        session.exec(
            select(Ticket.split_from_id).where(Ticket.split_from_id.in_(list(tickets))).distinct()
        ).all()
    )
    return {
        m.id: about_text(tickets[m.ticket_id])
        for m in outbound
        if tickets[m.ticket_id].split_from_id is not None or m.ticket_id in originals
    }


def kind_label(message: Message, sender_kind: Optional[str] = None) -> str:
    """The words of a message's kind chip on the agent timeline, from where it came from or went (`Message.channel`):
    "Email from requester", "Teams message from requester", "Portal reply", "Email to requester", "Teams reply to
    requester". A message with no recorded channel (an old row that could not be worked out) gets the plain words. Display
    only: who may see the message is decided by `requester_visible_messages`, never by this."""
    who = "follower" if sender_kind == "follower" else "requester"
    channel = message.channel
    if message.visible_note:
        return "Note visible to requester"
    if message.direction == MessageDirection.OUTBOUND:
        return {
            EMAIL: "Email to requester", TEAMS_CHANNEL: "Teams reply to requester", SYSTEM: "Automatic message to requester",
        }.get(channel, "Message to requester")
    if channel == EMAIL:
        return f"Email from {who}"
    if channel == TEAMS_CHANNEL:
        return f"Teams message from {who}"
    if channel == PORTAL:
        return "Portal reply" if who == "requester" else "Portal reply from follower"
    if channel == AGENT:
        return "Logged by an agent"
    return f"From {who}"


@dataclass
class TimelineItem:
    at: datetime
    message: Optional[Message] = None
    event: Optional[TicketEvent] = None
    # For a message from the requester's side: "requester" or "follower".
    sender_kind: Optional[str] = None
    # The other ticket this item belongs to, when it is shown here because the two are one
    # split request. None for the ticket's own items.
    source: Optional[Ticket] = None

    @property
    def kind(self) -> str:
        return "message" if self.message is not None else "event"

    @property
    def label(self) -> str:
        return kind_label(self.message, self.sender_kind) if self.message is not None else ""


def agent_timeline(session: Session, ticket: Ticket, viewer=None) -> list[TimelineItem]:
    """Messages, notes and events in one time-ordered list, for agents only.

    A split request is one conversation (see _shared_conversation), so the timeline also
    shows the family's public messages, labelled with the ticket they belong to. On an
    original, a part's public messages and status changes show only for parts the viewer
    could open, so pass viewer=(user, access_context); with none, no part's items show.
    Internal notes never cross tickets."""
    messages = session.exec(select(Message).where(Message.ticket_id == ticket.id)).all()
    events = session.exec(select(TicketEvent).where(TicketEvent.ticket_id == ticket.id)).all()
    other_items: list[TimelineItem] = []
    if viewer is not None:
        for other in _shared_conversation(session, ticket, viewer):
            for m in session.exec(select(Message).where(Message.ticket_id == other.id, Message.deleted_at.is_(None), *_PUBLIC)).all():
                other_items.append(TimelineItem(at=m.created_at, message=m, source=other))
            if ticket.split_from_id is None:
                # Progress of a part shows on its original; the original's own events do not
                # show on a part.
                for e in session.exec(
                    select(TicketEvent).where(TicketEvent.ticket_id == other.id, TicketEvent.event_type == "status_changed")
                ).all():
                    other_items.append(TimelineItem(at=e.created_at, event=e, source=other))
    requester = ticket.requester_email.lower()
    author_ids = {m.author_user_id for m in messages + [i.message for i in other_items if i.message] if m.author_user_id is not None}
    emails = (
        {u.id: u.email.lower() for u in session.exec(select(User).where(User.id.in_(author_ids))).all()}
        if author_ids
        else {}
    )

    def kind(message: Message) -> Optional[str]:
        if message.msp_forward is not None:
            return "msp"
        if message.direction != MessageDirection.INBOUND:
            return None
        author = emails.get(message.author_user_id)
        if author is None and message.author_user_id is None:
            # Mail from someone without an account (app/inbound.py) is stored under their address.
            sender = message.sender.strip().lower()
            return "follower" if "@" in sender and " " not in sender and sender != requester else "requester"
        return "follower" if author is not None and author != requester else "requester"

    for item in other_items:
        if item.message is not None:
            item.sender_kind = kind(item.message)
    items = [TimelineItem(at=m.created_at, message=m, sender_kind=kind(m)) for m in messages]
    items += [TimelineItem(at=e.created_at, event=e) for e in events]
    items += other_items
    # Ties keep events after the message that caused them, and a stable order.
    return sorted(items, key=lambda i: (i.at, 0 if i.message else 1, (i.message or i.event).id or 0))
