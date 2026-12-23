"""Reading the requester's feedback (phase 4G). Writing it is app/action_links.py.

Who may read which row is decided in app/visibility.py (`feedback_condition`): admins all of it,
an agent only the feedback about tickets they resolved. Feedback comments are personal data: the
Phase 7 anonymisation work must cover `ticket_feedback.comment` (see docs/build-plan.md)."""

from typing import Mapping, Optional

from sqlalchemy import or_
from sqlmodel import Session, select

from app.models import Ticket, TicketFeedback, User, UserRole
from app.pagination import Page, paginate
from app.visibility import feedback_condition


# Admin > Feedback's sortable columns (#390): key -> (label, the direction a first click gives). Blank is newest first.
SORTS = {"time": ("Time", "desc"), "rating": ("Rating", "asc")}


def _order(sort: str, direction: str):
    """ORDER BY terms for a header sort; every one ends on the id, so paging is stable (a rating sort breaks ties by
    newest first)."""
    pick = (lambda column: column.desc()) if direction == "desc" else (lambda column: column.asc())
    if sort == "rating":
        return [pick(TicketFeedback.rating), TicketFeedback.created_at.desc(), pick(TicketFeedback.id)]
    if sort == "time" and direction == "asc":
        return [TicketFeedback.created_at.asc(), TicketFeedback.id.asc()]
    return [TicketFeedback.created_at.desc(), TicketFeedback.id.desc()]


def feedback_query(user: User, agent_id: Optional[int] = None, rating: Optional[int] = None, sort: str = "", direction: str = ""):
    """Newest first (or by `sort`, one of SORTS), rows (feedback, ticket), restricted to what `user` may read. The agent
    filter can only narrow what the person could already see."""
    query = (
        select(TicketFeedback, Ticket)
        .join(Ticket, Ticket.id == TicketFeedback.ticket_id)
        .where(feedback_condition(user))
        .order_by(*_order(sort, direction))
    )
    if agent_id is not None:
        query = query.where(TicketFeedback.resolved_by_id == agent_id)
    if rating is not None:
        query = query.where(TicketFeedback.rating == rating)
    return query


def feedback_page(
    session: Session, user: User, page_number: int, query_params: Mapping[str, str],
    agent_id: Optional[int] = None, rating: Optional[int] = None, sort: str = "", direction: str = "",
) -> Page:
    return paginate(session, feedback_query(user, agent_id, rating, sort, direction), page_number, query_params)


def resolvers_with_feedback(session: Session) -> list[User]:
    """The agents the admin filter offers: every current agent, and anyone who has been rated."""
    rated = select(TicketFeedback.resolved_by_id).where(TicketFeedback.resolved_by_id.is_not(None))
    return list(session.exec(
        select(User).where(or_(User.role.in_((UserRole.AGENT, UserRole.SUPER_ADMIN)), User.id.in_(rated)))
        .order_by(User.email)
    ).all())


def feedback_for_ticket(session: Session, user: User, ticket: Ticket) -> list[TicketFeedback]:
    """The feedback on one ticket that `user` may read (none for most agents)."""
    return list(session.exec(
        select(TicketFeedback)
        .where(TicketFeedback.ticket_id == ticket.id, feedback_condition(user))
        .order_by(TicketFeedback.created_at, TicketFeedback.id)
    ).all())
