"""What each ticket type may carry (#372). The one place the per-type rules live; the labels are `TicketType.label`.

- Only a **service request** has a Due date, a Required by date and a kind of request. For it the Due date is the SLA
  resolution target, and Scheduled needs the Due date and does not pause the clock.
- A service request has **no impact, urgency or priority** (#423); every other type has them.
- An **incident, major incident or problem** is measured by impact x urgency only. It may be Scheduled for a day the
  agent chooses (`Ticket.scheduled_for`, with a reason): that day is when it comes back to Open, never an SLA target,
  and the SLA clock is paused while it is Scheduled, as it is in Awaiting user.
"""

from datetime import date
from typing import Optional

from sqlalchemy import case
from sqlmodel import Session, select

from app.models import ApprovalGroup, RequestType, Ticket, TicketApproval, TicketStatus, TicketType


def takes_due_date(ticket_type: TicketType) -> bool:
    """Whether a ticket of this type may have a Due date, a Required by date and a kind of request."""
    return ticket_type == TicketType.SERVICE_REQUEST


def takes_priority(ticket_type: TicketType) -> bool:
    """Whether a ticket of this type has an impact, an urgency and a priority (#423). A service request has none: its SLA
    targets come from the kind of request and its urgency is said with the Due date (`sla.targets_for`)."""
    return ticket_type != TicketType.SERVICE_REQUEST


def pauses_sla(ticket_type: TicketType, status: TicketStatus) -> bool:
    """Whether the SLA clock is stopped while a ticket of this type is in this status: Awaiting user always, Scheduled
    for every type but a service request (its Due date is the target and does not move)."""
    if status == TicketStatus.AWAITING_USER:
        return True
    return status == TicketStatus.SCHEDULED and not takes_due_date(ticket_type)


def pauses_sla_for(session: Session, ticket: Ticket, status: TicketStatus) -> bool:
    """Whether the SLA clock is stopped while this ticket is in `status`: `pauses_sla`, and Awaiting approval too when the
    approvers are outside IT (#421). That is the pending approval's copy of the group's switch; with no pending approval
    (the status was just entered and the round not yet started, a restart, or waiting for approvers) it is the group's
    own switch, and a group that is gone counts as outside IT. The one place the rule lives: `sla.on_status_change` and
    `sla.sync_approval_pause` both ask it."""
    if status != TicketStatus.AWAITING_APPROVAL:
        return pauses_sla(ticket.type, status)
    if ticket.id is not None:
        pending = session.exec(
            select(TicketApproval.pauses_sla).where(TicketApproval.ticket_id == ticket.id, TicketApproval.status == "pending")
        ).first()
        if pending is not None:
            return pending
    request_type = session.get(RequestType, ticket.request_type_id) if ticket.request_type_id else None
    group = session.get(ApprovalGroup, request_type.approval_group_id) if request_type and request_type.approval_group_id else None
    return group.pauses_sla if group is not None else True


def scheduled_date(ticket: Ticket) -> Optional[date]:
    """The day a Scheduled ticket comes back to Open: a service request's Due date, else its Scheduled-for date."""
    return ticket.due_on if takes_due_date(ticket.type) else ticket.scheduled_for


SCHEDULED_DATE_SQL = case((Ticket.type == TicketType.SERVICE_REQUEST, Ticket.due_on), else_=Ticket.scheduled_for)  # scheduled_date(), for queries
