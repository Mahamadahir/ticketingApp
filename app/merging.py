"""Merging duplicate tickets (#381). Nothing here commits: the route does, so the merge, its events and its audit entries land in
one transaction.

An agent merges two or more tickets that are the same issue: one, the survivor, is kept; the others close as "Merged into
INC-8". The decisions (owner, 30 Nov 2026) are these:

- Messages are MOVED to the survivor, not copied (`Message.merged_from_ticket_id` records where each came from, and keeps the
  first ticket when a message is moved a second time). Their files move with them: every attachment of the merged ticket goes to
  the survivor. The thread shows them in true time order, tagged "From INC-8".
- The survivor keeps its own subject, requester, team, assignee, category and priority. Nothing is carried over from a merged ticket
  except what is above and its followers.
- The merged ticket is Closed with `merged_into_id` set, is read-only for everyone (`visibility.ticket_access`), keeps its number and
  link, and counts as neither met nor breached in the SLA figures (`reports`). Replies to its old number go to the survivor
  (`follow`, used by app/inbound.py and the portal). It has no closing email and no feedback request.
- Followers of a merged ticket become followers of the survivor, and so (a tick on the merge page, on by default) do the merged
  tickets' requesters. Followers see what the requester sees, so that tick is the agent's decision.
- One email per distinct requester (`messages.record_merge_notice`), never to the survivor's own requester, when the
  `merge_email_enabled` setting is on. With it off the merge still happens.
- Merging a survivor that already has tickets merged into it is allowed: those are re-pointed to the final survivor, so there are
  never chains.
- There is no unmerge in v1.

What is refused is decided only here (`refusal`), once, with wording the page shows as it is: into itself, a finished ticket (either
side), a ticket already merged, a Major incident or Problem with linked tickets, a ticket in a split (a part, or an original with
parts), a ticket at the MSP, a ticket waiting for approval, and a ticket the agent cannot work. Who may work a ticket is
app/visibility.py's rule; this module only asks it.

Both tickets are locked, lowest number first, before anything moves, and every rule is checked again inside the lock."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, or_, update
from sqlmodel import Session, select

from app.audit import log_action
from app.followers import MAX_EXTERNAL_FOLLOWERS, InvalidEmail, NeverFollowListed, TooManyFollowers, add_follower
from app.identity import addresses_of, person_for_address
from app.messages import merge_notice_text, record_merge_notice
from app.models import (
    FINISHED_STATUSES, Attachment, AttachmentRetry, Message, PendingAttachment, MessageDirection, OutboundEmail, Ticket, TicketFollower, TicketStatus, TicketType, User,
)
from app.notifications import REF, TICKET_MERGED, merged_in, notify
from app.settings_store import MERGE_EMAIL_ENABLED, get_flag
from app.splitting import has_sub_tickets, sub_ticket_count
from app.status_display import status_label
from app.ticket_service import get_by_number, record_event
from app.visibility import Access, AccessContext, ticket_access

EVENT_MERGED_IN = "merged_in"  # on the survivor: to_value is a merged ticket (#1193), detail what moved
EVENT_MERGED_INTO = "merged_into"  # on the merged ticket: to_value is the survivor
EVENT_MERGE_EMAIL = "merge_email_not_queued"  # on a merged ticket: why its requester was not emailed (nothing is recorded when the switch is off)
AUDIT_ACTION = "ticket_merged"
MAX_TICKETS = 20  # at most this many tickets in one merge (a page of checkboxes, not a bulk job)
PARENT_TYPES = (TicketType.MAJOR_INCIDENT, TicketType.PROBLEM)
MIN_TICKETS = 2
MAX_NUMBER_DIGITS = 9  # a ticket number is at most this long (ticket_service.parse_ticket_number), so it fits the column


def sane_numbers(numbers: list[int]) -> list[int]:
    """The numbers a page was asked about that could be a ticket number: the rest cannot name a ticket (and would overflow the column)."""
    return [n for n in numbers if 0 < n < 10**MAX_NUMBER_DIGITS]


class MergeError(ValueError):
    """A reason the merge cannot go ahead, worded for the agent (one line per refused ticket)."""


@dataclass
class Refusal:
    number: Optional[int]
    reference: Optional[str]
    subject: Optional[str]
    reason: str
    use_instead: Optional[Ticket] = None  # a ticket that was already merged: the one to enter instead


def _label(ticket: Ticket) -> str:
    return ticket.reference or f"#{ticket.number}"


def _type_words(ticket: Ticket) -> str:
    return ticket.type.value.replace("_", " ").capitalize()


def linked_count(session: Session, ticket: Ticket) -> int:
    return session.exec(select(func.count()).select_from(Ticket).where(Ticket.linked_parent_id == ticket.id)).one()


def refusal(session: Session, user: User, levels: AccessContext, ticket: Ticket, *, keep: bool = False) -> Optional[Refusal]:
    """Why this ticket cannot take part in a merge, or None. `keep` is for the ticket that stays (it changes only the words of the
    finished-ticket reason). A ticket the agent cannot even open is "not found", so the answer does not confirm it exists."""
    ref = _label(ticket)

    def no(reason: str, use_instead: Optional[Ticket] = None) -> Refusal:
        return Refusal(ticket.number, ticket.reference, ticket.subject, reason, use_instead)

    if ticket_access(user, ticket, levels) < Access.READ:
        return Refusal(ticket.number, None, None, f"There is no ticket {ticket.number} that you can open. Check the number.")
    if ticket.merged_into_id is not None:
        target = session.get(Ticket, ticket.merged_into_id)
        if target is None or ticket_access(user, target, levels) < Access.READ:
            return no(f"{ref} was already merged into another ticket.")  # not named: the agent could not open it
        into = _label(target)
        return no(f"{ref} was already merged into {into}. Enter {into} instead.", target)
    if ticket_access(user, ticket, levels) < Access.WORK:
        team = _team_name(session, ticket)
        return no(f"You cannot work on {ref}." + (f" It belongs to the {team} team." if team else ""))
    if ticket.status in FINISHED_STATUSES:
        if keep:
            return no(
                f"{ref} is {status_label(ticket.status)}, so nothing can be merged into it. Reopen it first if the problem is back, "
                "or enter a ticket that is still open."
            )
        return no(f"{ref} is {status_label(ticket.status)}. Finished tickets cannot be merged. Reopen it first if the problem is back.")
    if ticket.type in PARENT_TYPES:
        linked = linked_count(session, ticket)
        if linked:
            return no(
                f"{ref} is a {_type_words(ticket)} with {linked} linked ticket{'' if linked == 1 else 's'}. "
                "Merging it would break those links. Unlink them first, or choose a different ticket."
            )
    if ticket.split_from_id is not None and not keep:
        # A part of a split can only be the ticket that is kept (owner, 1 Dec 2026): merging it away would take its messages out of the
        # family's one conversation and leave the original without a part.
        return no(f"{ref} was split from another ticket. A ticket in a split cannot be merged away; it can only be the ticket that is kept.")
    if has_sub_tickets(session, ticket):
        parts = sub_ticket_count(session, ticket)
        count = f"{parts} ticket{'' if parts == 1 else 's'}"
        if keep:
            return no(f"{ref} was split into {count}, so nothing can be merged into it. Merge into one of its parts instead.")
        return no(f"{ref} was split into {count}. A ticket that has parts cannot be merged away.")
    if ticket.status == TicketStatus.WITH_MSP:
        number = f" (their ticket {ticket.msp_ticket_number})" if ticket.msp_ticket_number else ""
        return no(f"{ref} has been sent to the MSP{number}. Take it back from the MSP first, then merge it.")
    if ticket.status == TicketStatus.AWAITING_APPROVAL or ticket.pending_subrequests:
        return no(f"{ref} is waiting for approval. Merging it would lose the approval. Wait for the decision, or cancel the approval first.")
    return None


def _team_name(session: Session, ticket: Ticket) -> Optional[str]:
    from app.models import Team

    team = session.get(Team, ticket.team_id) if ticket.team_id else None
    return team.name if team is not None else None


def not_found(number: int) -> Refusal:
    return Refusal(number, None, None, f"There is no ticket {number} that you can open. Check the number.")


def typed_target(session: Session, user: User, levels: AccessContext, target: Ticket) -> Optional[Refusal]:
    """For a ticket number typed into the Merge into... card: "no such ticket" when the agent cannot open it, so no answer (not even
    "into itself") confirms that a ticket they cannot see exists."""
    return None if ticket_access(user, target, levels) >= Access.READ else not_found(target.number)


def into_itself(ticket: Ticket) -> Refusal:
    return Refusal(
        ticket.number, ticket.reference, ticket.subject,
        "A ticket cannot be merged into itself. Enter the number of the ticket you want to keep.",
    )


def same_person(session: Session, one: str, other: str) -> bool:
    """Whether two addresses are the same person (a linked identity or an old address counts), never a direct comparison."""
    one, other = one.strip().lower(), other.strip().lower()
    return one == other or other in addresses_of(session, one)


def display_name(session: Session, email: str) -> str:
    person = person_for_address(session, email)
    if person is not None and person.display_name:
        return person.display_name
    local = email.split("@")[0].replace(".", " ").replace("_", " ").replace("-", " ").strip()
    return local.title() or email


@dataclass
class SourceView:
    """What moves from one merged ticket, for the preview."""

    ticket: Ticket
    messages: int
    notes: int
    files: list[str]
    followers: list[str]  # names of the people who follow it (not its requester)
    requester: str  # name


@dataclass
class Plan:
    """The merge as the page shows it and the POST does it: who stays, who goes, what is left out and why."""

    survivor: Optional[Ticket]
    sources: list[Ticket]
    candidates: list[Ticket]  # every ticket that may be merged, oldest first: the choices for the survivor
    refused: list[Refusal]
    views: list[SourceView] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requesters: list[tuple[str, list[Ticket]]] = field(default_factory=list)  # who becomes a follower and is emailed: name, their merged tickets
    survivor_requester: str = ""
    locked: Optional[Ticket] = None  # a ticket in a split is among them: it is the only choice for the ticket to keep
    emails: list[dict] = field(default_factory=list)  # the notice each requester will get, as it will be sent (empty when the setting is off)

    @property
    def ready(self) -> bool:
        return self.survivor is not None and len(self.sources) >= 1


def suggested_survivor(tickets: list[Ticket]) -> Optional[Ticket]:
    """The oldest triaged ticket, else the oldest: only a default, the agent can choose any ticket that is allowed."""
    ordered = sorted(tickets, key=lambda t: (t.created_at, t.id or 0))
    triaged = [t for t in ordered if t.triaged_at is not None]
    return (triaged or ordered or [None])[0]


def _priority_rank(ticket: Ticket) -> int:
    """1 for P1 ... 4 for P4, 9 for none."""
    try:
        return int((ticket.priority or "p9")[1:])
    except ValueError:
        return 9


def build_plan(
    session: Session, user: User, levels: AccessContext, numbers: list[int], survivor_number: Optional[int] = None, *, strict: bool = False,
) -> Plan:
    """The plan for these ticket numbers. The survivor is `survivor_number` when that ticket may be kept, else the suggested one;
    when one of the tickets is a part of a split it is the only one that may be kept (it can never be merged away), so it is the
    survivor and the others are merged into it. Two tickets in a split cannot be merged together, so all of them are left out.
    `strict` is for a ticket's Merge into... card: the ticket typed is the one to keep and the rest are merged away, so a part
    among them is refused rather than made the survivor."""
    numbers = list(dict.fromkeys(numbers))[:MAX_TICKETS]
    candidates: list[Ticket] = []
    refused: list[Refusal] = []
    for number in numbers:
        ticket = get_by_number(session, number)
        if ticket is None:
            refused.append(not_found(number))
            continue
        # A ticket is a candidate when it can be kept (it passes the stricter-or-equal test for a survivor); who is kept is decided below.
        problem = refusal(session, user, levels, ticket, keep=(number == survivor_number) if strict else True)
        if problem is not None:
            # In a list of ticked tickets the reason is the one for a ticket that is merged away (its words are the general ones).
            refused.append((refusal(session, user, levels, ticket) if not strict else None) or problem)
        else:
            candidates.append(ticket)
    locked = None
    if not strict:
        in_split = [t for t in candidates if t.split_from_id is not None]
        if len(in_split) > 1:
            for t in in_split:
                refused.append(Refusal(
                    t.number, t.reference, t.subject,
                    f"{_label(t)} is in a split, and more than one of the ticked tickets is. Only one ticket in a split can be kept, "
                    "and a ticket in a split cannot be merged away. Tick one of them with the other tickets.",
                ))
            candidates = [t for t in candidates if t.split_from_id is None]
        elif in_split:
            locked = in_split[0]
    candidates.sort(key=lambda t: (t.created_at, t.id or 0))
    survivor = locked or next((t for t in candidates if t.number == survivor_number), None)
    if survivor is None and not strict:
        survivor = suggested_survivor(candidates)
    if strict and survivor is None:
        candidates = []  # the ticket to keep was refused: nothing to merge into
    sources = [t for t in candidates if survivor is not None and t.id != survivor.id] if len(candidates) >= MIN_TICKETS else []
    plan = Plan(survivor if len(candidates) >= MIN_TICKETS else None, sources, candidates, refused, locked=locked)
    if plan.survivor is not None:
        _describe(session, plan)
    return plan


def _describe(session: Session, plan: Plan) -> None:
    survivor = plan.survivor
    plan.survivor_requester = display_name(session, survivor.requester_email)
    by_person: dict[frozenset, tuple[str, list[Ticket]]] = {}
    for ticket in plan.sources:
        messages = session.exec(select(func.count()).select_from(Message).where(Message.ticket_id == ticket.id)).one()
        notes = session.exec(
            select(func.count()).select_from(Message).where(Message.ticket_id == ticket.id, Message.direction == MessageDirection.INTERNAL)
        ).one()
        files = [
            a.display_name or a.filename
            for a in session.exec(
                select(Attachment).where(Attachment.ticket_id == ticket.id, Attachment.is_inline.is_(False)).order_by(Attachment.id)
            ).all()
        ]
        followers = [
            display_name(session, f.email)
            for f in session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id).order_by(TicketFollower.id)).all()
        ]
        plan.views.append(SourceView(ticket, messages, notes, files, followers, display_name(session, ticket.requester_email)))
        if not same_person(session, ticket.requester_email, survivor.requester_email):
            key = frozenset(addresses_of(session, ticket.requester_email) | {ticket.requester_email.lower()})
            found = next((k for k in by_person if k & key), None)
            if found is None:
                by_person[key] = (display_name(session, ticket.requester_email), [ticket])
            else:
                by_person[found][1].append(ticket)
        if _priority_rank(ticket) < _priority_rank(survivor):
            plan.warnings.append(
                f"{_label(ticket)} is {ticket.priority.upper()} and {_label(survivor)} is "
                f"{survivor.priority.upper() if survivor.priority else 'not prioritised'}. Merging does not change the priority. "
                f"Change it on {_label(survivor)} afterwards if it should be higher."
            )
    triaged_sources = [t for t in plan.sources if t.triaged_at is not None]
    if survivor.triaged_at is None:
        extra = (
            f" Category, priority and team from {' and '.join(_label(t) for t in triaged_sources)} are not carried over."
            if triaged_sources else ""
        )
        plan.warnings.append(f"{_label(survivor)} is not triaged, so it stays in New.{extra} Triage it after the merge.")
    plan.requesters = list(by_person.values())
    if get_flag(session, MERGE_EMAIL_ENABLED):
        for name, tickets in plan.requesters:
            subject, body = merge_notice_text(session, tickets, survivor)
            plan.emails.append({"name": name, "subject": subject, "body": body, "references": ", ".join(_label(t) for t in tickets)})


@dataclass
class Result:
    survivor: Ticket
    merged: list[Ticket]
    messages: int = 0
    files: int = 0
    followers: int = 0
    emailed: int = 0


def follow(session: Session, ticket: Ticket) -> Ticket:
    """The ticket a conversation belongs on now: the ticket itself, or the one it was merged into (a reply to a merged ticket's
    number, by mail or in the portal, goes there). Never a chain, but followed to the end anyway."""
    seen = 0
    while ticket.merged_into_id is not None and seen < 10:
        target = session.get(Ticket, ticket.merged_into_id)
        if target is None:
            break
        ticket, seen = target, seen + 1
    return ticket


def _lock(session: Session, tickets: list[Ticket]) -> None:
    """Locks the tickets, lowest number first, and re-reads them, so two merges that touch the same tickets cannot deadlock or both win."""
    for ticket in sorted(tickets, key=lambda t: t.number):
        session.exec(select(Ticket.id).where(Ticket.id == ticket.id).with_for_update()).all()
        session.refresh(ticket)


def merge_tickets(
    session: Session, user: User, levels: AccessContext, survivor_number: int, source_numbers: list[int], *,
    add_requesters: bool = True, now: Optional[datetime] = None,
) -> Result:
    """Merges the tickets with `source_numbers` into the one with `survivor_number`. Every rule is checked again after the lock; if any
    ticket is refused nothing moves and MergeError says why, one line each. Does not commit."""
    now = now or datetime.now(timezone.utc)
    numbers = list(dict.fromkeys([survivor_number, *source_numbers]))
    if len(numbers) > MAX_TICKETS:
        raise MergeError(f"At most {MAX_TICKETS} tickets can be merged at once")
    if survivor_number in source_numbers:
        raise MergeError("A ticket cannot be merged into itself. Enter the number of the ticket you want to keep.")
    if not source_numbers:
        raise MergeError("Choose the tickets to merge")
    found = {n: get_by_number(session, n) for n in numbers}
    _lock(session, [t for t in found.values() if t is not None])
    problems: list[str] = []
    for number in numbers:
        ticket = found[number]
        problem = not_found(number) if ticket is None else refusal(session, user, levels, ticket, keep=number == survivor_number)
        if problem is not None:
            problems.append(problem.reason)
    if problems:
        raise MergeError("\n".join(problems))
    survivor = found[survivor_number]
    sources = sorted((found[n] for n in source_numbers), key=lambda t: t.number)

    result = Result(survivor, sources)
    by_person: dict[frozenset, list[Ticket]] = {}
    for source in sources:
        moved_messages = session.exec(select(func.count()).select_from(Message).where(Message.ticket_id == source.id)).one()
        moved_files = session.exec(select(func.count()).select_from(Attachment).where(Attachment.ticket_id == source.id, Attachment.is_inline.is_(False))).one()
        _repoint_pending(session, source, survivor)  # before the messages move: it finds them by where they are now
        session.exec(
            update(Message).where(Message.ticket_id == source.id).values(
                ticket_id=survivor.id, merged_from_ticket_id=func.coalesce(Message.merged_from_ticket_id, source.id)
            )
        )
        session.exec(update(Attachment).where(Attachment.ticket_id == source.id).values(ticket_id=survivor.id))
        moved_followers = _move_followers(session, source, survivor)
        if add_requesters and not same_person(session, source.requester_email, survivor.requester_email):
            moved_followers += _follow_requester(session, source, survivor, user)
        session.exec(update(Ticket).where(Ticket.merged_into_id == source.id).values(merged_into_id=survivor.id))
        merged_in(session, survivor, source)
        _close_as_merged(source, survivor, user, now)
        session.add(source)
        record_event(session, source, EVENT_MERGED_INTO, user.email, to_value=survivor.tag)
        record_event(
            session, survivor, EVENT_MERGED_IN, user.email, to_value=source.tag,
            detail=f"{moved_messages} message{'' if moved_messages == 1 else 's'}, {moved_files} file{'' if moved_files == 1 else 's'}, "
                   f"{moved_followers} follower{'' if moved_followers == 1 else 's'} moved",
        )
        log_action(session, user.email, "ticket", source.id, AUDIT_ACTION, f"merged into {survivor.tag}")
        result.messages += moved_messages
        result.files += moved_files
        result.followers += moved_followers
        _tell_assignee(session, source, survivor, user)
        if not same_person(session, source.requester_email, survivor.requester_email):
            key = frozenset(addresses_of(session, source.requester_email) | {source.requester_email.lower()})
            found_key = next((k for k in by_person if k & key), None)
            by_person.setdefault(found_key or key, []).append(source)
    survivor.updated_at = now
    session.add(survivor)
    log_action(
        session, user.email, "ticket", survivor.id, AUDIT_ACTION,
        "merged " + ", ".join(t.tag for t in sources) + f" into this ticket ({result.messages} messages, {result.files} files, {result.followers} followers)",
    )
    session.flush()
    for tickets in by_person.values():
        if record_merge_notice(session, tickets, survivor) is not None:
            result.emailed += 1
    return result


def _repoint_pending(session: Session, source: Ticket, survivor: Ticket) -> None:
    """Mail that is queued or held about a message that is about to move, and attachments waiting to be retried for it, now belong to
    the survivor: the sender builds an email from its ticket's visible messages, and the moved message is no longer one of the merged
    ticket's. Already sent mail stays with the merged ticket (its history). The merge notice is queued after this, on the merged ticket."""
    moving = select(Message.id).where(Message.ticket_id == source.id)
    session.exec(
        update(OutboundEmail)
        .where(or_(OutboundEmail.message_id.in_(moving), OutboundEmail.about_message_id.in_(moving)), OutboundEmail.sent_at.is_(None))
        .values(ticket_id=survivor.id)
    )
    session.exec(update(AttachmentRetry).where(AttachmentRetry.message_id.in_(moving)).values(ticket_id=survivor.id))
    session.exec(update(PendingAttachment).where(PendingAttachment.message_id.in_(moving)).values(ticket_id=survivor.id))


def _close_as_merged(source: Ticket, survivor: Ticket, user: User, now: datetime) -> None:
    """The merged ticket's own state: Closed, pointing at the survivor, its clock stopped, nothing left to chase or hand over.
    Set here and not through `set_status`, which would send the closing email and the feedback request and refuses a ticket
    that was never triaged."""
    source.status = TicketStatus.CLOSED
    source.closed_at = now
    source.resolved_at = source.resolved_at or now
    source.updated_at = now
    source.merged_into_id = survivor.id
    source.merged_at = now
    source.merged_by_id = user.id
    source.msp_hold = False
    source.chased_at = None
    source.chase_count = 0
    source.pending_subrequests = None
    source.sla_paused_at = None


def _move_followers(session: Session, source: Ticket, survivor: Ticket) -> int:
    """The merged ticket's followers follow the survivor (those who already do are left as they are). Returns how many were added."""
    existing = session.exec(select(TicketFollower).where(TicketFollower.ticket_id == survivor.id)).all()
    have = {f.email for f in existing}
    external = sum(1 for f in existing if not f.is_internal)
    moved = 0
    for follower in session.exec(select(TicketFollower).where(TicketFollower.ticket_id == source.id).order_by(TicketFollower.id)).all():
        if follower.email in have or same_person(session, follower.email, survivor.requester_email):
            session.delete(follower)  # already following, or the survivor's own requester (any of their addresses)
            continue
        if not follower.is_internal:
            if external >= MAX_EXTERNAL_FOLLOWERS:
                session.delete(follower)  # the survivor is full: the same limit as adding one by hand
                continue
            external += 1
        follower.ticket_id = survivor.id
        follower.merged_from_ticket_id = source.id
        session.add(follower)
        have.add(follower.email)
        moved += 1
    session.flush()
    return moved


def _follow_requester(session: Session, source: Ticket, survivor: Ticket, user: User) -> int:
    """The merged ticket's requester follows the survivor, so they see the conversation and can reply there. Not when they cannot be
    added (the never-follow list, too many followers, an address that is not valid): the merge goes on without."""
    try:
        follower = add_follower(session, survivor, source.requester_email, user.email)
    except (InvalidEmail, NeverFollowListed, TooManyFollowers):
        return 0
    if follower is None:
        return 0
    follower.merged_from_ticket_id = source.id
    session.add(follower)
    return 1


def _tell_assignee(session: Session, source: Ticket, survivor: Ticket, user: User) -> None:
    """The merged ticket's assignee, when it is not the survivor's assignee, hears of it in their bell."""
    if source.assigned_agent_id is None or source.assigned_agent_id == survivor.assigned_agent_id:
        return
    assignee = session.get(User, source.assigned_agent_id)
    if assignee is not None:
        notify(session, assignee, TICKET_MERGED, survivor, f"{REF} {survivor.subject}: {source.tag} was merged into it", user.email)


def merge_card_context(session: Session, ticket: Ticket, user: User, levels: AccessContext, card_values: Optional[dict]) -> dict:
    """What the open Merge into card alone reads: why this ticket cannot be merged (None when it can) and the number typed so far.
    `merge_context` includes it, so the whole page and the card on its own agree."""
    problem = refusal(session, user, levels, ticket)
    return {"merge_refusal": problem.reason if problem is not None else None, "merge_into": str((card_values or {}).get("into") or "")}


def merge_context(
    session: Session, ticket: Ticket, user: User, levels: AccessContext, card: Optional[str], card_values: Optional[dict],
    merge_result: Optional[dict],
) -> dict:
    """What the agent ticket page needs to draw a merge (#381): the open Merge into card, the notice after a merge, the banner and
    the list of what moved on a merged ticket, the tickets merged into this one, and where each follower came from. Only
    references and counts leave here for a ticket the viewer cannot open."""
    from app.messages import excerpt
    from app.visibility import visible_ticket_condition

    out: dict = {
        "merge_refusal": None, "merge_into": "", "merged_target": None, "merged_target_visible": False, "merged_in": [],
        "merged_moved": None, "merge_notice": None, "merge_follower_refs": {}, "merged_by": None,
    }
    if card == "merge":
        out.update(merge_card_context(session, ticket, user, levels, card_values))
    if ticket.merged_into_id is not None:
        target = session.get(Ticket, ticket.merged_into_id)
        visible = target is not None and ticket_access(user, target, levels) >= Access.READ
        out["merged_target"], out["merged_target_visible"] = target, visible
        out["merged_by"] = session.get(User, ticket.merged_by_id) if ticket.merged_by_id else None
        moved = session.exec(
            select(Message).where(Message.merged_from_ticket_id == ticket.id, Message.deleted_at.is_(None)).order_by(Message.created_at, Message.id)
        ).all()
        files = session.exec(
            select(func.count()).select_from(Attachment).where(Attachment.message_id.in_([m.id for m in moved]))
        ).one() if moved else 0
        followers = session.exec(select(func.count()).select_from(TicketFollower).where(TicketFollower.merged_from_ticket_id == ticket.id)).one()
        out["merged_moved"] = {
            "messages": len(moved), "files": files, "followers": followers,
            "excerpts": [
                {
                    "at": m.created_at, "who": (m.sender or "").split("<")[0].strip() or "Someone", "id": m.id,
                    "note": m.direction == MessageDirection.INTERNAL, "text": excerpt(m.body, 110),
                }
                for m in moved[:20]
            ] if visible else [],
        }
    condition = visible_ticket_condition(user, levels)
    query = select(Ticket).where(Ticket.merged_into_id == ticket.id)
    if condition is not None:
        query = query.where(condition)
    out["merged_in"] = list(session.exec(query.order_by(Ticket.number).limit(50)).all())
    from_ids = {f.merged_from_ticket_id for f in session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).all() if f.merged_from_ticket_id}
    if from_ids:
        refs = {t.id: t.reference for t in session.exec(select(Ticket).where(Ticket.id.in_(from_ids))).all()}
        out["merge_follower_refs"] = refs
    if merge_result:
        numbers = []
        for part in (merge_result.get("merged") or "").split(",")[:MAX_TICKETS]:
            if part.strip().isdecimal() and 0 < len(part.strip()) <= MAX_NUMBER_DIGITS:
                numbers.append(int(part))
        query = select(Ticket).where(Ticket.number.in_(numbers), Ticket.merged_into_id == ticket.id)
        if condition is not None:
            query = query.where(condition)
        done = session.exec(query.order_by(Ticket.number)).all() if numbers else []
        if done:
            out["merge_notice"] = {"tickets": done, "emailed": merge_result.get("mailed", 0), "followers": merge_result.get("followed", 0)}
    return out
