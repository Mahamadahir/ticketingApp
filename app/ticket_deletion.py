"""Deleting tickets permanently (#395). Super admins only (`visibility.may_delete_tickets`); nothing here commits, the route does.

Tickets are normally closed or anonymised, never removed. This is the tool for the test tickets that pile up beside real requests:
tick tickets on the queue, read the "Check before deleting" page, type how many are going and confirm.

What is refused is decided only here (`build_plan`), once, with wording the page shows as it is:

- a ticket with a mailbox change that has not ended or been cancelled (removing it needs the change row), or that is the incident
  raised for such a change;
- a ticket with an approval round in progress;
- a ticket with the MSP;
- a ticket in a split (the original or a part), unless every ticket of that split is in the deletion;
- a Major incident or Problem with linked tickets, unless they are all in the deletion (a ticket linked under one is simply unlinked);
- a merge survivor with tickets merged into it, unless they are all in the deletion (a merged ticket alone may go: its survivor keeps
  the messages that were moved to it);
- more than `MAX_TICKETS` at once.

A refusal can pass on: when a ticket is refused, every ticket that needed it to go too is refused with it, until the rest stands alone.

What goes: the ticket and everything that belongs to it, in one transaction (`delete_tickets`); every stored file no remaining
row uses is written to `pending_blob_delete` in that same transaction and deleted from storage only after it commits (the route
calls `anonymisation.purge_pending_blobs`; the `blob-cleanup` job retries a failure). What stays: one audit entry per ticket
(`ticket_deleted`: its reference, the subject cut to 120 characters, who, when; never message text) and one for the batch, and
every earlier audit entry. The ticket number counter is not touched, so a number is never used again.

Two kinds of row are kept but let go of the ticket, because they are what stops a mail or a Teams message from being handled twice
(a deleted ticket must not come back when the catch-up sync sees the same email): `inboundmail` (sender, recipients and thread id
are cleared too) and `teamsintake`. The MSP's unmatched mail and the thanks-rule candidates likewise only lose their pointer.

Tickets are locked in number order before anything is read, and every rule is checked again inside the lock."""

from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import delete, func, or_, update
from sqlmodel import Session, select

from app.attachments import keys_in_use
from app.audit import log_action
from app.linking import EVENT_CHILD_UNLINKED
from app.models import (
    ActionToken, ApprovalVote, Attachment, AttachmentRetry, BotMessage, InboundMail, MailboxChange, Message, MessageVisibility,
    MspUnmatchedMail, Notification, OutboundEmail, PendingBlobDelete, RelatedTicket, ReplyHeldFile, TeamsHeldFile, TeamsIntake, TeamsPost,
    ThanksCandidate, Ticket, TicketAnswer, TicketApproval, TicketEscalator, TicketEvent, TicketFeedback, TicketFollower, TicketPresence,
    TicketReaction, TicketStatus, User,
)

MAX_TICKETS = 50  # at most this many tickets in one deletion
AUDIT_ENTITY = "ticket"
AUDIT_BATCH_ENTITY = "ticket_batch"
AUDIT_ACTION = "ticket_deleted"
AUDIT_BATCH_ACTION = "tickets_deleted"
SUBJECT_AUDIT_LENGTH = 120
SETTLED_CHANGE_STATES = ("ended", "cancelled")
MAX_NAMED = 5  # how many other tickets a reason names before "and N more"
MAX_NUMBER_DIGITS = 9  # a ticket number is at most this long, so it fits the column


class DeletionError(ValueError):
    """The whole deletion cannot go ahead (too many tickets, nothing to delete), worded for the super admin."""


@dataclass
class Refusal:
    number: int
    reference: Optional[str]
    subject: Optional[str]
    reason: str


@dataclass
class Item:
    """One ticket that will go, and what goes with it, for the Check page."""

    ticket: Ticket
    messages: int = 0
    notes: int = 0
    files: int = 0
    events: int = 0
    emails: int = 0

    @property
    def number(self) -> int:
        return self.ticket.number


@dataclass
class Plan:
    items: list[Item] = field(default_factory=list)
    refused: list[Refusal] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)  # numbers that name no ticket (already deleted, or never was one)
    too_many: bool = False

    @property
    def ready(self) -> bool:
        return bool(self.items) and not self.too_many

    @property
    def totals(self) -> dict[str, int]:
        return {
            "messages": sum(i.messages for i in self.items), "notes": sum(i.notes for i in self.items),
            "files": sum(i.files for i in self.items), "events": sum(i.events for i in self.items),
            "emails": sum(i.emails for i in self.items),
        }


@dataclass
class Result:
    deleted: list[tuple[int, Optional[str], str]] = field(default_factory=list)  # number, reference, subject
    refused: list[Refusal] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)
    blob_keys: set[str] = field(default_factory=set)  # stored files queued for deletion (written in the transaction)
    shared_files_kept: int = 0  # stored files another row still uses


def sane_numbers(numbers: list[int]) -> list[int]:
    return [n for n in dict.fromkeys(numbers) if 0 < n < 10**MAX_NUMBER_DIGITS]


def _label(ticket: Ticket) -> str:
    return ticket.reference or f"#{ticket.number}"


def _named(tickets: list[Ticket]) -> str:
    tickets = sorted(tickets, key=lambda t: t.number)
    names = [_label(t) for t in tickets[:MAX_NAMED]]
    more = len(tickets) - MAX_NAMED
    return ", ".join(names) + (f" and {more} more" if more > 0 else "")


def _ids(tickets) -> list[int]:
    return [t.id for t in tickets]


def _live_mailbox_change(session: Session, ticket: Ticket) -> bool:
    return session.exec(
        select(MailboxChange.id).where(
            MailboxChange.state.not_in(SETTLED_CHANGE_STATES),
            or_(MailboxChange.ticket_id == ticket.id, MailboxChange.incident_ticket_id == ticket.id),
        ).limit(1)
    ).first() is not None


def _approval_in_progress(session: Session, ticket: Ticket) -> bool:
    if ticket.status == TicketStatus.AWAITING_APPROVAL or ticket.pending_subrequests:
        return True
    return session.exec(
        select(TicketApproval.id).where(TicketApproval.ticket_id == ticket.id, TicketApproval.status == "pending").limit(1)
    ).first() is not None


def own_refusal(session: Session, ticket: Ticket) -> Optional[str]:
    """Why this ticket cannot go whatever else is selected, or None."""
    ref = _label(ticket)
    if _live_mailbox_change(session, ticket):
        return (
            f"{ref} has a scheduled mailbox change that has not ended (or is the incident raised for one). Removing it needs the "
            "change, so let it end or settle it first (Cancel, or Done by hand on its request)."
        )
    if _approval_in_progress(session, ticket):
        return f"{ref} is waiting for approval. Wait for the decision, or cancel the approval first."
    if ticket.status == TicketStatus.WITH_MSP:
        number = f" (their ticket {ticket.msp_ticket_number})" if ticket.msp_ticket_number else ""
        return f"{ref} has been sent to the MSP{number}. Take it back from the MSP first."
    return None


def _needs(session: Session, ticket: Ticket) -> list[tuple[str, list[Ticket]]]:
    """The other tickets that must go with this one, by kind: the rest of its split, the tickets linked under it, the tickets merged
    into it. Empty when it stands alone."""
    needs: list[tuple[str, list[Ticket]]] = []
    original_id = ticket.split_from_id or ticket.id
    family = list(
        session.exec(select(Ticket).where(or_(Ticket.id == original_id, Ticket.split_from_id == original_id), Ticket.id != ticket.id)).all()
    )
    if family:
        needs.append(("split", family))
    linked = list(session.exec(select(Ticket).where(Ticket.linked_parent_id == ticket.id)).all())
    if linked:
        needs.append(("linked", linked))
    merged = list(session.exec(select(Ticket).where(Ticket.merged_into_id == ticket.id)).all())
    if merged:
        needs.append(("merged", merged))
    return needs


def _group_reason(ticket: Ticket, kind: str, others: list[Ticket]) -> str:
    ref, names = _label(ticket), _named(others)
    if kind == "split":
        return f"{ref} is in a split with {names}. A split can only be deleted all together."
    if kind == "linked":
        word = ticket.type.value.replace("_", " ").capitalize()
        return f"{ref} is a {word} with linked tickets ({names}). Delete them with it, or unlink them first."
    return f"{ref} has tickets merged into it ({names}). Delete them with it."


def _counts(session: Session, ids: list[int]) -> dict[str, dict[int, int]]:
    def grouped(column, *conditions) -> dict[int, int]:
        rows = session.exec(select(column, func.count()).where(column.in_(ids), *conditions).group_by(column)).all()
        return dict(rows)

    return {
        "messages": grouped(Message.ticket_id),
        "notes": grouped(Message.ticket_id, Message.visibility == MessageVisibility.AGENTS_ONLY),
        "files": grouped(Attachment.ticket_id),
        "events": grouped(TicketEvent.ticket_id),
        "emails": grouped(OutboundEmail.ticket_id),
    }


def build_plan(session: Session, numbers: list[int], *, lock: bool = False) -> Plan:
    """What would be deleted and what is left out, for these ticket numbers. With `lock` the tickets are locked in number order and
    re-read first (the Confirm); without it nothing is locked and nothing changes (the Check page)."""
    numbers = sane_numbers(numbers)
    plan = Plan()
    if len(numbers) > MAX_TICKETS:
        plan.too_many = True
        return plan
    query = select(Ticket).where(Ticket.number.in_(numbers)).order_by(Ticket.number).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update()
    found = list(session.exec(query).all()) if numbers else []
    present = {t.number for t in found}
    plan.missing = [n for n in numbers if n not in present]

    deletable: dict[int, Ticket] = {}
    for ticket in found:
        reason = own_refusal(session, ticket)
        if reason is None:
            deletable[ticket.id] = ticket
        else:
            plan.refused.append(Refusal(ticket.number, ticket.reference, ticket.subject, reason))

    needs = {t.id: _needs(session, t) for t in deletable.values()}
    changed = True
    while changed:  # a refusal can leave another ticket without something it needs
        changed = False
        for ticket_id, ticket in list(deletable.items()):
            for kind, others in needs[ticket_id]:
                if any(o.id not in deletable for o in others):
                    plan.refused.append(Refusal(ticket.number, ticket.reference, ticket.subject, _group_reason(ticket, kind, others)))
                    del deletable[ticket_id]
                    changed = True
                    break

    plan.refused.sort(key=lambda r: r.number)
    ordered = sorted(deletable.values(), key=lambda t: t.number)
    counts = _counts(session, _ids(ordered)) if ordered else {}
    for ticket in ordered:
        plan.items.append(Item(
            ticket, messages=counts["messages"].get(ticket.id, 0), notes=counts["notes"].get(ticket.id, 0),
            files=counts["files"].get(ticket.id, 0), events=counts["events"].get(ticket.id, 0), emails=counts["emails"].get(ticket.id, 0),
        ))
    return plan


def _queue_blobs(session: Session, ids: list[int], message_ids) -> tuple[set[str], int]:
    """Deletes the attachment rows of these tickets and returns the stored files nothing uses any more (written to
    `pending_blob_delete`) and how many a remaining row still uses. Identical files share one stored file, so a file another
    ticket also attached stays."""
    rows = session.exec(select(Attachment).where(or_(Attachment.ticket_id.in_(ids), Attachment.message_id.in_(message_ids)))).all()
    keys = {row.blob_key for row in rows}
    for row in rows:
        session.delete(row)
    session.flush()
    in_use = keys_in_use(session, keys)
    queued = keys - in_use
    for key in queued:
        if session.get(PendingBlobDelete, key) is None:
            session.add(PendingBlobDelete(blob_key=key))
    return queued, len(in_use)


def delete_tickets(session: Session, actor: User, numbers: list[int]) -> Result:
    """Deletes the tickets with these numbers and everything tied to them. Every rule is checked again after the lock: a ticket that
    is refused now, or was deleted by someone else meanwhile, is skipped and reported. Does not commit; if anything raises, the
    caller rolls back and nothing was changed."""
    from app.reply_files import release_for_tickets as release_reply_files
    from app.teams_pending import release_for_tickets as release_teams_files

    numbers = sane_numbers(numbers)
    if not numbers:
        raise DeletionError("Choose the tickets to delete.")
    if len(numbers) > MAX_TICKETS:
        raise DeletionError(f"At most {MAX_TICKETS} tickets can be deleted at once.")
    plan = build_plan(session, numbers, lock=True)
    result = Result(refused=plan.refused, missing=plan.missing)
    if not plan.items:
        return result
    tickets = [item.ticket for item in plan.items]
    ids = _ids(tickets)
    id_set = set(ids)
    message_ids = select(Message.id).where(Message.ticket_id.in_(ids))
    result.deleted = [(t.number, t.reference, t.subject) for t in tickets]

    # What is left of a link to a ticket that stays: its parent says so on its own timeline.
    for ticket in tickets:
        if ticket.linked_parent_id is not None and ticket.linked_parent_id not in id_set:
            parent = session.get(Ticket, ticket.linked_parent_id)
            if parent is not None:
                from app.ticket_service import record_event

                record_event(session, parent, EVENT_CHILD_UNLINKED, actor.email, from_value=ticket.tag, detail="ticket deleted")
    session.flush()

    # Files held for a Teams question or an agent's reply go first, so a stored file that is also an attachment is queued once, below.
    held_keys = set(session.exec(select(ReplyHeldFile.blob_key).where(ReplyHeldFile.ticket_id.in_(ids))).all())
    held_keys |= set(
        session.exec(
            select(TeamsHeldFile.blob_key).join(TeamsIntake, TeamsIntake.id == TeamsHeldFile.intake_id)
            .where(TeamsIntake.ticket_id.in_(ids), TeamsHeldFile.blob_key.is_not(None))
        ).all()
    )
    release_teams_files(session, ids)
    release_reply_files(session, ids)
    result.blob_keys, result.shared_files_kept = _queue_blobs(session, ids, message_ids)
    # A held file nothing else uses was queued by the release above; it is purged with the rest once this commits.
    result.blob_keys |= {key for key in held_keys if session.get(PendingBlobDelete, key) is not None}

    def gone(model, *conditions) -> None:
        session.exec(delete(model).where(*conditions))

    notification_ids = select(Notification.id).where(or_(Notification.ticket_id.in_(ids), Notification.message_id.in_(message_ids)))
    approval_ids = select(TicketApproval.id).where(TicketApproval.ticket_id.in_(ids))
    # Rows that point at the others first, so every delete leaves nothing dangling.
    gone(TicketFeedback, TicketFeedback.ticket_id.in_(ids))
    gone(ActionToken, ActionToken.ticket_id.in_(ids))
    gone(TicketReaction, TicketReaction.ticket_id.in_(ids))
    gone(BotMessage, BotMessage.ticket_id.in_(ids))
    vote_ids = select(ApprovalVote.id).where(ApprovalVote.approval_id.in_(approval_ids))
    gone(
        OutboundEmail,
        or_(
            OutboundEmail.ticket_id.in_(ids), OutboundEmail.message_id.in_(message_ids), OutboundEmail.about_message_id.in_(message_ids),
            OutboundEmail.vote_id.in_(vote_ids),
        ),
    )
    gone(ApprovalVote, ApprovalVote.approval_id.in_(approval_ids))
    gone(TicketApproval, TicketApproval.ticket_id.in_(ids))
    gone(TeamsPost, or_(TeamsPost.ticket_id.in_(ids), TeamsPost.message_id.in_(message_ids), TeamsPost.notification_id.in_(notification_ids)))
    gone(Notification, or_(Notification.ticket_id.in_(ids), Notification.message_id.in_(message_ids)))
    gone(AttachmentRetry, or_(AttachmentRetry.ticket_id.in_(ids), AttachmentRetry.message_id.in_(message_ids)))
    gone(ReplyHeldFile, ReplyHeldFile.ticket_id.in_(ids))
    gone(MailboxChange, MailboxChange.ticket_id.in_(ids))  # every one is over (checked above)
    session.exec(update(MailboxChange).where(MailboxChange.incident_ticket_id.in_(ids)).values(incident_ticket_id=None))
    gone(RelatedTicket, or_(RelatedTicket.ticket_id.in_(ids), RelatedTicket.related_ticket_id.in_(ids)))
    gone(TicketPresence, TicketPresence.ticket_id.in_(ids))
    gone(TicketAnswer, TicketAnswer.ticket_id.in_(ids))
    gone(TicketEscalator, TicketEscalator.ticket_id.in_(ids))
    gone(TicketFollower, TicketFollower.ticket_id.in_(ids))
    gone(TicketEvent, TicketEvent.ticket_id.in_(ids))
    # Kept, but no longer pointing at a ticket (see the module note).
    session.exec(
        update(InboundMail).where(or_(InboundMail.ticket_id.in_(ids), InboundMail.message_id.in_(message_ids))).values(
            ticket_id=None, message_id=None, sender=None, to_addresses=None, cc_addresses=None, conversation_id=None,
        )
    )
    session.exec(update(TeamsIntake).where(or_(TeamsIntake.ticket_id.in_(ids), TeamsIntake.message_id.in_(message_ids))).values(ticket_id=None, message_id=None))
    session.exec(update(MspUnmatchedMail).where(MspUnmatchedMail.ticket_id.in_(ids)).values(ticket_id=None))
    session.exec(update(ThanksCandidate).where(ThanksCandidate.first_ticket_id.in_(ids)).values(first_ticket_id=None))
    # What a merge moved to a ticket that stays no longer says where it came from.
    session.exec(update(Message).where(Message.merged_from_ticket_id.in_(ids)).values(merged_from_ticket_id=None))
    session.exec(update(TicketFollower).where(TicketFollower.merged_from_ticket_id.in_(ids)).values(merged_from_ticket_id=None))
    gone(Message, Message.ticket_id.in_(ids))
    gone(Ticket, Ticket.id.in_(ids))
    for ticket in tickets:
        session.expunge(ticket)

    for ticket_id, (number, reference, subject) in zip(ids, result.deleted):
        log_action(
            session, actor.email, AUDIT_ENTITY, ticket_id, AUDIT_ACTION,
            f"{reference or f'#{number}'} (#{number}) deleted: {subject[:SUBJECT_AUDIT_LENGTH]}",
        )
    skipped = f", {len(result.refused) + len(result.missing)} left out" if result.refused or result.missing else ""
    log_action(
        session, actor.email, AUDIT_BATCH_ENTITY, 0, AUDIT_BATCH_ACTION,
        f"deleted {len(result.deleted)} ticket{'' if len(result.deleted) == 1 else 's'} (" + ", ".join(f"#{n}" for n, _, _ in result.deleted)
        + f"), {len(result.blob_keys)} stored file{'' if len(result.blob_keys) == 1 else 's'} queued for deletion, "
        f"{result.shared_files_kept} kept because another row uses them{skipped}",
    )
    return result
