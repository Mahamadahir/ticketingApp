"""A problem's Next review date (#424). Nothing here commits.

A problem is an investigation: no one can promise when the cause is found, so it has no resolution target. What goes wrong
with problems is that they are forgotten, so it has a **Next review** date instead (`Ticket.next_review_on`), and the agent
chooses the next one at each review. The resolution deadline (`resolution_due_at`) is the end of that day in the default time
zone (`sla.recalculate_deadlines`), so the queue sort, the chip and the reports work as they do for a Due date; the first
response still comes from the priority. A pause (Awaiting user, Scheduled) does not move the date.

- `start_review` sets the date when a ticket becomes a problem (triage or retype): today + `problem_review_days`.
- `clear_review` removes it when the ticket stops being a problem; the type's own targets apply then (`sla.targets_for`).
- `record_review` is the Record a review action of the ticket page: an internal note, the next date (the agent may choose it,
  after today and at most `problem_review_max_days` ahead), a `problem_reviewed` event and the deadline worked out again.
  The route writes the audit entry.
- A reopened problem whose date is spent gets a new one (`sla._restart_resolution`).
"""

from datetime import date, datetime, timezone
from typing import Optional

from sqlmodel import Session, select

from app.messages import add_note
from app.models import FINISHED_STATUSES, Ticket, TicketEvent, TicketType, User
from app.settings_store import PROBLEM_REVIEW_MAX_DAYS, count_setting
from app.sla import default_review_date, recalculate_deadlines, review_today
from app.ticket_service import EVENT_PROBLEM_REVIEWED, EVENT_REVIEW_DATE_CHANGED, record_event

MAX_NOTE_LENGTH = 5000


class ReviewError(ValueError):
    """A review that cannot be recorded, worded for the agent."""


def _iso(day: Optional[date]) -> Optional[str]:
    return day.isoformat() if day else None


def start_review(session: Session, ticket: Ticket, actor_email: Optional[str], now: Optional[datetime] = None) -> None:
    """The ticket has become a problem: its Next review is today + `problem_review_days`, with an event, and its deadlines are
    worked out again (no resolution target; the review day is the deadline). Does nothing when it already has a date."""
    if ticket.type != TicketType.PROBLEM or ticket.next_review_on is not None:
        return
    ticket.next_review_on = default_review_date(session, now)
    session.add(ticket)
    record_event(session, ticket, EVENT_REVIEW_DATE_CHANGED, actor_email, None, ticket.next_review_on.isoformat(), detail="now a problem")
    recalculate_deadlines(session, ticket)


def clear_review(session: Session, ticket: Ticket, actor_email: Optional[str]) -> None:
    """The ticket is no longer a problem: its Next review goes (an event says so) and the type's own targets apply."""
    if ticket.next_review_on is None:
        return
    before, ticket.next_review_on = ticket.next_review_on, None
    session.add(ticket)
    record_event(session, ticket, EVENT_REVIEW_DATE_CHANGED, actor_email, before.isoformat(), None, detail="no longer a problem")
    recalculate_deadlines(session, ticket)


def check_can_review(ticket: Ticket) -> None:
    """Raises ReviewError unless a review can be recorded on this ticket: an unfinished, triaged problem."""
    if ticket.type != TicketType.PROBLEM:
        raise ReviewError("Only a problem has reviews")
    if ticket.triaged_at is None:
        raise ReviewError("Triage the problem first")
    if ticket.merged_into_id is not None:
        raise ReviewError("This problem was merged into another ticket")
    if ticket.status in FINISHED_STATUSES:
        raise ReviewError("A resolved or closed problem is no longer reviewed")


def review_offered(ticket: Ticket) -> bool:
    """Whether the ticket page offers Record a review (the ticket page's own chip rule; the route checks again)."""
    try:
        check_can_review(ticket)
    except ReviewError:
        return False
    return True


def parse_review_date(text: Optional[str]) -> date:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        raise ReviewError("Choose the date of the next review")


def record_review(
    session: Session, ticket: Ticket, actor: User, note: Optional[str], next_on: Optional[str], now: Optional[datetime] = None,
) -> tuple[Optional[date], date]:
    """Records a review of a problem: the note (internal, required), the next review date (after today, at most
    `problem_review_max_days` ahead, in the default time zone), a `problem_reviewed` event with the old and new date, and the
    deadline worked out again. Returns (the date before, the date now). Raises ReviewError before changing anything."""
    check_can_review(ticket)
    now = now or datetime.now(timezone.utc)
    body = (note or "").strip()
    if not body:
        raise ReviewError("Say what was found or done at this review")
    if len(body) > MAX_NOTE_LENGTH:
        raise ReviewError(f"Keep the note under {MAX_NOTE_LENGTH} characters")
    chosen = parse_review_date(next_on)
    today = review_today(session, now)
    longest = count_setting(session, PROBLEM_REVIEW_MAX_DAYS)
    if chosen <= today:
        raise ReviewError("The next review must be after today")
    if (chosen - today).days > longest:
        raise ReviewError(f"The next review can be at most {longest} days ahead")
    before = ticket.next_review_on
    add_note(session, ticket, actor, f"Review: {body}")
    ticket.next_review_on = chosen
    ticket.updated_at = now
    session.add(ticket)
    record_event(session, ticket, EVENT_PROBLEM_REVIEWED, actor.email, _iso(before), chosen.isoformat())
    recalculate_deadlines(session, ticket)
    return before, chosen


def last_review(session: Session, ticket: Ticket) -> Optional[tuple[str, datetime]]:
    """(who, when) of the latest recorded review, for the Service level box, or None when there has been none."""
    event = session.exec(
        select(TicketEvent).where(TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == EVENT_PROBLEM_REVIEWED)
        .order_by(TicketEvent.created_at.desc(), TicketEvent.id.desc())
    ).first()
    if event is None:
        return None
    person = session.exec(select(User).where(User.email == event.actor_email)).first() if event.actor_email else None
    return (person.display_name if person else (event.actor_email or "someone")), event.created_at
