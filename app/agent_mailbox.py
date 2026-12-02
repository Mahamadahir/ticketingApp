"""Set up a mailbox change from the agent ticket page (#364; tracker #305): for a request that arrived by email or Teams.

A request that comes in by email gets no automation (a sign-in proves who asks; an email's From address proves much less, so the
portal is the only place a person asks for a change themselves). An agent is IT, so they may do it for the requester: the card
**Set up mailbox change** on a triaged Service Request writes the same `MailboxChange` rows the portal does, with the same checks
and the same start and end emails, and no approval round. The agent's required note, saying how they confirmed the request (for
example "Confirmed by phone with the owner, 10:05"), is the approval: an event on the ticket (`EVENT_CONFIRMED`) and an entry in the
audit log, as an IT approver's note is on #311's path. The owner is then told, as on every other path, naming who it is for and
that IT set it up (`mailbox_changes._approved_by`).

The checks are the portal's (`app/portal_mailbox.py`; the people, the times and the overlap, loop and lock rules are the same
functions): who the owner and the other person are (picked with the people picker and fetched again, the block list applied), the
owner is not the other person, the times in the agent's own zone, no overlap with a change the mailbox already has, no forwarding
loop, and last the confirmations (keep-a-copy off, and always for Full access and Send As) which the server insists on whatever the
page did. Nothing is committed here: the route does that."""

import hashlib
import logging
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Session, select

from app import identity
from app.approvals import MAX_COMMENT_LENGTH
from app.audit import log_action
from app.config import settings
from app.mailbox_changes import (
    EVENT_AGENT_CONFIRMED as EVENT_CONFIRMED, MailboxChangeError, changes_for_ticket, create_mailbox_change, tell_owners_set_up,
)
from app.mailbox_executor import is_enabled
from app.models import (
    FINISHED_STATUSES, MAILBOX_CANCELLED, MAILBOX_ENDED, MailboxChange, RequestType, Ticket, TicketStatus, TicketType, User,
)
from app.people_directory import DirectoryError, Person, resolve
from app.portal_mailbox import (
    ACCESS_ACTIONS, ACCESS_LABELS, LATER, MAX_FIELD, MAX_ROWS, NOW, TOO_MANY_ROWS, ConfirmNoCopy, ForwardingForm, MailboxFormError, OwnerRefused, RequestGroup, RowSpec,
    TargetRefused, Times, _forwards_back, _overlapping, _owner_words, check_rows_together, group_rows, in_row, lock_rows, read_times,
)
from app.splitting import MAX_DETAILS, MAX_SUBJECT, SplitError, has_sub_tickets, max_sub_tickets, split_ticket, sub_ticket_count, sync_original_status
from app.ticket_service import EVENT_REQUEST_TYPE, record_event
from app.time_zones import format_moment, zone_for_user

log = logging.getLogger("app.people")

AUDIT_ACTION = "mailbox_change_confirmed"

FORWARDING, FULL_ACCESS, SEND_AS, BOTH = "forwarding", "full_access", "send_as", "both"
KIND_CHOICES = [
    (FORWARDING, "Forward mail"),
    (FULL_ACCESS, "Full access"),
    (SEND_AS, "Send As"),
    (BOTH, "Full access and Send As"),
]
FORWARD_CHOICES = [(FORWARDING, "Forward mail")]
ACCESS_CHOICES = [(FULL_ACCESS, "Full access"), (SEND_AS, "Send As"), (BOTH, "Full access and Send As")]
KINDS = {FORWARDING: ["forwarding"], FULL_ACCESS: ["full_access"], SEND_AS: ["send_as"], BOTH: ["full_access", "send_as"]}

NOT_AVAILABLE = "A mailbox change cannot be set up on this ticket."
NOTE_REQUIRED = "Say how you confirmed this request (for example: Confirmed by phone with the owner, 10:05)"


class ConfirmAccess(MailboxFormError):
    """Everything else is fine but the access has not been confirmed: the warning is shown in the card."""


@dataclass
class AgentRow(ForwardingForm):
    """One row of the card, as typed (strings), so a refusal can show it again. `whose` is unused: the owner is always picked."""

    kind: str = FORWARDING


@dataclass
class AgentMailboxForm(AgentRow):
    """What the card holds: the first row (this object's own fields, which is all a one-row form is), `more` rows after it (#397), and the
    note, which applies to every request the rows make."""

    note: str = ""  # how the agent confirmed the request: required
    confirmed: bool = False  # the red confirmation of keep-a-copy off, or of access, was given
    confirm_token: str = ""  # `fingerprint` of the form the warning was shown for: a confirmation counts only for those values
    more: list = field(default_factory=list)

    def rows(self) -> list[AgentRow]:
        first = AgentRow(**{f.name: getattr(self, f.name) for f in fields(AgentRow)})
        return [first, *self.more]


def fingerprint(form: AgentMailboxForm) -> str:
    """What the warning was shown for: for every row, the kind, the two people, the copy and the times. The confirm button posts it
    back, and the server accepts `confirmed` only when the form still has the same values, so changing a row after the warning asks
    again (an access warning is never skipped by a confirmation given for turning a copy off)."""
    parts = []
    for row in form.rows():
        parts.extend((
            row.kind, row.owner_object_id.strip().lower(), row.target_object_id.strip().lower(), str(bool(row.keep_copy)),
            row.start_mode, row.start_date, row.start_time, row.end_date, row.end_time, "|",
        ))
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def ticket_family(session: Session, ticket: Ticket) -> Optional[str]:
    """The one kind of change this card sets up on this ticket, when its kind of request says: "forwarding" for a forwarding type,
    "access" for a Full access / Send As type, else None (the agent chooses first)."""
    request_type = session.get(RequestType, ticket.request_type_id) if ticket.request_type_id else None
    action = request_type.mailbox_action if request_type is not None else None
    if action == "forwarding":
        return "forwarding"
    return "access" if action in ACCESS_ACTIONS else None


def live_change(change: MailboxChange) -> bool:
    """Whether a change still counts against offering the card: it is waiting, on, failed or stopping. One that ended or was
    cancelled is over."""
    return change.state not in (MAILBOX_ENDED, MAILBOX_CANCELLED)


def card_offered(session: Session, ticket: Ticket) -> bool:
    """Whether the Set up mailbox change card is offered on this ticket (the chip rule; who may see it is `can_work`, decided by
    the page): a triaged Service Request that is not finished or waiting for approval, with no live mailbox change yet (a
    portal request for a mailbox has its change already) and not split into parts (they hold the changes). Needs scheduled mailbox changes switched on."""
    return (
        is_enabled()
        and ticket.type == TicketType.SERVICE_REQUEST
        and ticket.triaged_at is not None
        and ticket.status not in FINISHED_STATUSES
        and ticket.status != TicketStatus.AWAITING_APPROVAL
        and not any(live_change(c) for c in changes_for_ticket(session, ticket))
        and not has_sub_tickets(session, ticket)  # a ticket split into parts holds nothing itself: its parts hold the changes (#397)
    )


def requester_person(session: Session, agent: User, ticket: Ticket) -> Optional[Person]:
    """The requester as a person of the directory, or None when they do not resolve (an outside address, a guest, no mailbox, on
    the block list). The picker starts with them as the mailbox owner."""
    person = identity.person_for_address(session, ticket.requester_email)
    if person is None:
        return None
    if person.entra_object_id:
        object_id = person.entra_object_id
    elif not settings.graph_configured:
        object_id = f"local-{person.id}"  # the local directory's stand-in id (app/people_directory.py)
    else:
        return None
    try:
        return resolve(session, agent, object_id, exclude_self=False)
    except DirectoryError:
        return None


def _owner(session: Session, agent: User, ticket: Ticket, form: AgentMailboxForm) -> tuple[Person, Optional[Person]]:
    """The owner picked (the requester when none was picked), and the requester as a person (None when they do not resolve)."""
    requester = requester_person(session, agent, ticket) if (not form.owner_object_id.strip() or not form.target_object_id.strip()) else None
    if not form.owner_object_id.strip():
        if requester is None:
            raise OwnerRefused("Choose whose mailbox this is for")
        return requester, requester
    try:
        return resolve(session, agent, form.owner_object_id, exclude_self=False), requester
    except DirectoryError as error:
        raise OwnerRefused(_owner_words(str(error)))


def _other_person(session: Session, agent: User, requester: Optional[Person], owner: Person, form: AgentMailboxForm) -> Person:
    """Who it goes to (forwarding) or is given to (access): the person picked, or when none was picked the requester, if they are not
    the owner. Fetched again by id like every picked person."""
    if form.target_object_id.strip():
        try:
            return resolve(session, agent, form.target_object_id, exclude_self=False)
        except DirectoryError as error:
            raise TargetRefused(str(error))
    if requester is None or requester.mail == owner.mail:
        raise TargetRefused("Choose who it is for")
    return requester


def copy_off_warning(owner: str, name: str, until: str) -> str:
    return (
        f"{owner}'s mail will not be kept. Mail sent to {owner} will go only to {name}. Nothing will arrive in their own mailbox "
        f"until {until}."
    )


def access_warning(owner: str, name: str, kinds: list[str], until: str) -> str:
    parts = []
    if "full_access" in kinds:
        parts.append(f"{name} will be able to read all mail already in {owner}'s mailbox.")
    if "send_as" in kinds:
        parts.append(f"{name} will be able to send email that appears to come from {owner}.")
    return " ".join(parts) + f" This lasts until {until}."


def _overlap_words(owner: Person, person: Person, kind: str, times: Times) -> str:
    if kind == "forwarding":
        return f"{owner.name}'s mail already has forwarding set up for some of that time. Choose times that do not overlap"
    return f"{person.name} already has {ACCESS_LABELS[kind]} on {owner.name}'s mailbox for some of that time. Choose times that do not overlap"


def _matching_type(session: Session, kind: str) -> Optional[RequestType]:
    return session.exec(
        select(RequestType).where(RequestType.mailbox_action == kind, RequestType.is_active.is_(True)).order_by(RequestType.id)
    ).first()


@dataclass
class Prepared:
    """A card that passed every check except the confirmations: the rows as checked, the requests they make (grouped by mailbox owner
    and window) and the confirmations still to give."""

    specs: list[RowSpec]
    groups: list[RequestGroup]
    zone: str
    note: str
    warnings: list[tuple[int, str, str]] = field(default_factory=list)  # (row number, "copy" or "access", the words)


def _row_people(session: Session, agent: User, ticket: Ticket, row: AgentRow) -> tuple[Person, Person]:
    owner, requester = _owner(session, agent, ticket, row)
    person = _other_person(session, agent, requester, owner, row)
    if person.mail == owner.mail:
        raise TargetRefused("It cannot go to the person whose mailbox it is. Choose someone else.")
    return owner, person


def prepare(session: Session, agent: User, ticket: Ticket, form: AgentMailboxForm, now: Optional[datetime] = None) -> Prepared:
    """Every check for every row, nothing written and nothing confirmed. The order is the portal's: for each row the people, then the
    note, then for each row the times, the locks and the loop and overlap checks against the database, then the rows against each
    other (`portal_mailbox.check_rows_together`), and last the confirmations (`warnings`, for the caller to insist on). Raises
    MailboxFormError (`row` says which row)."""
    rows = form.rows()
    if len(rows) > MAX_ROWS:
        raise MailboxFormError(TOO_MANY_ROWS)
    total = len(rows)
    for number, row in enumerate(rows, 1):
        if row.kind not in KINDS:
            raise in_row(MailboxFormError("Choose what kind of change to set up"), number, total)
    session.refresh(ticket, with_for_update=True)  # two clicks, or two agents, take turns: the second sees the first's change
    if not card_offered(session, ticket):
        raise MailboxFormError(NOT_AVAILABLE)
    # One kind of change on a card: forwarding or access, as the ticket's kind of request says (else as the agent chose, for every row).
    families = {"forwarding" if row.kind == FORWARDING else "access" for row in rows}
    if len(families) > 1:
        raise MailboxFormError("A card sets up one kind of change, forwarding or access, not both. Set the other up in its own request")
    fixed = ticket_family(session, ticket)
    if fixed is not None and families != {fixed}:
        raise MailboxFormError(f"This request is for {'forwarding' if fixed == 'forwarding' else 'mailbox access'}: set up that kind on it")
    people = []
    for number, row in enumerate(rows, 1):
        try:
            people.append(_row_people(session, agent, ticket, row))
        except MailboxFormError as error:
            raise in_row(error, number, total)
    note = (form.note or "").strip()
    if not note:
        raise MailboxFormError(NOTE_REQUIRED)
    if len(note) > MAX_COMMENT_LENGTH:
        raise MailboxFormError(f"The note can be at most {MAX_COMMENT_LENGTH} characters")
    now = now or datetime.now(timezone.utc)  # one moment for every row, so rows that all start Now share a start and group together
    lock_rows(session, [m for owner, person in people for m in (owner.mail, person.mail)])  # every mailbox, in one fixed order, before any check
    specs = []
    for number, (row, (owner, person)) in enumerate(zip(rows, people), 1):
        try:
            specs.append(_check_row(session, agent, row, owner, person, now, number))
        except MailboxFormError as error:
            raise in_row(error, number, total)
    check_rows_together(session, specs)
    zone = zone_for_user(session, agent)
    groups = group_rows(specs)
    if len(groups) > 1:  # several requests split the ticket: say so now, not after the check has approved the form
        if ticket.split_from_id is not None:
            raise MailboxFormError("This ticket is itself a part of a split, so it cannot be split again. Set up one request on it")
        if ticket.category_id is None or ticket.impact is None or ticket.urgency is None:
            raise MailboxFormError("This ticket has no category, impact and urgency to give its parts, so it cannot be split")
        limit = max_sub_tickets(session)
        if sub_ticket_count(session, ticket) + len(groups) > limit:
            raise MailboxFormError(f"These rows make {len(groups)} requests, but a ticket can have at most {limit} sub-tickets. Put the rest in another ticket")
    return Prepared(specs, groups, zone, note, _warnings(specs, zone))


def _check_row(session: Session, agent: User, row: AgentRow, owner: Person, person: Person, now: datetime, number: int) -> RowSpec:
    """The times, the locks and the loop and overlap checks for one row (the portal's functions)."""
    kinds = KINDS[row.kind]
    times = read_times(session, agent, row, now, what="Forwarding" if kinds == ["forwarding"] else "Access")
    if kinds == ["forwarding"]:
        if _forwards_back(session, owner, identity.addresses_of(session, owner.mail), person, times):
            raise MailboxFormError(f"{person.name}'s mail is already forwarded to {owner.name} during that time, so this would create a loop.")
    for kind in kinds:
        if _overlapping(session, owner.mail, times, kind, None if kind == "forwarding" else person.mail):
            raise MailboxFormError(_overlap_words(owner, person, kind, times))
    return RowSpec(number=number, owner=owner, own=False, person=person, kinds=kinds, times=times, keep_copy=row.keep_copy)


def _warnings(specs: list[RowSpec], zone: str) -> list[tuple[int, str, str]]:
    found = []
    for spec in specs:
        until = format_moment(spec.times.ends_at, zone)
        if spec.kinds == ["forwarding"]:
            if not spec.keep_copy:
                found.append((spec.number, "copy", copy_off_warning(spec.owner.name, spec.person.name, until)))
        else:
            found.append((spec.number, "access", access_warning(spec.owner.name, spec.person.name, spec.kinds, until)))
    return found


def submit(
    session: Session, agent: User, ticket: Ticket, form: AgentMailboxForm, now: Optional[datetime] = None,
) -> list[MailboxChange]:
    """Writes the changes (a change for each person and kind, so Full access and Send As together are two, each on its own) and
    schedules them. Rows with the same owner and window are one request; with one request the changes go on this ticket, as ever; with
    several the ticket is split (`app/splitting.py`) and each part holds one request's changes. Every check is `prepare`'s; the
    confirmations are insisted on here. Raises MailboxFormError (ConfirmNoCopy or ConfirmAccess for the warnings) with nothing
    written. Does not commit; on a refusal the caller rolls back."""
    prepared = prepare(session, agent, ticket, form, now)
    confirmed = form.confirmed and form.confirm_token == fingerprint(form)
    if prepared.warnings and not confirmed:
        total = len(form.rows())
        text = " ".join((f"Row {n}: {words}" if total > 1 else words) for n, _, words in prepared.warnings)
        raise (ConfirmNoCopy(text) if all(kind == "copy" for _, kind, _ in prepared.warnings) else ConfirmAccess(text))
    try:
        return _write(session, agent, ticket, prepared)
    except MailboxChangeError as error:
        log.warning("mailbox change refused on ticket %s for %s: %s", ticket.number, agent.email, error)
        raise MailboxFormError("The change could not be set up right now.")
    except SplitError as error:
        raise MailboxFormError(f"The ticket could not be split for these requests. {error}")


def _part_subject(group: RequestGroup, zone: str) -> str:
    what = {"forwarding": "Forward mail", "full_access": "Full access", "send_as": "Send As"}
    kinds = list(dict.fromkeys(what[kind] for spec in group.rows for kind in spec.kinds))
    people = list(dict.fromkeys(spec.person.name for spec in group.rows))
    window = f"{format_moment(group.times.starts_at, zone)} to {format_moment(group.times.ends_at, zone)}"
    return f"{' and '.join(kinds)} on {group.owner.name}'s mailbox for {', '.join(people)}: {window}"[:MAX_SUBJECT]


def _part_details(group: RequestGroup, zone: str) -> str:
    lines = [
        f"Mailbox: {group.owner.name} ({group.owner.mail})",
        f"From {format_moment(group.times.starts_at, zone)} until {format_moment(group.times.ends_at, zone)}",
    ]
    for spec in group.rows:
        lines.append(f"- {spec.person.name} ({spec.person.mail}): {' and '.join(ACCESS_LABELS.get(k, 'Forwarding') for k in spec.kinds)}")
    return "\n".join(lines)[:MAX_DETAILS]


def _write(session: Session, agent: User, ticket: Ticket, prepared: Prepared) -> list[MailboxChange]:
    """One request: the changes go on this ticket. Several: the ticket is split, each part is a triaged service request of the same
    kind holding one request's changes, and the agent's note is recorded on each part. The owner is told once, with every change."""
    first_kind = prepared.specs[0].kinds[0]
    _set_request_type(session, ticket, first_kind, agent)
    if len(prepared.groups) == 1:
        targets = [(ticket, prepared.groups[0])]
    else:
        request_type = session.get(RequestType, ticket.request_type_id) if ticket.request_type_id else None
        parts = split_ticket(
            session, ticket, agent, [(_part_subject(g, prepared.zone), _part_details(g, prepared.zone)) for g in prepared.groups],
            request_type=request_type, approval_covered=True, answers_required=False,
        )
        targets = list(zip(parts, prepared.groups))
        if request_type is not None and request_type.mailbox_action:
            # The ticket's own kind of request was an automatic choice (or the agent's): a part whose kinds do not match it takes the
            # matching mailbox type, so reports and the request page describe it truthfully.
            for part, group in targets:
                kinds = {kind for spec in group.rows for kind in spec.kinds}
                if request_type.mailbox_action not in kinds and len(kinds) == 1:
                    part.request_type_id = None
                    _set_request_type(session, part, next(iter(kinds)), agent)
    made: list[MailboxChange] = []
    for target, group in targets:
        kinds = list(dict.fromkeys(kind for spec in group.rows for kind in spec.kinds))
        record_event(session, target, EVENT_CONFIRMED, agent.email, to_value=", ".join(kinds), detail=prepared.note)
        log_action(session, agent.email, "ticket", target.id, AUDIT_ACTION, prepared.note)
        for spec in group.rows:
            for kind in spec.kinds:
                made.append(create_mailbox_change(
                    session, target, kind=kind, owner_address=spec.owner.mail, target_address=spec.person.mail,
                    starts_at=spec.times.starts_at, ends_at=spec.times.ends_at, created_by=agent.email,
                    owner_object_id=spec.owner.object_id, target_object_id=spec.person.object_id,
                    keep_copy=spec.keep_copy if kind == "forwarding" else True,
                ))
    if len(targets) > 1:
        sync_original_status(session, ticket.id)
    tell_owners_set_up(session, targets[0][0], made)
    return made


def _set_request_type(session: Session, ticket: Ticket, kind: str, agent: User) -> None:
    """A request with no kind of request gets the one that matches (an agent's own choice is left alone)."""
    if ticket.request_type_id is not None:
        return
    request_type = _matching_type(session, kind)
    if request_type is None:
        return
    ticket.request_type_id = request_type.id
    session.add(ticket)
    record_event(session, ticket, EVENT_REQUEST_TYPE, agent.email, to_value=request_type.name, detail="set up as a mailbox change")


def _at(values: dict, name: str, index: int, default: str = "") -> str:
    found = values.get(name) or []
    return str(found[index])[:MAX_FIELD] if index < len(found) else default


def read_rows(values: dict) -> list[AgentRow]:
    """The rows of the card from the lists it posts (one entry for each row, in the same order for every field; a missing or short field
    reads as blank, never as another row's value). A kind that is not one of the four stays as typed, for `prepare` to refuse."""
    count = min(max((len(v) for k, v in values.items() if isinstance(v, list)), default=0), MAX_ROWS + 1)
    return [
        AgentRow(
            kind=_at(values, "kind", i, FORWARDING), owner_object_id=_at(values, "owner_object_id", i).strip(),
            owner_name=_at(values, "owner_name", i).strip(), target_object_id=_at(values, "target_object_id", i).strip(),
            target_name=_at(values, "target_name", i).strip(), keep_copy=_at(values, "keep_copy", i) in ("1", "on"),
            start_mode=LATER if _at(values, "start_mode", i) == LATER else NOW, start_date=_at(values, "start_date", i),
            start_time=_at(values, "start_time", i), end_date=_at(values, "end_date", i), end_time=_at(values, "end_time", i),
        )
        for i in range(max(count, 1))
    ]


def form_from_lists(values: dict, note: str = "", confirmed: bool = False, confirm_token: str = "") -> AgentMailboxForm:
    """The card's form from what it posted: the first row is the form itself, the rest are `more`."""
    rows = read_rows(values)
    first = rows[0]
    return AgentMailboxForm(
        **{f.name: getattr(first, f.name) for f in fields(AgentRow)}, note=note, confirmed=confirmed, confirm_token=confirm_token, more=rows[1:],
    )


def check_view(prepared: Prepared) -> dict:
    """What the check shows in the card: for each request the rows make (a part of the ticket, when there are several), whose mailbox
    and when, and who gets what; and the confirmations to give."""
    zone = prepared.zone
    return {
        "groups": [
            {
                "owner": g.owner, "start": "now" if g.times.starts_now else format_moment(g.times.starts_at, zone),
                "end": format_moment(g.times.ends_at, zone),
                "rows": [
                    {"number": r.number, "person": r.person, "what": " and ".join(ACCESS_LABELS.get(k, "Forward mail") for k in r.kinds)}
                    for r in g.rows
                ],
            }
            for g in prepared.groups
        ],
        "warnings": prepared.warnings,
    }
