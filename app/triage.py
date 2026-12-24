"""Triage and re-assignment. Neither commits: the caller does, so the change, its
events and its audit entry land together.

Triage classifies a ticket (type, category, and so team) and is a separate act
from assignment: a triager may assign the ticket in the same step, or leave it
for the team. Re-assignment moves a triaged ticket to a team and an agent in it,
or leaves it unassigned in that team; it is not an escalation."""

from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Session

from app.approvals import start_approvals, status_after_triage
from app.categories import is_selectable, path_of, team_id_for
from app.notifications import notify_assigned
from app.required_by import RequiredByError, clear_dates, refresh_default_due, refuse_morning_started, requester_today
from app.models import (
    FINISHED_STATUSES,
    Category,
    RequestType,
    Team,
    Ticket,
    TicketStatus,
    TicketType,
    User,
)
from app.problem_reviews import clear_review, start_review
from app.sla import (
    Level, apply_impact_urgency, clear_priority, describe_priority, follow_type_change, make_major_incident_p1,
    recalculate_deadlines, set_impact_urgency,
)
from app.ticket_service import (
    EVENT_ASSIGNED,
    EVENT_CATEGORY_CHANGED,
    EVENT_DUE_CHANGED,
    EVENT_ESCALATED,
    EVENT_REQUEST_TYPE,
    EVENT_SCHEDULED_FOR_CHANGED,
    EVENT_TEAM_CHANGED,
    EVENT_TRIAGED,
    EVENT_TYPE_CHANGED,
    record_event,
    set_status,
)
from app.ticket_types import takes_due_date, takes_priority
from app.request_questions import QuestionError, drop_other_answers, save_answers
from app.visibility import team_members


class TriageError(ValueError):
    """A reason triage or re-assignment cannot go ahead, worded for the user."""


NEEDS_IMPACT_URGENCY = "Choose the impact and urgency"


def change_type(
    session: Session, ticket: Ticket, new_type: TicketType, actor_email: str,
    impact: Optional[Level] = None, urgency: Optional[Level] = None,
) -> None:
    """Changes the ticket's type. The number stays, so links and email subjects keep
    working; only the display prefix follows the type (INC-12 shows as SR-12).
    A service request has no impact, urgency or priority (#423): becoming one clears them (an event records the old
    priority), and a triaged service request becoming any other type needs `impact` and `urgency` (TriageError without them),
    except a major incident, which is P1. An untriaged ticket is given its priority by triage itself."""
    if new_type == ticket.type:
        return
    old_type = ticket.type
    if (
        takes_priority(new_type) and not takes_priority(old_type) and ticket.triaged_at is not None
        and new_type != TicketType.MAJOR_INCIDENT and (impact is None or urgency is None)
    ):
        raise TriageError(NEEDS_IMPACT_URGENCY)
    if (
        new_type == TicketType.SERVICE_REQUEST and ticket.status == TicketStatus.SCHEDULED and ticket.scheduled_for is not None
    ):
        # Its Scheduled-for day becomes the Due date (the SLA target), so it must be a day Scheduled could be set for.
        try:
            if ticket.scheduled_for < requester_today(session, ticket):
                raise RequiredByError("its Scheduled for day is already past")
            refuse_morning_started(session, ticket, ticket.scheduled_for)
        except RequiredByError as error:
            raise TriageError(f"Take the ticket out of Scheduled before making it a service request: {error}")
    ticket.type = new_type
    session.add(ticket)
    record_event(session, ticket, EVENT_TYPE_CHANGED, actor_email, old_type.value, new_type.value)
    _follow_type_dates(session, ticket, old_type, actor_email)
    if new_type == TicketType.PROBLEM:
        start_review(session, ticket, actor_email)  # no resolution target: a Next review date (#424)
    elif old_type == TicketType.PROBLEM:
        clear_review(session, ticket, actor_email)  # the type's own targets apply again (#420)
    if not takes_priority(new_type):
        clear_priority(session, ticket, actor_email)
    elif new_type == TicketType.MAJOR_INCIDENT:
        # Always P1 (#420), with an event unless it is being triaged; retyping away later keeps High/High and unlocks it.
        make_major_incident_p1(session, ticket, actor_email)
    elif not takes_priority(old_type) and ticket.triaged_at is not None:
        # A service request retyped: it is given the impact and urgency asked for, with an event.
        set_impact_urgency(session, ticket, impact, urgency, actor_email, "the type changed from service request")
    if new_type != TicketType.SERVICE_REQUEST and ticket.request_type_id is not None:
        # No longer a service request, so no longer one of the catalogue's kinds (and its
        # approvers have nothing to approve).
        request_type = session.get(RequestType, ticket.request_type_id)
        ticket.request_type_id = None
        record_event(
            session, ticket, EVENT_REQUEST_TYPE, actor_email,
            from_value=request_type.name if request_type else None, detail="retyped",
        )


def _follow_type_dates(session: Session, ticket: Ticket, old_type: TicketType, actor_email: str) -> None:
    """Only a service request has a Due date and a Required by (#372). Leaving that type clears both, each with its ticket
    event (the kind of request is cleared by `change_type`); a Scheduled ticket keeps its day, which becomes its
    Scheduled-for date. Becoming a service request while Scheduled turns that day into the Due date, which Scheduled needs
    there. The deadlines and the pause (Scheduled pauses every type's clock but a service request's) follow the new type."""
    was, now = takes_due_date(old_type), takes_due_date(ticket.type)
    if was == now:
        return
    why = "no longer a service request" if was else "now a service request"
    if was:
        day = ticket.due_on
        clear_dates(session, ticket, actor_email, why)
        if ticket.status == TicketStatus.SCHEDULED and day is not None:
            ticket.scheduled_for = day
            ticket.scheduled_reason = "Planned day kept when the ticket stopped being a service request"
            record_event(session, ticket, EVENT_SCHEDULED_FOR_CHANGED, actor_email, None, day.isoformat(), ticket.scheduled_reason)
    elif ticket.status == TicketStatus.SCHEDULED and ticket.scheduled_for is not None:
        day, ticket.scheduled_for, ticket.scheduled_reason = ticket.scheduled_for, None, None
        ticket.due_on, ticket.due_set_by_hand = day, True
        record_event(session, ticket, EVENT_DUE_CHANGED, actor_email, None, day.isoformat(), "the day it was Scheduled for, now a service request")
    session.add(ticket)
    recalculate_deadlines(session, ticket)
    follow_type_change(session, ticket)


MAX_REASON_LENGTH = 500


def clean_reason(reason: Optional[str], what: str) -> str:
    """The reason an agent gives for changing `what` on the ticket page: required, one trimmed piece of text of a sensible length."""
    reason = (reason or "").strip()
    if not reason:
        raise TriageError(f"Say why you are changing the {what}")
    if len(reason) > MAX_REASON_LENGTH:
        raise TriageError(f"Keep the reason under {MAX_REASON_LENGTH} characters")
    return reason


def change_category(session: Session, ticket: Ticket, category: Category, actor: User, reason: Optional[str]) -> bool:
    """Changes the category of a triaged, unfinished ticket from the ticket page (#254). A reason is required and is kept on
    the event (the caller writes the audit entry). It does NOT move the ticket: the team and the assignee stay, because
    Re-assign and Escalate are what move a ticket. Returns whether anything changed. Does not commit."""
    if ticket.triaged_at is None:
        raise TriageError("Triage the ticket first; triage sets its category")
    if ticket.status in FINISHED_STATUSES:
        raise TriageError("A resolved or closed ticket's category can no longer be changed")
    reason = clean_reason(reason, "category")
    if not is_selectable(session, category):
        raise TriageError("That category is no longer in use")
    if team_id_for(session, category) is None:
        raise TriageError("That category has no team yet. Ask a super admin to give it one.")
    if ticket.category_id == category.id:
        return False
    previous = session.get(Category, ticket.category_id) if ticket.category_id else None
    ticket.category_id = category.id
    ticket.needs_category_review = category.is_other
    ticket.updated_at = datetime.now(timezone.utc)
    session.add(ticket)
    record_event(
        session, ticket, EVENT_CATEGORY_CHANGED, actor.email,
        from_value=path_of(session, previous) if previous else None, to_value=path_of(session, category), detail=reason,
    )
    return True


def _assignee_for(session: Session, team_id: int, assignee: Optional[User]) -> Optional[User]:
    if assignee is not None and not assignee.is_active:
        raise TriageError("The person you chose is inactive (their account is disabled)")
    if assignee is not None and assignee.id not in {member.id for member in team_members(session, team_id)}:
        raise TriageError("The person you chose is not a member of that team")
    return assignee


def set_assignee(session: Session, ticket: Ticket, assignee: Optional[User], actor: Optional[User]) -> None:
    """Changes who the ticket is assigned to, recording it. None unassigns. `actor` None is the system (an
    automatic sub-request, app/subrequests.py)."""
    actor_email = actor.email if actor is not None else "system"
    previous = session.get(User, ticket.assigned_agent_id) if ticket.assigned_agent_id else None
    if (previous.id if previous else None) == (assignee.id if assignee else None):
        return
    ticket.assigned_agent_id = assignee.id if assignee else None
    session.add(ticket)
    record_event(
        session, ticket, EVENT_ASSIGNED, actor_email,
        from_value=previous.email if previous else None,
        to_value=assignee.email if assignee else None,
    )
    if assignee is not None:
        notify_assigned(session, ticket, assignee, actor_email)


def triage_ticket(
    session: Session,
    ticket: Ticket,
    actor: Optional[User],
    *,
    ticket_type: TicketType,
    category: Category,
    impact: Optional[Level] = None,
    urgency: Optional[Level] = None,
    assignee: Optional[User] = None,
    request_type: Optional[RequestType] = None,
    automatic_from: Optional[RequestType] = None,
    answers: Optional[dict[int, str]] = None,
    approval_covered: bool = False,
    answers_required: bool = True,
) -> None:
    """Classifies an untriaged ticket and moves it from New to Open. The category
    decides the team; the type may change (the number does not); impact and urgency give the priority and start the SLA deadlines
    of every type but a service request, which has neither (they are ignored for it: its targets come from its kind of
    request) and a major incident, which is always P1. Any other type needs both (TriageError).
    Assigning is optional and independent. `request_type` is the kind of request chosen for a service request
    (None leaves it as it was); it is set before the approvers are looked up, so it decides whether approval is needed.
    `actor` None is the system: a portal request whose type has all its defaults triages itself (`automatic_from` is that
    type, named on the triaged event; app/request_types.py `self_triage`). The system assigns no one.
    `answers` are the form answers typed on the triage form (question id -> text, app/request_questions.py): a kind
    of request with required questions cannot be triaged until each is answered, here or earlier.
    An automatic sub-request (app/subrequests.py) passes `approval_covered` (its parent's approval covers it, so it
    opens without asking its own approvers) and `answers_required` False (it has none to give: the answers are
    its parent's)."""
    actor_email = actor.email if actor is not None else "system"
    if actor is None and assignee is not None:
        raise TriageError("The system does not assign tickets")
    if ticket.triaged_at is not None:
        raise TriageError("This ticket has already been triaged")
    if not is_selectable(session, category):
        raise TriageError("That category is no longer in use")
    team_id = team_id_for(session, category)
    if team_id is None:
        raise TriageError(
            "That category has no team yet. Ask a super admin to give it one "
            "(for 'Other', set a default triage team under Settings)."
        )
    assignee = _assignee_for(session, team_id, assignee)

    now = datetime.now(timezone.utc)
    if ticket_type == TicketType.MAJOR_INCIDENT:
        impact = urgency = Level.HIGH  # a major incident is always P1: what was chosen is ignored
    elif takes_priority(ticket_type) and (impact is None or urgency is None):
        raise TriageError(NEEDS_IMPACT_URGENCY)
    change_type(session, ticket, ticket_type, actor_email)
    if request_type is not None and request_type.id != ticket.request_type_id:
        if ticket.type != TicketType.SERVICE_REQUEST:
            raise TriageError("Only a service request has a kind of request")
        if not request_type.is_active:
            raise TriageError("That kind of request is no longer available")
        previous = session.get(RequestType, ticket.request_type_id) if ticket.request_type_id else None
        ticket.request_type_id = request_type.id
        session.add(ticket)
        record_event(
            session, ticket, EVENT_REQUEST_TYPE, actor_email,
            from_value=previous.name if previous else None, to_value=request_type.name, detail="chosen at triage",
        )
        refresh_default_due(session, ticket, actor_email)
    drop_other_answers(session, ticket, actor_email)
    if ticket.request_type_id is not None:
        try:
            save_answers(session, ticket, answers or {}, actor_email, first_time=True, require_all=answers_required)
        except QuestionError as error:
            raise TriageError(str(error))

    previous_team = session.get(Team, ticket.team_id) if ticket.team_id else None
    new_team = session.get(Team, team_id)
    ticket.category_id = category.id
    ticket.team_id = team_id
    ticket.triaged_at = now
    ticket.triaged_by_id = actor.id if actor is not None else None
    ticket.needs_category_review = category.is_other
    ticket.updated_at = now
    session.add(ticket)
    # No priority event: the triaged event below carries the first priority.
    if takes_priority(ticket_type):
        apply_impact_urgency(session, ticket, impact, urgency)
    else:
        ticket.impact = ticket.urgency = ticket.priority = None  # a service request has none
    recalculate_deadlines(session, ticket)  # a service request's targets come from its kind of request, not the priority
    # A ticket made already as a problem (a split's part) never changed type, so it has no Next review date yet (#424).
    start_review(session, ticket, actor_email)

    record_event(
        session, ticket, EVENT_TRIAGED, actor_email,
        to_value=path_of(session, category),
        detail=f"{ticket_type.value}, team {new_team.name}" + (f", {describe_priority(ticket)}" if ticket.priority else "")
        + (f"; triaged automatically from request type {automatic_from.name}" if automatic_from is not None else ""),
    )
    if previous_team is None or previous_team.id != team_id:
        record_event(
            session, ticket, EVENT_TEAM_CHANGED, actor_email,
            from_value=previous_team.name if previous_team else None, to_value=new_team.name,
        )
    # Triaged is what lets it leave New. Set after triaged_at so set_status allows it.
    # A catalogue request with approvers waits for them (Awaiting approval) instead of opening.
    target = TicketStatus.OPEN if approval_covered else status_after_triage(session, ticket)
    set_status(session, ticket, target, actor_email)
    if target == TicketStatus.AWAITING_APPROVAL:
        start_approvals(session, ticket, actor_email)
    if assignee is not None:
        set_assignee(session, ticket, assignee, actor)
    elif ticket.assigned_agent_id is not None and actor is not None:
        # Choosing no one leaves the assignment as it is (the ticket may have been handed
        # to someone to triage), unless that person is not in the team it now belongs to:
        # access follows the team, so they could no longer open it.
        # An inactive assignee stays (the ticket page marks them and Admin > Users lists them).
        if ticket.assigned_agent_id not in {member.id for member in team_members(session, team_id, include_inactive=True)}:
            set_assignee(session, ticket, None, actor)


MOVE_REASSIGN = "reassign"
MOVE_ESCALATE = "escalate"


def move_ticket(
    session: Session,
    ticket: Ticket,
    actor: User,
    team: Team,
    assignee: Optional[User],
    *,
    kind: str,
    reason: Optional[str] = None,
) -> bool:
    """The one place a ticket changes team: sets the team and the assignee (None leaves it
    unassigned there), records the move and any assignment change, and touches the ticket.
    Returns whether anything changed. Re-assign and escalation both go through it, and differ only
    in who chose the team and what else they do (the extras of an escalation are in
    app/escalation.py). The caller checks the move is allowed and that the assignee is in the team.

    One event records the team change, by kind: team_changed for a re-assign, escalated
    (carrying the reason) for an escalation, so a move is never recorded twice."""
    if kind not in (MOVE_REASSIGN, MOVE_ESCALATE):
        raise ValueError(f"Unknown kind of move: {kind}")
    if kind == MOVE_ESCALATE and ticket.team_id == team.id:
        # The caller marks the ticket escalated; with no move there would be no event to show it.
        raise ValueError("An escalation must move the ticket to a different team")
    changed = False
    if ticket.team_id != team.id:
        previous_team = session.get(Team, ticket.team_id) if ticket.team_id else None
        ticket.team_id = team.id
        session.add(ticket)
        record_event(
            session, ticket, EVENT_ESCALATED if kind == MOVE_ESCALATE else EVENT_TEAM_CHANGED, actor.email,
            from_value=previous_team.name if previous_team else None, to_value=team.name,
            detail=reason if kind == MOVE_ESCALATE else None,
        )
        changed = True

    before = ticket.assigned_agent_id
    set_assignee(session, ticket, assignee, actor)
    changed = changed or ticket.assigned_agent_id != before
    if changed:
        ticket.updated_at = datetime.now(timezone.utc)
        session.add(ticket)
    return changed


def reassign_ticket(
    session: Session, ticket: Ticket, actor: User, *, team: Team, assignee: Optional[User] = None
) -> bool:
    """Moves a triaged ticket to a team and an agent in it, or leaves it
    unassigned there. Returns whether anything changed. No reason is needed and
    it is not an escalation."""
    if ticket.triaged_at is None:
        raise TriageError("Triage the ticket first; its category decides the team")
    assignee = _assignee_for(session, team.id, assignee)
    return move_ticket(session, ticket, actor, team, assignee, kind=MOVE_REASSIGN)
