"""Splitting one request into sub-tickets. Nothing here commits.

An agent splits an unfinished ticket into parts, each with its own subject and details.
Every part is a real ticket (own number, type, category, assignee, status and SLA).
Splitting a triaged ticket triages each part with the original's type, category, impact and urgency,
which the agent can then amend with the usual controls. Splitting an untriaged ticket makes untriaged parts: each
goes to the untriaged queue and is triaged on its own, and the original, which keeps the requester's conversation,
becomes their parent with no category of its own: the split marks it triaged (as a parent, so its status can follow its
parts and an agent can resolve it and email the requester when they are all done). Each part keeps the original's requester
and source. When the original is split the requester is emailed once (`messages.record_split_notice`). It is one level only: a sub-ticket is never split again. Who may split is
decided by the route (work access on the original); who may *see* the parts is decided by
visibility, as for links.

The SLA measures a ticket that has sub-tickets through them (#405): it has no resolution clock of its own, whatever made
the parts (`has_sub_tickets`, `split_original_ids`, `has_parts_sql` are how that is asked). An agent's split is also the
original's first response; automatic sub-requests are not, and the reports leave such an original's first response out
altogether (`sub_requests_only_sql`).

While it has sub-tickets the original's status is derived from them, not set by hand
(derived_status, sync_original_status). What the requester sees as one mail thread, and
which messages show on which ticket, is decided in app/messages.py."""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import and_, exists, func
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from app.messages import add_note, record_split_notice
from app.models import (
    FINISHED_STATUSES, Category, Message, MessageDirection, MessageVisibility, RequestType, Ticket, TicketEvent, TicketStatus, User,
)
from app.settings_store import MAX_SUB_TICKETS, count_setting
from app.sla import Level, note_first_response, recalculate_deadlines
from app.ticket_service import create_ticket, record_event, set_status
from app.ticket_types import takes_priority
from app.triage import TriageError, triage_ticket

EVENT_SPLIT = "split"  # on the original: to_value is the new sub-ticket
EVENT_SPLIT_FROM = "split_from"  # on the sub-ticket: to_value is the original

UNTRIAGED_SPLIT_DETAIL = "split before triage: the parts are triaged one by one"
MIN_PARTS = 2  # a split leaves at least two sub-tickets in all
MAX_LISTED = 50


class SplitError(ValueError):
    """A reason a ticket cannot be split, worded for the agent."""


def max_sub_tickets(session: Session) -> int:
    """The most sub-tickets one ticket can have in all, whether an agent split them off or the request type's
    templates made them (the admin setting `max_sub_tickets`)."""
    return count_setting(session, MAX_SUB_TICKETS)


MAX_SUBJECT = 200  # what the Split card accepts for a part's subject and details (the route checks the same)
MAX_DETAILS = 5000
PREFILLED_PARTS = 2  # the Split card starts with this many parts, each holding the original's subject and text


def request_text(session: Session, ticket: Ticket) -> str:
    """What the requester wrote on this ticket: its first message from them (not a note, not a deleted one), or ""."""
    message = session.exec(
        select(Message).where(
            Message.ticket_id == ticket.id,
            Message.direction == MessageDirection.INBOUND,
            Message.visibility == MessageVisibility.PUBLIC,
            Message.deleted_at.is_(None),
        ).order_by(Message.created_at, Message.id).limit(1)
    ).first()
    return (message.body if message is not None else "").strip()


def prefilled_parts(session: Session, ticket: Ticket, slots: int) -> list[tuple[str, str]]:
    """The (subject, details) of each part box on a fresh Split card: the first PREFILLED_PARTS hold the original's subject and
    what the requester wrote, for the agent to trim down to that part's issue; the rest are blank. Nothing is made until the
    agent confirms. Cut to what the form accepts."""
    subject, text = ticket.subject[:MAX_SUBJECT], request_text(session, ticket)[:MAX_DETAILS]
    return [(subject, text) if i < PREFILLED_PARTS else ("", "") for i in range(slots)]


def sub_ticket_count(session: Session, original: Ticket) -> int:
    return session.exec(select(func.count()).select_from(Ticket).where(Ticket.split_from_id == original.id)).one()


def sub_tickets_summary(session: Session, original: Ticket, visible_condition) -> tuple[list[Ticket], int, int]:
    """The sub-tickets one viewer may see (at most MAX_LISTED, in the order they were made),
    how many there are in all, and how many of those the viewer could open.
    visible_condition is visibility.visible_ticket_condition (None means no filter)."""
    base = Ticket.split_from_id == original.id
    visible = base if visible_condition is None else (base & visible_condition)
    total = session.exec(select(func.count()).select_from(Ticket).where(base)).one()
    visible_count = session.exec(select(func.count()).select_from(Ticket).where(visible)).one()
    items = session.exec(select(Ticket).where(visible).order_by(Ticket.id).limit(MAX_LISTED)).all()
    return list(items), total, visible_count


def derived_status(statuses: list[TicketStatus]) -> Optional[TicketStatus]:
    """The status the original takes from its sub-tickets' statuses, or None for "leave it".
    All the same: that status. Exactly one still unfinished: that one's. Otherwise In
    progress. Resolved and Closed are never derived: when every part is finished the
    original stays as it is and an agent resolves it, which sends the one resolution
    email, so the requester is told it is done."""
    if not statuses:
        return None
    unfinished = [status for status in statuses if status not in FINISHED_STATUSES]
    if not unfinished:
        return None
    if len(set(statuses)) == 1:
        return statuses[0]
    if len(unfinished) == 1:
        return unfinished[0]
    return TicketStatus.IN_PROGRESS


def lock_ticket(session: Session, ticket_id: int) -> None:
    """Row-locks a ticket until the transaction ends. Everything that touches a family
    takes the original's lock before any part's, so two requests cannot wait on each other."""
    session.exec(select(Ticket.id).where(Ticket.id == ticket_id).with_for_update()).all()


def sync_original_status(session: Session, original_id: int) -> bool:
    """Re-derives the original's status from its sub-tickets and records a system event
    when it changes. Returns whether it changed. A finished original is left alone. An original split before triage
    is marked triaged as a parent by `split_ticket`, so it follows its parts like any other; a ticket with no
    triage and no parts (it cannot have any) is left alone."""
    # Lock the original and read the statuses after, so two parts changing at once end with
    # the last one seeing the other's change.
    lock_ticket(session, original_id)
    original = session.get(Ticket, original_id)
    if original is None:
        return False
    session.refresh(original)
    if original.status in FINISHED_STATUSES or original.triaged_at is None:
        return False
    statuses = list(session.exec(select(Ticket.status).where(Ticket.split_from_id == original_id)).all())
    target = derived_status(statuses)
    if target is None and statuses and original.status in (TicketStatus.AWAITING_USER, TicketStatus.SCHEDULED):
        # Every part is finished, so nothing is waiting on the requester or on a planned date: the
        # original waits for an agent to resolve it.
        target = TicketStatus.IN_PROGRESS
    if target is None or target == original.status:
        return False
    return set_status(session, original, target, None, detail="from its sub-tickets", from_parts=True)


def has_sub_tickets(session: Session, original: Ticket) -> bool:
    return session.exec(select(Ticket.id).where(Ticket.split_from_id == original.id).limit(1)).first() is not None


def split_original_ids(session: Session, ticket_ids: list[int]) -> set[int]:
    """Which of these tickets have sub-tickets, in one query (`has_sub_tickets` for a page of tickets)."""
    if not ticket_ids:
        return set()
    return set(session.exec(select(Ticket.split_from_id).where(Ticket.split_from_id.in_(ticket_ids)).distinct()).all())


def has_parts_sql():
    """`has_sub_tickets` as a condition on the `Ticket` of an outer query."""
    Part = aliased(Ticket)
    return exists().where(Part.split_from_id == Ticket.id)


def sub_requests_only_sql():
    """A ticket of the outer query whose sub-tickets all came from its request type's sub-request list (app/subrequests.py,
    which records `subrequest` events): it has parts and no agent split it (no `split` event). One with both kinds was
    split by an agent, so it is not one of these."""
    agent_split = exists().where(TicketEvent.ticket_id == Ticket.id, TicketEvent.event_type == EVENT_SPLIT)
    return and_(has_parts_sql(), ~agent_split)


def unfinished_sub_ticket_count(session: Session, original: Ticket) -> int:
    return session.exec(
        select(func.count()).select_from(Ticket).where(
            Ticket.split_from_id == original.id, Ticket.status.not_in(FINISHED_STATUSES)
        )
    ).one()


def all_sub_tickets_finished(session: Session, original: Ticket) -> bool:
    """True when it has sub-tickets and every one is resolved or closed."""
    return has_sub_tickets(session, original) and unfinished_sub_ticket_count(session, original) == 0


def check_manual_status(session: Session, ticket: Ticket, new_status: TicketStatus) -> None:
    """An original's status follows its sub-tickets, so an agent cannot set it by hand
    except to finish it, and only once every sub-ticket is finished."""
    if not has_sub_tickets(session, ticket):
        return
    if new_status not in FINISHED_STATUSES:
        raise SplitError("This ticket has sub-tickets, so its status follows them")
    open_parts = unfinished_sub_ticket_count(session, ticket)
    if open_parts:
        raise SplitError(f"Finish its sub-tickets first ({open_parts} still open)")


def refresh_open_sub_tickets(session: Session, original: Ticket, actor_email: str) -> None:
    """The requester replied on the original, and the system cannot tell which part the
    reply is about, so every open sub-ticket is refreshed: it moves up the queue, and one
    waiting on the requester goes back to In progress (which resumes its SLA clock)."""
    lock_ticket(session, original.id)  # the original first, as set_status on a part does
    now = datetime.now(timezone.utc)
    parts = session.exec(
        select(Ticket).where(Ticket.split_from_id == original.id, Ticket.status.not_in(FINISHED_STATUSES))
    ).all()
    for part in parts:
        part.updated_at = now
        session.add(part)
        if part.status == TicketStatus.AWAITING_USER:
            set_status(session, part, TicketStatus.IN_PROGRESS, actor_email, detail="requester replied")


def apply_requester_reply(
    session: Session, ticket: Ticket, actor_email: str, text: Optional[str] = None, has_attachment: bool = False
) -> Optional[tuple[str, str]]:
    """What a reply from the requester or a follower does to the ticket, whether it came from the portal
    or from mail. It hands the ticket back to us: one waiting on the requester (Awaiting user) goes back to
    In progress, which resumes its SLA clock. A reply on a Resolved ticket reopens it (app/reopening.py; the
    assigned agent was already told of the reply). Any other status is left alone. A split original's
    status follows its parts, so it is never set here: each open part is refreshed and the original
    re-derived. Returns (from, to) status values when a status moved, for the caller's audit entry, else None.
    `text` is the reply's new text only (mail: uniqueBody; portal: the comment) and `has_attachment` whether it
    came with a file: a reply on a Resolved ticket whose text matches an enabled thank-you rule
    (app/thanks_rules.py) and has no attachment is recorded and leaves the ticket Resolved. This is the one
    place that decides, for mail and portal alike; a caller that passes no text always reopens.
    (A reply on a Closed ticket never gets here: it opens a new ticket, app/reopening.py.)"""
    from app.notifications import requester_engaged  # here because app.notifications builds on this module's callers

    if ticket.status == TicketStatus.RESOLVED and ticket.triaged_at is not None:
        from app.reopening import ReopenError, reopen_ticket  # here because app.reopening builds on this module
        from app.mailbox_changes import is_mailbox_request
        from app.reopening import EVENT_REPLY_NOT_REOPENED
        from app.thanks_rules import EVENT_REOPENED_BY_REPLY, EVENT_THANKS_IGNORED, is_thanks_reply

        if is_thanks_reply(session, text, has_attachment):
            record_event(session, ticket, EVENT_THANKS_IGNORED, actor_email, detail=(text or "").strip()[:200])
            return None  # a thank-you: recorded by the caller, not a reason to reopen
        requester_engaged(session, ticket, actor_email)

        if is_mailbox_request(session, ticket):
            # A finished mailbox request is not reopened by a reply (#363): reopening starts nothing in Exchange, so the ticket would
            # sit in the queue with nothing to do. The reply is recorded and the assignee told as for any reply; the requester sends a
            # new request (the portal page says so, and an emailed reply is told once: app.reopening.tell_reply_did_not_reopen). A thank-you is
            # checked first: it is neither a reason to reopen nor to tell anyone.
            record_event(session, ticket, EVENT_REPLY_NOT_REOPENED, actor_email, detail=(text or "").strip()[:200])
            return None
        try:
            # The assignee of this ticket was just told of the reply; the family reopened with it is told now.
            went_to = reopen_ticket(session, ticket, actor_email, EVENT_REOPENED_BY_REPLY, already_told=ticket.id)
            return TicketStatus.RESOLVED.value, went_to.value
        except ReopenError:
            pass  # reopened by someone else a moment ago: carry on as for an open ticket
    requester_engaged(session, ticket, actor_email)
    if has_sub_tickets(session, ticket):
        refresh_open_sub_tickets(session, ticket, actor_email)
        sync_original_status(session, ticket.id)
        return None
    if ticket.status == TicketStatus.AWAITING_USER:
        set_status(session, ticket, TicketStatus.IN_PROGRESS, actor_email)
        return TicketStatus.AWAITING_USER.value, TicketStatus.IN_PROGRESS.value
    return None


def make_sub_ticket(
    session: Session,
    original: Ticket,
    actor: Optional[User],
    *,
    subject: str,
    category: Optional[Category],
    impact: Optional[Level] = None,
    urgency: Optional[Level] = None,
    details: Optional[str] = None,
    request_type: Optional[RequestType] = None,
    approval_covered: bool = False,
    answers_required: bool = True,
    parent_event: str = EVENT_SPLIT,
    event_detail: Optional[str] = None,
) -> Ticket:
    """Makes one sub-ticket of `original`: a new ticket with the original's requester, type and source, triaged
    into `category` with the given impact and urgency (none for a service request, #423), linked to the original (`split_from_id`) and recorded on both.
    The one place a sub-ticket is made: an agent's split above and the automatic sub-requests of
    app/subrequests.py both come through here, so the derived status, the shared thread and "resolve the original
    when every part is done" are the same for both. `actor` None is the system. It does not re-derive the original's
    status (the caller does, once, when every part exists) and does not check the limit or that the original may
    be split (the callers do). With no `category` the part is left untriaged (an agent's split of an untriaged
    original), in the untriaged queue. Raises TriageError when the part cannot be triaged."""
    actor_email = actor.email if actor is not None else "system"
    sub = create_ticket(
        session,
        subject=subject,
        requester_email=original.requester_email,
        source=original.source,
        ticket_type=original.type,
        team_id=original.team_id,
        actor_email=actor_email,
        created_by_id=original.created_by_id,
        announce=False,
    )
    if category is not None:
        triage_ticket(
            session, sub, actor,
            ticket_type=original.type, category=category, impact=impact, urgency=urgency,
            request_type=request_type, approval_covered=approval_covered, answers_required=answers_required,
        )
    # Linked after triage, so triaging the part does not re-derive the original's status
    # once per part; it is derived once, by the caller, when every part exists.
    sub.split_from_id = original.id
    sub.quiet_for_requester = original.quiet_for_requester  # a part of a quiet logged job is quiet too (#418)
    session.add(sub)
    if original.is_backdated:
        # A ticket logged after the fact has no SLA, and neither do its parts.
        sub.is_backdated = True
        recalculate_deadlines(session, sub)
    if (details or "").strip():
        add_note(session, sub, actor, details.strip())
    record_event(session, sub, EVENT_SPLIT_FROM, actor_email, to_value=original.tag)
    record_event(session, original, parent_event, actor_email, to_value=sub.tag, detail=event_detail)
    return sub


def split_ticket(
    session: Session, original: Ticket, actor: User, parts: list[tuple[str, str]], request_type: Optional[RequestType] = None,
    approval_covered: bool = False, answers_required: bool = True,
) -> list[Ticket]:
    """Makes one sub-ticket per (subject, details) part. Blank-subject parts are the
    caller's to drop; here every subject must be filled in."""
    # Lock the original and re-read it so two splits at once cannot go past the limit.
    session.exec(select(Ticket.id).where(Ticket.id == original.id).with_for_update()).all()
    session.refresh(original)

    if original.split_from_id is not None:
        raise SplitError("This ticket is itself a sub-ticket, so it cannot be split again")
    if original.status in FINISHED_STATUSES:
        raise SplitError("A resolved or closed ticket cannot be split")
    if original.status == TicketStatus.AWAITING_APPROVAL:
        raise SplitError("This request is waiting for approval; split it once it has been approved")
    untriaged = original.triaged_at is None
    category = None if untriaged else (session.get(Category, original.category_id) if original.category_id else None)
    if not untriaged and (category is None or (takes_priority(original.type) and (original.impact is None or original.urgency is None))):
        # A service request has no impact or urgency (#423): its parts take its category and nothing else of the kind.
        raise SplitError("This ticket has no category, impact and urgency to give its parts" if takes_priority(original.type) else "This ticket has no category to give its parts")
    subjects = [(subject or "").strip() for subject, _ in parts]
    if any(not subject for subject in subjects):
        raise SplitError("Each part needs a subject")

    if not parts:
        raise SplitError("Enter a subject for at least one part")
    # The card starts with the original's text in every part, so two parts left exactly alike are an untrimmed card, not a split.
    shapes = [(subject.casefold(), " ".join((details or "").split()).casefold()) for subject, (_, details) in zip(subjects, parts)]
    if len(set(shapes)) < len(shapes):
        raise SplitError("Two parts are exactly the same: change each to its own issue, or empty the part you do not need")
    existing = sub_ticket_count(session, original)
    if existing + len(parts) < MIN_PARTS:
        raise SplitError(f"Split into at least {MIN_PARTS} parts")
    limit = max_sub_tickets(session)
    if existing + len(parts) > limit:
        raise SplitError(f"A ticket can have at most {limit} sub-tickets")

    made = []
    for subject, (_, details) in zip(subjects, parts):
        try:
            made.append(make_sub_ticket(
                session, original, actor, subject=subject, details=details, category=category,
                impact=Level(original.impact) if original.impact else None,
                urgency=Level(original.urgency) if original.urgency else None,
                request_type=request_type, approval_covered=approval_covered, answers_required=answers_required,
                event_detail=UNTRIAGED_SPLIT_DETAIL if untriaged else None,
            ))
        except TriageError as error:
            # The parts take this ticket's category, so the cause is the original's.
            raise SplitError(f"The parts cannot take this ticket's category. {error}")
    now = datetime.now(timezone.utc)
    if untriaged:
        # The original is now the parent of untriaged parts: marked triaged with no category, team change or priority, so it
        # leaves the untriaged queue (the parts are in it), its status can follow theirs and an agent can resolve it.
        original.triaged_at = now
        original.triaged_by_id = actor.id
    note_first_response(original, now)  # an agent's split is the original's first response (#405)
    original.updated_at = now
    session.add(original)
    sync_original_status(session, original.id)
    record_split_notice(session, original, made)
    return made
