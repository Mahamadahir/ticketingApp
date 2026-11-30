"""What each ticket type may carry (#372). The one place the per-type rules live; the labels are `TicketType.label`.

- Only a **service request** has a Due date, a Required by date and a kind of request. For it the Due date is the SLA
  resolution target, and Scheduled needs the Due date and does not pause the clock.
- An **incident, major incident or problem** is measured by impact x urgency only. It may be Scheduled for a day the
  agent chooses (`Ticket.scheduled_for`, with a reason): that day is when it comes back to Open, never an SLA target,
  and the SLA clock is paused while it is Scheduled, as it is in Awaiting user.
"""

from datetime import date
from typing import Optional

from sqlalchemy import case

from app.models import Ticket, TicketStatus, TicketType


def takes_due_date(ticket_type: TicketType) -> bool:
    """Whether a ticket of this type may have a Due date, a Required by date and a kind of request."""
    return ticket_type == TicketType.SERVICE_REQUEST


def pauses_sla(ticket_type: TicketType, status: TicketStatus) -> bool:
    """Whether the SLA clock is stopped while a ticket of this type is in this status: Awaiting user always, Scheduled
    for every type but a service request (its Due date is the target and does not move)."""
    if status == TicketStatus.AWAITING_USER:
        return True
    return status == TicketStatus.SCHEDULED and not takes_due_date(ticket_type)


def scheduled_date(ticket: Ticket) -> Optional[date]:
    """The day a Scheduled ticket comes back to Open: a service request's Due date, else its Scheduled-for date."""
    return ticket.due_on if takes_due_date(ticket.type) else ticket.scheduled_for


SCHEDULED_DATE_SQL = case((Ticket.type == TicketType.SERVICE_REQUEST, Ticket.due_on), else_=Ticket.scheduled_for)  # scheduled_date(), for queries
