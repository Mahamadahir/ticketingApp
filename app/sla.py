"""Priority and the SLA clock. Nothing here commits.

Impact (how many people) x urgency (how bad for them) gives a priority, P1 to P4.
Where a ticket's two targets, first response and resolution, come from depends on its type, and `targets_for` is the one
place that decides it (#420): an incident or problem takes them from its priority, a major incident is always P1 (High
impact, High urgency: `make_major_incident_p1`), and a service request takes them from its kind of request
(`RequestType.first_response_minutes`, `fulfilment_days`) or, when that is blank or there is no kind ("Other request"),
from the `sr_*` settings. All of them are admin settings (app/settings_store.py), never constants. The clock is 24/7 and stops while
the ticket is Awaiting user, and while an incident, major incident or problem is Scheduled (`ticket_types.pauses_sla`;
a service request's Scheduled does not stop it, its Due date is the target). A service request with a Due date
(app/required_by.py) is measured against the end of that day in the requester's time zone
instead of the resolution target, and the wait never moves that date.

A problem has no resolution target (#424): no one can promise when a cause is found. It has a Next review date
(`Ticket.next_review_on`, set and moved in app/problem_reviews.py) and its resolution deadline is the end of that day in the
default time zone, so the queue, the chip and the stored deadline work as for a Due date. Its first response still comes from
its priority. Pauses do not move a review date, as they do not move a Due date.

A ticket with sub-tickets (app/splitting.py) is measured through them (#405): it shows no countdown, is not counted as
breached or at risk and sorts with the tickets that have no running clock. Its stored deadlines stay as recorded. The
functions here that take `has_parts` are told by the caller; the queue sort asks in SQL (`splitting.has_parts_sql`).

A reopen restarts the resolution target (#355): the new deadline is the reopen time plus the type's resolution
target (`targets_for`), counting only the time paused after the reopen, and a Due date is then no longer the target (it stays on the
ticket). `resolution_restarted_at` holds the latest reopen. The first resolution is kept on the ticket
(`first_resolved_at`, `first_resolution_due_at`, `first_resolution_paused_seconds`) so the reports judge it once, against
the target it had. Resolving or closing an open ticket that nobody answered counts as the first response (`on_status_change`).

Deadlines are stored on the ticket: sla_start (created_at unless `sla_starts_at` is set) + target + time spent paused. They
move only when the priority, the kind of request, the Due date or the type changes, or a pause ends (changed targets
never touch tickets that already have deadlines), so the queue can sort on them
in SQL. While a ticket is paused its stored deadlines are not final, so it is shown
as paused and sorted after tickets whose clock is running.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, null, or_, select as sa_select
from sqlmodel import Session

from app.models import FINISHED_STATUSES, RequestType, Ticket, TicketEvent, TicketStatus, TicketType
from app.settings_store import (
    PROBLEM_REVIEW_DAYS, REQUIRED_BY_LEAD_DAYS, SLA_AT_RISK_PERCENT, SR_FIRST_RESPONSE_MINUTES, SR_FULFILMENT_DAYS, count_setting, get_int_setting,
    sla_key,
)
from app.time_zones import default_zone, end_of_day_for_email, end_of_day_utc, valid_zone, zone_for_email
from app.ticket_types import pauses_sla_for, scheduled_date
from app.ticket_service import EVENT_PRIORITY_CHANGED, EVENT_REVIEW_DATE_CHANGED, EVENT_SLA_START_CHANGED, record_event


class Level(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Priority(str, Enum):
    P1 = "p1"
    P2 = "p2"
    P3 = "p3"
    P4 = "p4"


IMPACT_LABELS = {
    Level.LOW: "One person",
    Level.MEDIUM: "Several people (a team)",
    Level.HIGH: "Many people (a department or more)",
}
URGENCY_LABELS = {
    Level.LOW: "Can wait, or there is a workaround",
    Level.MEDIUM: "Work is slowed",
    Level.HIGH: "Cannot work at all, or a deadline is at stake",
}

# The short names the Triage box shows beside the full wording (#442); the full wording stays in the selects.
IMPACT_SHORT = {Level.LOW: "Low", Level.MEDIUM: "Medium", Level.HIGH: "High"}
URGENCY_SHORT = {Level.LOW: "Low", Level.MEDIUM: "Medium", Level.HIGH: "High"}


def impact_options() -> list[tuple[str, str]]:
    """(value, label) pairs for an impact select."""
    return [(level.value, label) for level, label in IMPACT_LABELS.items()]


def urgency_options() -> list[tuple[str, str]]:
    return [(level.value, label) for level, label in URGENCY_LABELS.items()]


def impact_names() -> dict[str, tuple[str, str]]:
    """value -> (short name, full wording) for showing an impact."""
    return {level.value: (IMPACT_SHORT[level], label) for level, label in IMPACT_LABELS.items()}


def urgency_names() -> dict[str, tuple[str, str]]:
    return {level.value: (URGENCY_SHORT[level], label) for level, label in URGENCY_LABELS.items()}


_SCORE = {Level.LOW: 1, Level.MEDIUM: 2, Level.HIGH: 3}


def priority_for(impact: Level, urgency: Level) -> Priority:
    """High/high is P1; low/low is P4. The usual ITIL grid:
    HH P1; HM, MH P2; HL, MM, LH P3; ML, LM, LL P4."""
    score = _SCORE[impact] + _SCORE[urgency]
    if score >= 6:
        return Priority.P1
    if score == 5:
        return Priority.P2
    if score == 4:
        return Priority.P3
    return Priority.P4


def target_minutes(session: Session, priority: Priority, which: str) -> Optional[int]:
    """The target for a priority, or None when the setting is blank (not tracked)."""
    return get_int_setting(session, sla_key(priority.value, which))


def targets_for(session: Session, ticket: Ticket) -> tuple[Optional[int], Optional[int]]:
    """(first response minutes, resolution minutes) for a ticket by its type, each None when not tracked. The one place
    the source of the targets is decided (#420); `recalculate_deadlines` is its only caller.

    - Incident: from the priority (None without one).
    - Problem: the first response from the priority; no resolution target (None), its Next review date is the deadline
      (`recalculate_deadlines`).
    - Major incident: from P1, whatever the priority column says.
    - Service request: first response from its kind of request, else the `sr_first_response_minutes` setting; resolution
      from the kind's fulfilment days, else the `sr_fulfilment_days` setting (a ticket with no kind of request is an
      "Other request" and uses the settings). The priority plays no part. A Due date replaces this resolution target
      (`recalculate_deadlines`); it is what applies once a reopen has restarted the target."""
    if ticket.type == TicketType.SERVICE_REQUEST:
        if ticket.triaged_at is None:
            return None, None  # worked out when it is triaged (a Due date, which does not need triage, still applies)
        kind = session.get(RequestType, ticket.request_type_id) if ticket.request_type_id is not None else None
        first = kind.first_response_minutes if kind is not None and kind.first_response_minutes else None
        if first is None:
            first = get_int_setting(session, SR_FIRST_RESPONSE_MINUTES)
        days = kind.fulfilment_days if kind is not None and kind.fulfilment_days else None
        if days is None:
            days = get_int_setting(session, SR_FULFILMENT_DAYS)
        return first or None, days * 1440 if days else None
    if ticket.type == TicketType.MAJOR_INCIDENT:
        priority = Priority.P1 if ticket.triaged_at is not None else None
    else:
        priority = Priority(ticket.priority) if ticket.priority else None
    if priority is None:
        return None, None
    resolution = None if ticket.type == TicketType.PROBLEM else target_minutes(session, priority, "resolution")
    return target_minutes(session, priority, "first_response"), resolution


def has_sla(ticket: Ticket) -> bool:
    """Whether a ticket can have an SLA at all: a service request always can (its targets do not need a priority), and so
    can a major incident (always P1); any other type needs a priority."""
    return bool(ticket.priority) or ticket.type in (TicketType.SERVICE_REQUEST, TicketType.MAJOR_INCIDENT) or review_is_target(ticket)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


SLA_START_SQL = func.coalesce(Ticket.sla_starts_at, Ticket.created_at)  # sla_start(ticket), for queries


def due_date_is_target(ticket: Ticket) -> bool:
    """Whether the Due date is the ticket's resolution target: it has one and has not been reopened since (a reopen
    restarts the target from the priority instead). Only a service request has a Due date (#372): any other type is
    measured by its priority whatever is stored. The one place that decides it; SQL uses `DUE_DATE_IS_TARGET_SQL`."""
    return ticket.type == TicketType.SERVICE_REQUEST and ticket.due_on is not None and ticket.resolution_restarted_at is None


DUE_DATE_IS_TARGET_SQL = and_(
    Ticket.type == TicketType.SERVICE_REQUEST, Ticket.due_on.is_not(None), Ticket.resolution_restarted_at.is_(None),
)


def review_is_target(ticket: Ticket) -> bool:
    """Whether the ticket's Next review date is its resolution deadline (#424): a problem that has one. The one place that
    decides it; SQL uses `REVIEW_IS_TARGET_SQL`."""
    return ticket.type == TicketType.PROBLEM and ticket.next_review_on is not None


REVIEW_IS_TARGET_SQL = and_(Ticket.type == TicketType.PROBLEM, Ticket.next_review_on.is_not(None))

REVIEW_LEAD_DAYS = 1  # a review chip turns amber from this many days before the date (the Due date's lead days are settings; this is one fixed day)


def review_today(session: Session, now: Optional[datetime] = None) -> date:
    """Today's date in the default time zone, where a problem's review days end."""
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(default_zone(session))).date()


def default_review_date(session: Session, now: Optional[datetime] = None) -> date:
    """Today plus the `problem_review_days` setting: the Next review a problem starts with, and what Record a review offers."""
    return review_today(session, now) + timedelta(days=count_setting(session, PROBLEM_REVIEW_DAYS))


def target_day(ticket: Ticket) -> Optional[date]:
    """The calendar day a dated target falls on: a service request's Due date, or a problem's Next review date; None for a
    ticket measured by a time window."""
    if due_date_is_target(ticket):
        return ticket.due_on
    if review_is_target(ticket):
        return ticket.next_review_on
    return None


def resolution_start(ticket: Ticket) -> datetime:
    """When the resolution clock runs from: the latest reopen, else the start of the SLA clock."""
    return _aware(ticket.resolution_restarted_at) if ticket.resolution_restarted_at is not None else sla_start(ticket)


def resolution_paused_seconds(ticket: Ticket) -> int:
    """The time spent paused that counts against the resolution target: only what came after the latest reopen."""
    if ticket.resolution_restarted_at is None:
        return ticket.sla_paused_seconds
    return max(0, ticket.sla_paused_seconds - ticket.resolution_restart_paused_seconds)


def sla_start(ticket: Ticket) -> datetime:
    """When the ticket's SLA clock starts: `sla_starts_at` when one was set (a scheduled change starts its clock at
    the start time), else created_at. The one place the clock's start is read; SQL uses the same coalesce."""
    return _aware(ticket.sla_starts_at or ticket.created_at)


class SlaStartError(ValueError):
    """A reason the clock cannot start at that moment, worded for the person."""


def start_clock_at(session: Session, ticket: Ticket, moment: datetime, actor_email: Optional[str]) -> None:
    """Starts the ticket's SLA clock at `moment` instead of when it was raised, works both deadlines out again from
    it and records a ticket event (from and to). A moment before created_at, or after the ticket was resolved or closed, is refused with SlaStartError.
    Nothing commits. Used by scheduled mailbox changes; no form sets it yet."""
    moment = _aware(moment)
    if moment < _aware(ticket.created_at):
        raise SlaStartError("The SLA cannot start before the ticket was created.")
    finished_at = ticket.resolved_at or ticket.closed_at
    if finished_at is not None and moment > _aware(finished_at):
        raise SlaStartError("The SLA cannot start after the ticket was resolved.")
    previous = sla_start(ticket)
    ticket.sla_starts_at = moment
    recalculate_deadlines(session, ticket)
    session.add(ticket)
    record_event(session, ticket, EVENT_SLA_START_CHANGED, actor_email, f"{previous:%Y-%m-%d %H:%M} UTC", f"{moment:%Y-%m-%d %H:%M} UTC")


def recalculate_deadlines(session: Session, ticket: Ticket) -> None:
    """Sets both deadlines from sla_start(ticket), the targets `targets_for` gives for the ticket's type and the time
    already spent paused. An incident or problem with no priority has none, and neither has a backdated ticket.
    A Due date replaces the resolution target (app/required_by.py): it is the end of that day in
    the requester's time zone, so time spent paused does not move it. A problem's Next review date is its deadline the
    same way, the end of that day in the default time zone (#424)."""
    if ticket.is_backdated:
        ticket.first_response_due_at = ticket.resolution_due_at = None
        return
    first, resolution = targets_for(session, ticket)
    dated = due_date_is_target(ticket)
    base = sla_start(ticket) + timedelta(seconds=ticket.sla_paused_seconds)
    ticket.first_response_due_at = base + timedelta(minutes=first) if first else None
    if dated:
        ticket.resolution_due_at = end_of_day_for_email(session, ticket.due_on, ticket.requester_email)
    elif review_is_target(ticket):
        # A problem: the end of its Next review day in the default zone; a pause does not move it.
        ticket.resolution_due_at = end_of_day_utc(ticket.next_review_on, default_zone(session))
    else:
        # From the latest reopen when there was one, counting only the pause since.
        resolution_base = resolution_start(ticket) + timedelta(seconds=resolution_paused_seconds(ticket))
        ticket.resolution_due_at = resolution_base + timedelta(minutes=resolution) if resolution else None


def apply_impact_urgency(session: Session, ticket: Ticket, impact: Level, urgency: Level) -> bool:
    """Sets impact, urgency and the priority they give, and works the deadlines out again.
    The one place that derivation lives; returns whether anything changed. Records no
    event: triage carries the first priority on its own event."""
    priority = priority_for(impact, urgency)
    if (ticket.impact, ticket.urgency, ticket.priority) == (impact.value, urgency.value, priority.value):
        return False
    ticket.impact, ticket.urgency, ticket.priority = impact.value, urgency.value, priority.value
    recalculate_deadlines(session, ticket)
    return True


class PriorityLocked(ValueError):
    """The ticket's priority cannot be chosen, worded for the person."""


MAJOR_INCIDENT_LOCKED = "A major incident is always P1"


def make_major_incident_p1(session: Session, ticket: Ticket, actor_email: Optional[str]) -> bool:
    """A major incident is always P1 (#420): sets High impact and High urgency (so P1) and works the deadlines out again.
    An event records the change as for any priority change, unless the ticket is not triaged yet: triage carries its first
    priority on the triaged event. Returns whether anything changed. Nothing commits."""
    previous = describe_priority(ticket)
    if not apply_impact_urgency(session, ticket, Level.HIGH, Level.HIGH):
        return False
    session.add(ticket)
    if ticket.triaged_at is not None:
        record_event(session, ticket, EVENT_PRIORITY_CHANGED, actor_email, previous, describe_priority(ticket), detail="a major incident is always P1")
    return True


def clear_priority(session: Session, ticket: Ticket, actor_email: Optional[str]) -> bool:
    """A service request has no impact, urgency or priority (#423): clears them and works the deadlines out again (a
    service request's come from its kind of request). An event records the old priority, unless the ticket is not triaged yet
    (triage carries its own). Returns whether anything was set. Nothing commits."""
    if ticket.priority is None and ticket.impact is None and ticket.urgency is None:
        return False
    previous = describe_priority(ticket)
    ticket.impact = ticket.urgency = ticket.priority = None
    recalculate_deadlines(session, ticket)
    session.add(ticket)
    if ticket.triaged_at is not None:
        record_event(session, ticket, EVENT_PRIORITY_CHANGED, actor_email, previous, None, detail="a service request has no priority")
    return True


def set_impact_urgency(
    session: Session, ticket: Ticket, impact: Level, urgency: Level, actor_email: Optional[str], reason: Optional[str] = None
) -> bool:
    """Records impact and urgency, derives the priority and restarts the deadlines
    from the targets. Returns whether anything changed; an event records the old and
    new priority when it did, and the reason the agent gave (the ticket page asks for one).
    A major incident's priority is not chosen: PriorityLocked."""
    if ticket.type == TicketType.MAJOR_INCIDENT:
        raise PriorityLocked(MAJOR_INCIDENT_LOCKED)
    previous = describe_priority(ticket)
    if not apply_impact_urgency(session, ticket, impact, urgency):
        return False
    session.add(ticket)
    record_event(session, ticket, EVENT_PRIORITY_CHANGED, actor_email, previous, describe_priority(ticket), detail=reason or None)
    return True


def describe_priority(ticket: Ticket) -> Optional[str]:
    if not ticket.priority:
        return None
    return f"{ticket.priority.upper()} ({ticket.impact} impact, {ticket.urgency} urgency)"


def on_status_change(
    session: Session, ticket: Ticket, previous: TicketStatus, new: TicketStatus, now: datetime,
    resolved_at_before: Optional[datetime] = None,
) -> None:
    """Called by `set_status` on every change. Awaiting user stops the clock, and so does Scheduled on an incident, major
    incident or problem (`ticket_types.pauses_sla`); leaving it starts the clock again and pushes the deadlines out by the
    time spent waiting. A Due date never moves: the ticket is shown as paused, the date stays. Leaving Scheduled clears the
    Scheduled-for date and its reason.
    Resolving or closing an open ticket that no agent has emailed counts as its first response, whoever or whatever did it
    (an agent, the mailbox-change job, auto-resolve, bulk resolve). Reopening a finished ticket restarts the resolution
    target from now, keeping the first resolution on record; `resolved_at_before` is the resolution time `set_status` has
    just cleared."""
    if new in FINISHED_STATUSES and ticket.first_responded_at is None:
        ticket.first_responded_at = now
    if previous in FINISHED_STATUSES and new not in FINISHED_STATUSES:
        _restart_resolution(session, ticket, now, resolved_at_before)
    if previous == TicketStatus.SCHEDULED and new != TicketStatus.SCHEDULED:
        ticket.scheduled_for = ticket.scheduled_reason = None
    if pauses_sla_for(session, ticket, new):
        if ticket.sla_paused_at is None:
            ticket.sla_paused_at = now
    elif ticket.sla_paused_at is not None:
        _end_pause(session, ticket, now)


def sync_approval_pause(session: Session, ticket: Ticket, now: Optional[datetime] = None) -> None:
    """Makes the clock match the pending approval's switch (#421). Called by `approvals.start_approvals` once the round
    exists: the ticket entered Awaiting approval before the approval row did, so that status change used the group's
    switch, which the round has just copied. Nothing changes when they agree (the usual case)."""
    if ticket.status != TicketStatus.AWAITING_APPROVAL:
        return
    now = now or datetime.now(timezone.utc)
    if pauses_sla_for(session, ticket, ticket.status):
        if ticket.sla_paused_at is None:
            ticket.sla_paused_at = now
    elif ticket.sla_paused_at is not None:
        _end_pause(session, ticket, now)
    session.add(ticket)


def _end_pause(session: Session, ticket: Ticket, now: datetime) -> None:
    """The clock runs again: what was waited is added to the time paused and the deadlines move out by it."""
    waited = max(0, int((now - _aware(ticket.sla_paused_at)).total_seconds()))
    ticket.sla_paused_seconds += waited
    ticket.sla_paused_at = None
    recalculate_deadlines(session, ticket)


def follow_type_change(session: Session, ticket: Ticket, now: Optional[datetime] = None) -> None:
    """The ticket's type has just changed: a Scheduled ticket's pause follows the new type's rule (a service request's
    Scheduled does not pause; the others' does). Called by `triage.change_type` after the dates have been moved. A pause
    that starts here counts from when the ticket went into its status (its latest status event), not from the retype, so the
    time already spent Scheduled is not counted against the new type's target."""
    now = now or datetime.now(timezone.utc)
    should_pause = pauses_sla_for(session, ticket, ticket.status)
    if should_pause and ticket.sla_paused_at is None:
        entered = session.exec(
            sa_select(func.max(TicketEvent.created_at)).where(
                TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == "status_changed", TicketEvent.to_value == ticket.status.value,
            )
        ).scalar() if ticket.id is not None else None
        ticket.sla_paused_at = min(_aware(entered), now) if entered is not None else now
    elif not should_pause and ticket.sla_paused_at is not None:
        _end_pause(session, ticket, now)


def _restart_resolution(session: Session, ticket: Ticket, now: datetime, resolved_at_before: Optional[datetime]) -> None:
    """A reopen: the resolution target runs again from `now` (each reopen restarts it). On the first reopen the first
    resolution is kept, with the deadline it was judged against."""
    if ticket.first_resolved_at is None:
        ticket.first_resolved_at = resolved_at_before or now
        ticket.first_resolution_due_at = ticket.resolution_due_at
        ticket.first_resolution_paused_seconds = ticket.sla_paused_seconds
    ticket.resolution_restarted_at = now
    ticket.resolution_restart_paused_seconds = ticket.sla_paused_seconds
    if ticket.type == TicketType.PROBLEM and (ticket.next_review_on is None or ticket.next_review_on <= review_today(session, now)):
        # A reopened problem needs a review date to be measured by; the old one is spent (or it never had one).
        before, ticket.next_review_on = ticket.next_review_on, default_review_date(session, now)
        record_event(
            session, ticket, EVENT_REVIEW_DATE_CHANGED, "system", before.isoformat() if before else None,
            ticket.next_review_on.isoformat(), detail="the problem was reopened",
        )
    recalculate_deadlines(session, ticket)


def restart_note(ticket: Ticket) -> Optional[str]:
    """"restarted when reopened on 27 Nov 2026" for a ticket whose resolution target a reopen restarted (UTC date)."""
    if ticket.resolution_restarted_at is None:
        return None
    return f"restarted when reopened on {_aware(ticket.resolution_restarted_at):%d %b %Y}"


def note_first_response(ticket: Ticket, now: datetime) -> None:
    """The first email an agent sends the requester meets the first-response target."""
    if ticket.first_responded_at is None:
        ticket.first_responded_at = now


# ---- What to show -----------------------------------------------------------------


@dataclass
class SlaView:
    state: str  # none | parts | paused | met | breached | ok | at_risk
    text: str
    due: Optional[datetime] = None
    which: Optional[str] = None  # first response | resolution | required by | due
    today: Optional[date] = None  # the requester's date, set with due_today
    due_today: bool = False  # a dated target on its Due day, where the requester is (still amber, worded "Due today")


def _span(delta: timedelta) -> str:
    minutes = int(abs(delta).total_seconds() // 60)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def dated_target_open(ticket: Ticket) -> bool:
    """A Due date target that is still being measured (not finished), the case `dated_rule` colours by days."""
    return due_date_is_target(ticket) and ticket.status not in FINISHED_STATUSES


def _date_which(ticket: Ticket) -> Optional[str]:
    """What the resolution deadline is called: the requester's date where there is one, else the Due date; a problem's is
    its review."""
    if review_is_target(ticket):
        return "review"
    if not due_date_is_target(ticket):
        return None
    return "required by" if ticket.required_by is not None else "due"


def _date_label(ticket: Ticket) -> str:
    return (
        f"required by {ticket.required_by.isoformat()}" if ticket.required_by is not None
        else f"due {ticket.due_on.isoformat()}"
    )


# (lead days, requester's time zone) for a ticket whose Due date is its target: what `dated_rule` builds.
DatedRule = Callable[[Ticket], "tuple[int, str]"]


def dated_rule(session: Session) -> DatedRule:
    """The urgency rule of a dated target (#422): amber from the start of the day `lead days` before the Due date, in the
    requester's time zone (a problem's Next review date: one day before, in the default time zone). The lead days are the one the queue sort uses (`_clock_terms`): the request type's
    `queue_lead_days`, else the REQUIRED_BY_LEAD_DAYS setting. Looks each request type and requester up once."""
    default = count_setting(session, REQUIRED_BY_LEAD_DAYS)
    leads: dict[int, Optional[int]] = {}
    zones: dict[str, str] = {}
    review_zone = default_zone(session)

    def rule(ticket: Ticket) -> "tuple[int, str]":
        if review_is_target(ticket):  # a problem's review: one lead day, the default time zone (#424)
            return REVIEW_LEAD_DAYS, review_zone
        type_id = ticket.request_type_id
        if type_id is not None and type_id not in leads:
            request_type = session.get(RequestType, type_id)
            leads[type_id] = request_type.queue_lead_days if request_type is not None else None
        lead = leads.get(type_id) if type_id is not None else None
        email = ticket.requester_email.strip().lower()
        if email not in zones:
            zones[email] = zone_for_email(session, email)
        return (default if lead is None else lead), zones[email]

    return rule


def _dated_position(ticket: Ticket, now: datetime, rule: DatedRule) -> "tuple[bool, bool, date]":
    """(amber, due today, the requester's date) of a dated target that has not been missed: amber from the start of the day `lead days` before
    the Due date, and "due today" on the Due day itself, both by the date where the requester is."""
    lead, zone = rule(ticket)
    today = now.astimezone(ZoneInfo(valid_zone(zone) or "UTC")).date()
    day = target_day(ticket)
    return today >= day - timedelta(days=lead), today == day, today


MEASURED_ON_PARTS = "Measured on its sub-tickets"  # what a ticket with sub-tickets says in place of a countdown (#405)


ON_ITS_PARTS = "On its sub-tickets"  # the Service level box's chip: its column is narrow, so the full wording is the hover


def sla_view(
    ticket: Ticket, now: datetime, at_risk_percent: int, dated: Optional[DatedRule] = None, has_parts: bool = False,
) -> SlaView:
    """The SLA position of a ticket, for display. The next deadline is the first
    response until an agent has emailed, then the resolution. A Due date that is the target goes amber by days
    (`dated`, from `dated_rule`) instead of by percent of the window; without `dated` the percent rule applies.
    `has_parts`: the ticket has sub-tickets, so nothing of its own counts down."""
    if has_parts and not ticket.is_backdated:
        return SlaView("parts", MEASURED_ON_PARTS)
    if not (has_sla(ticket) or ticket.due_on is not None) or ticket.is_backdated:
        return SlaView("none", "")
    if ticket.status in FINISHED_STATUSES:
        due = ticket.resolution_due_at
        if ticket.type == TicketType.PROBLEM:  # measured by review dates, not on time or late (#424)
            return SlaView("met", "resolved") if ticket.resolved_at is not None else SlaView("none", "")
        if due is None or ticket.resolved_at is None:
            return SlaView("none", "")
        late = _aware(ticket.resolved_at) > due
        text = "resolved late" if late else "resolved in time"
        if due_date_is_target(ticket):
            text += f" ({_date_label(ticket)})"
        return SlaView("breached" if late else "met", text, due, _date_which(ticket))
    if ticket.sla_paused_at is not None:  # the wait is shown, but a Due date does not move for it
        awaiting_user = ticket.status not in (TicketStatus.SCHEDULED, TicketStatus.AWAITING_APPROVAL)
        return SlaView("paused", "paused (awaiting user)" if awaiting_user else f"paused ({paused_text(ticket)})")
    if ticket.first_responded_at is None and ticket.first_response_due_at is not None:
        due, which = ticket.first_response_due_at, "first response"
    elif ticket.resolution_due_at is not None:
        due, which = ticket.resolution_due_at, _date_which(ticket) or "resolution"
    else:
        return SlaView("none", "")
    if which == "review":
        return _review_view(ticket, due, now, dated)
    # "required by 2026-10-30" names the date the requester gave, "due 2026-10-29" the Due date; the others name the target.
    label = f"{_date_label(ticket)}," if which in ("required by", "due") else which
    remaining = _aware(due) - now
    if remaining.total_seconds() < 0:
        return SlaView("breached", f"{label.rstrip(',')} overdue {_span(remaining)}", due, which)
    if which == "first response":
        window = _aware(due) - sla_start(ticket) - timedelta(seconds=ticket.sla_paused_seconds)
    elif which in ("required by", "due"):
        window = _aware(due) - sla_start(ticket)
    else:
        window = _aware(due) - resolution_start(ticket) - timedelta(seconds=resolution_paused_seconds(ticket))
    if dated is not None and which in ("required by", "due"):
        amber, today, local_today = _dated_position(ticket, now, dated)
        return SlaView("at_risk" if amber else "ok", f"{label} due in {_span(remaining)}", due, which, due_today=today, today=local_today)
    if window.total_seconds() > 0 and remaining <= window * at_risk_percent / 100:
        return SlaView("at_risk", f"{label} due in {_span(remaining)}", due, which)
    return SlaView("ok", f"{label} due in {_span(remaining)}", due, which)


def review_text(days: int) -> str:
    """A problem's Next review in words, from the days left (negative: overdue): "Review in 3d", "Review due today",
    "Review overdue 2d". The one place the wording lives (#424)."""
    if days < 0:
        return f"Review overdue {-days}d"
    return "Review due today" if days == 0 else f"Review in {days}d"


def _review_view(ticket: Ticket, due: datetime, now: datetime, dated: Optional[DatedRule]) -> SlaView:
    """The position of a problem's Next review: amber from one day before (`dated_rule`'s lead), red once its day has ended.
    Days are counted by the date in the default time zone, where the deadline is."""
    rule = dated or (lambda _ticket: (REVIEW_LEAD_DAYS, "UTC"))
    amber, today_is_the_day, local_today = _dated_position(ticket, now, rule)
    days = (ticket.next_review_on - local_today).days
    if _aware(due) < now:
        return SlaView("breached", review_text(min(days, -1)), due, "review", local_today)
    return SlaView("at_risk" if amber else "ok", review_text(max(days, 0)), due, "review", local_today, today_is_the_day)


@dataclass
class QueueSla:
    tone: str  # the chip tone: gray | blue | amber | red | green
    text: str  # in words, so colour is never the only signal
    title: str = ""  # the longer wording for a hover (dated targets, whose text is short); empty when the text says it all


def queue_sla(ticket: Ticket, view: SlaView, now: datetime) -> QueueSla:
    """The "Time to breach" cell of the agent queue: the one place its wording lives. `view` is
    sla_view(ticket, ...) for the same moment."""
    if ticket.is_backdated:
        return QueueSla("gray", "No SLA · backdated")
    if view.state == "parts":
        return QueueSla("gray", MEASURED_ON_PARTS)
    if view.state == "none":
        return QueueSla("gray", "No SLA until triaged" if ticket.triaged_at is None else "No SLA")
    if view.state == "paused":
        return QueueSla("blue", f"Paused · {paused_text(ticket)}")
    if ticket.status in FINISHED_STATUSES:
        if ticket.type == TicketType.PROBLEM:
            return QueueSla("green", "Resolved")
        return QueueSla("red", "Missed · resolved late") if view.state == "breached" else QueueSla("green", "Met · resolved in time")
    remaining = _aware(view.due) - now
    if view.which == "review":  # a problem: its review date, never a time window
        tone = "red" if view.state == "breached" else ("amber" if view.state == "at_risk" else "green")
        return QueueSla(tone, view.text, f"Next review {ticket.next_review_on.isoformat()}")
    if view.state == "breached":
        return QueueSla("red", f"Breached {_span(remaining)} ago")
    dated = view.which in ("required by", "due")
    if dated:  # a dated target says only its date; the full wording is the hover (and the Service level box)
        due = ticket.due_on
        year = " %Y" if due.year != (view.today or now.date()).year else ""
        short = "Due today" if view.due_today else f"Due {due.strftime('%a')} {due.day} {due.strftime('%b')}{due.strftime(year) if year else ''}"
        full = f"Due {due.isoformat()}" + (f", required by {ticket.required_by.isoformat()}" if ticket.required_by is not None else "")
        return QueueSla("amber" if view.state == "at_risk" else "green", short, f"{full}, {_span(remaining)} left")
    words = f"{_span(remaining)} to first response" if view.which == "first response" else f"{_span(remaining)} left"
    return QueueSla("amber" if view.state == "at_risk" else "green", words)


def header_sla(ticket: Ticket, view: SlaView, now: datetime) -> QueueSla:
    """The SLA chip in the ticket page's header (#254): the queue's wording, with a breach saying which clock it is, so the
    chip reads "Resolution breached 1h 20m ago" rather than only "Breached 1h 20m ago". Everything else is `queue_sla`."""
    chip = queue_sla(ticket, view, now)
    if view.state == "breached" and chip.text.startswith("Breached") and ticket.status not in FINISHED_STATUSES:
        which = {"first response": "First response", "resolution": "Resolution", "required by": "Required by date",
                 "due": "Due date"}.get(view.which or "", "Resolution")
        return QueueSla(chip.tone, f"{which} {chip.text[0].lower()}{chip.text[1:]}")
    return chip


@dataclass
class SlaRow:
    label: str
    tone: str  # gray | blue | amber | red | green
    text: str  # in words, as queue_sla's are
    due: Optional[datetime] = None  # the target's deadline, shown as the row's second line (none while the clock is stopped)
    title: str = ""  # the longer wording for a hover (a stopped clock says only "Paused"; the reason is the Status row)


def paused_text(ticket: Ticket) -> str:
    """Why the clock is stopped, in words: "scheduled for 5 Dec 2026", "awaiting approval" or "waiting on requester"."""
    if ticket.status == TicketStatus.SCHEDULED:
        day = scheduled_date(ticket)
        return f"scheduled for {day:%d %b %Y}" if day is not None else "scheduled"
    if ticket.status == TicketStatus.AWAITING_APPROVAL:
        return "awaiting approval"
    return "waiting on requester"


def _clock_row(label: str, due: Optional[datetime], done_at: Optional[datetime], ticket: Ticket, now: datetime,
               at_risk_percent: int, paused_seconds: int = 0, minus_pause: bool = False,
               start: Optional[datetime] = None, dated_position: Optional["tuple[bool, bool, date]"] = None) -> Optional[SlaRow]:
    """One target of the Service level card: met or missed once done_at is set, else time left or overrun. For the
    resolution target the time the clock was stopped (which also moved the deadline) is not counted as time taken. `start`
    is when the target runs from (the SLA start unless a reopen restarted the resolution). `dated_position` is
    `_dated_position` for a Due date target: amber by days, and "Due today" on the day."""
    if due is None:
        return None
    due = _aware(due)
    start = start or sla_start(ticket)
    if done_at is not None:
        spent = _aware(done_at) - start - (timedelta(seconds=paused_seconds) if minus_pause else timedelta(0))
        taken = _span(max(timedelta(0), spent))
        return SlaRow(label, "red", f"Missed · {taken}", due) if _aware(done_at) > due else SlaRow(label, "green", f"Met · {taken}", due)
    if ticket.sla_paused_at is not None:  # a stopped clock's deadline moves when it restarts, so none is shown
        return SlaRow(label, "blue", "Paused", title=f"Paused · {paused_text(ticket)}")
    remaining = due - now
    if remaining.total_seconds() < 0:
        return SlaRow(label, "red", f"Breached {_span(remaining)} ago", due)
    if dated_position is not None:
        amber, today, _ = dated_position
        return SlaRow(label, "amber" if amber else "green", "Due today" if today else f"{_span(remaining)} left", due)
    window = due - start - timedelta(seconds=paused_seconds)
    at_risk = window.total_seconds() > 0 and remaining <= window * at_risk_percent / 100
    return SlaRow(label, "amber" if at_risk else "green", f"{_span(remaining)} left", due)


def _review_row(ticket: Ticket, now: datetime, dated: Optional[DatedRule]) -> Optional[SlaRow]:
    """A problem's Next review in the Service level card, in place of a resolution row: nothing once it is resolved or closed,
    "Paused" while the clock is stopped (the date stays), else the chip's wording and tone."""
    if ticket.status in FINISHED_STATUSES or ticket.resolution_due_at is None:
        return None
    if ticket.sla_paused_at is not None:
        return SlaRow("Next review", "blue", "Paused", title=f"Paused · {paused_text(ticket)}")
    view = _review_view(ticket, ticket.resolution_due_at, now, dated)
    return SlaRow("Next review", {"breached": "red", "at_risk": "amber"}.get(view.state, "green"), view.text)


def sla_rows(
    ticket: Ticket, now: datetime, at_risk_percent: int, dated: Optional[DatedRule] = None, has_parts: bool = False,
) -> list[SlaRow]:
    """The first response and resolution rows of the ticket page's Service level card, in the same words as the
    queue. Empty when the ticket has no clock (untriaged, or backdated: those are out of SLA figures). With sub-tickets (`has_parts`) there is no countdown: the
    first response only once it is met or missed, and a line saying the parts are measured."""
    if has_parts and not ticket.is_backdated:
        answered = ticket.first_responded_at
        first = None if answered is None else _clock_row(
            "First response", ticket.first_response_due_at, answered, ticket, now, at_risk_percent, ticket.sla_paused_seconds,
        )
        label = "Review" if ticket.type == TicketType.PROBLEM else "Resolution"  # a problem has no resolution target
        return ([first] if first is not None else []) + [SlaRow(label, "gray", ON_ITS_PARTS, title=MEASURED_ON_PARTS)]
    if ticket.is_backdated or not (has_sla(ticket) or due_date_is_target(ticket)):
        return []
    has_due_date = due_date_is_target(ticket)
    unanswered = ticket.status in FINISHED_STATUSES and ticket.first_responded_at is None  # nothing left to measure
    resolution = _clock_row(
        "Resolution", ticket.resolution_due_at,
        (ticket.resolved_at or ticket.closed_at) if ticket.status in FINISHED_STATUSES else None,
        ticket, now, at_risk_percent, 0 if has_due_date else resolution_paused_seconds(ticket), minus_pause=not has_due_date,
        start=resolution_start(ticket),
        dated_position=(
            _dated_position(ticket, now, dated)
            if dated is not None and dated_target_open(ticket) and ticket.sla_paused_at is None
            and ticket.resolution_due_at is not None and _aware(ticket.resolution_due_at) > now else None
        ),
    )
    if review_is_target(ticket):
        resolution = _review_row(ticket, now, dated)
    elif resolution is not None and (note := restart_note(ticket)):
        resolution.text += f" · {note}"
    rows = [
        None if unanswered else _clock_row("First response", ticket.first_response_due_at, ticket.first_responded_at, ticket,
                                           now, at_risk_percent, ticket.sla_paused_seconds),
        resolution,
    ]
    return [r for r in rows if r is not None]


def at_risk_percent(session: Session) -> int:
    value = get_int_setting(session, SLA_AT_RISK_PERCENT)
    return value if value is not None and 0 < value < 100 else 25


def breach_order(default_lead_days: int, descending: bool = False):
    """The "Time to breach" sort: every ticket with a running clock first, soonest breach first (a breached ticket's
    deadline is in the past, so the most overdue comes first), untriaged ones included and not pinned; then the tickets
    with no running clock (paused, no target, has sub-tickets, backdated, finished). Same clock as `queue_order` and the SLA chip.
    `descending` (the header sort's second click) puts the furthest deadline first among the running ones."""
    _paused, next_due, finished = _clock_terms(default_lead_days)
    running = and_(next_due.is_not(None), ~finished, Ticket.is_backdated.is_(False))
    return [
        case((running, 0), else_=1),
        (case((running, next_due)).desc() if descending else case((running, next_due)).asc()).nulls_last(),
        Ticket.priority.asc().nulls_last(),
        Ticket.updated_at.desc(),
        Ticket.id.desc(),
    ]


def queue_order(default_lead_days: int):
    """The agents' queue: untriaged tickets pinned to the top (oldest first), then
    running clocks by time to breach, then paused clocks, then tickets without a
    target, then finished tickets; priority breaks ties, then the latest update.
    A ticket with a Due date counts as due some days before the end of that day, so work that takes
    time rises early: its request type's queue lead time (RequestType.queue_lead_days) or, when
    that is blank, `default_lead_days` (the REQUIRED_BY_LEAD_DAYS setting)."""
    paused, next_due, finished = _clock_terms(default_lead_days)
    group = case(
        (Ticket.triaged_at.is_(None), 0),
        (finished, 4),
        (paused, 2),
        (next_due.is_(None), 3),
        else_=1,
    )
    return [
        group,
        case((Ticket.triaged_at.is_(None), SLA_START_SQL)),
        next_due.asc().nulls_last(),
        Ticket.priority.asc().nulls_last(),
        Ticket.updated_at.desc(),
        Ticket.id.desc(),  # a total order, so pages never repeat or skip a ticket
    ]


def finished_order():
    """ORDER BY terms that put finished tickets after the rest, the most recently finished first (the later of
    `closed_at` and `resolved_at`; GREATEST ignores a NULL). Put them before `queue_order` on the queue's Previous side
    and in a search, which lists active matches first. Active tickets tie on the second term, so the terms after these
    keep their order; `queue_order` ends on `Ticket.id`, which makes the whole order total."""
    finished = Ticket.status.in_(FINISHED_STATUSES)
    return [
        case((finished, 1), else_=0),
        case((finished, func.greatest(Ticket.closed_at, Ticket.resolved_at))).desc().nulls_last(),
    ]


def _clock_terms(default_lead_days: int):
    """(paused, next_due, finished): the SQL terms for a ticket's running clock, shared by both queue sorts so they
    agree with each other and with the SLA chip (`sla_view`). `next_due` is the first response until an agent has
    emailed, then the resolution, with a Due date counting as due some days early (see `queue_order`). A ticket with
    sub-tickets has no `next_due` (#405)."""
    from app.splitting import has_parts_sql  # here because app.splitting builds on this module

    type_lead = sa_select(RequestType.queue_lead_days).where(RequestType.id == Ticket.request_type_id).scalar_subquery()
    lead_days = func.coalesce(type_lead, default_lead_days)
    resolution_due = case(
        (DUE_DATE_IS_TARGET_SQL, Ticket.resolution_due_at - lead_days * timedelta(days=1)),
        (REVIEW_IS_TARGET_SQL, Ticket.resolution_due_at - REVIEW_LEAD_DAYS * timedelta(days=1)),  # amber (and so due) a day early
        else_=Ticket.resolution_due_at,
    )
    paused = Ticket.sla_paused_at.is_not(None)  # a Due date does not move, but the ticket still sorts as paused
    next_due = case(
        (paused, null()),
        (has_parts_sql(), null()),
        (
            and_(
                Ticket.first_responded_at.is_(None),
                or_(Ticket.first_response_due_at.is_not(None), Ticket.due_on.is_(None)),
            ),
            Ticket.first_response_due_at,
        ),
        else_=resolution_due,
    )
    return paused, next_due, Ticket.status.in_(FINISHED_STATUSES)
