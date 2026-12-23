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
loop, and last the confirmation (always for Full access and Send As; forwarding has none, the person keeps a copy) which the server insists on whatever the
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
from app.people_directory import DirectoryError, DirectoryUnavailable, Person, internal_person, resolve
from app.portal_mailbox import (
    ACCESS_ACTIONS, ACCESS_LABELS, LATER, MAX_FIELD, MAX_ROWS, NOW, ForwardingForm, MailboxFormError, OwnerRefused, RequestGroup, RowSpec,
    TargetRefused, Times, _forwards_back, _overlapping, _owner_words, check_rows_together, group_rows, in_row, lock_rows, read_times,
)
from app.sla import recalculate_deadlines
from app.splitting import MAX_DETAILS, MAX_SUBJECT, SplitError, has_sub_tickets, max_sub_tickets, split_ticket, sub_ticket_count, sync_original_status
from app.ticket_service import EVENT_REQUEST_TYPE, record_event
from app.ticket_types import takes_priority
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


_CARD_FIELDS = ("whose", "owner_object_id", "owner_name")  # the portal form's owner fields: on the card, not on a row


@dataclass
class AgentRow(ForwardingForm):
    """One row of the card, as typed (strings), so a refusal can show it again. A row has no owner of its own: the mailbox is one for the
    whole card, `AgentMailboxForm.owner_object_id`. The inherited `whose`, `owner_object_id` and `owner_name` of the portal's form are
    never read from a row (`AgentMailboxForm.rows` leaves them blank)."""

    kind: str = FORWARDING


@dataclass
class AgentMailboxForm(AgentRow):
    """What the card holds: the first row (this object's own fields, which is all a one-row form is), `more` rows after it (#397), and the
    note, which applies to every request the rows make. `owner_object_id` (inherited) is whose mailbox, picked with the people picker
    (#517): blank means the requester. It is only an id, fetched again by `_owner` (the block list applies) and never trusted."""

    note: str = ""  # how the agent confirmed the request: required
    confirmed: bool = False  # the red confirmation of access was given
    confirm_token: str = ""  # `fingerprint` of the form the warning was shown for: a confirmation counts only for those values
    more: list = field(default_factory=list)

    def rows(self) -> list[AgentRow]:
        first = AgentRow(**{f.name: getattr(self, f.name) for f in fields(AgentRow) if f.name not in _CARD_FIELDS})
        return [first, *self.more]


def fingerprint(form: AgentMailboxForm) -> str:
    """What the warning was shown for: for every row, the kind, the two people and the times. The confirm button posts it
    back, and the server accepts `confirmed` only when the form still has the same values, so changing a row after the warning asks
    again."""
    parts = [(form.owner_object_id or "").strip().lower(), "|"]  # whose mailbox: changing the owner after the warning asks again
    for row in form.rows():
        parts.extend((
            row.kind, row.target_object_id.strip().lower(),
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
    the block list). The picker starts with them as the mailbox owner. Raises DirectoryUnavailable when the directory could not be
    asked (not the same as "no mailbox"). An account that never signed in has no object id (one made by "Change the end user" or by
    email intake), so with Graph on the person is found in the directory by address (#515); nothing is stored on the account here
    (sign-in does that)."""
    account = identity.person_for_address(session, ticket.requester_email)
    object_id = account.entra_object_id if account is not None else None
    if not object_id:
        if settings.graph_configured:
            found = internal_person(session, ticket.requester_email)  # every address of the person counts; guests, disabled, outside refused
            if found is None:
                return None
            object_id = found.object_id
        elif account is not None:
            object_id = f"local-{account.id}"  # the local directory's stand-in id (app/people_directory.py)
        else:
            return None
    try:
        return resolve(session, agent, object_id, exclude_self=False)
    except DirectoryUnavailable:
        raise
    except DirectoryError:
        return None


TOO_MANY_CHANGES = f"A card can have at most {MAX_ROWS} changes. Put the rest in another ticket"
NO_MAILBOX = "The requester has no mailbox in the directory, so there is nothing to set up. Change the end user first."
DIRECTORY_DOWN = "The directory could not be asked just now. Try again."


def _owner(session: Session, agent: User, ticket: Ticket, form: Optional[AgentMailboxForm] = None) -> Person:
    """Whose mailbox: the requester's, or (#517) the person the agent picked, as an object id fetched again now (the block list applies,
    and a person with no mailbox or outside the organisation is refused, as for every picked person). Nothing but the id is read from
    the form. Raises OwnerRefused."""
    picked = (form.owner_object_id if form is not None else "").strip()
    if not picked and form is not None and form.owner_name.strip():  # something typed in the picker's box, but nobody chosen from the list
        raise OwnerRefused("Choose the mailbox owner from the search results, or clear the box to use the requester")
    if picked:
        try:
            return resolve(session, agent, picked, exclude_self=False)
        except DirectoryUnavailable:
            raise OwnerRefused(DIRECTORY_DOWN)
        except DirectoryError as error:
            raise OwnerRefused(_owner_words(str(error)))
    try:
        requester = requester_person(session, agent, ticket)
    except DirectoryUnavailable:
        raise OwnerRefused(DIRECTORY_DOWN)
    if requester is None:
        raise OwnerRefused(NO_MAILBOX)
    return requester


def _other_person(session: Session, agent: User, form: AgentMailboxForm) -> Person:
    """Who it goes to (forwarding) or is given to (access): the person picked, required, fetched again by id like every picked person."""
    if not form.target_object_id.strip():
        raise TargetRefused("Choose who to forward to" if form.kind == FORWARDING else "Choose who gets access")
    try:
        return resolve(session, agent, form.target_object_id, exclude_self=False)
    except DirectoryError as error:
        raise TargetRefused(str(error))


def access_warning(owner: str, name: str, kinds: list[str], until: str) -> str:
    parts = []
    if "full_access" in kinds:
        parts.append(f"{name} will be able to read all mail already in {owner}'s mailbox.")
    if "send_as" in kinds:
        parts.append(f"{name} will be able to send email that appears to come from {owner}.")
    return " ".join(parts) + f" This lasts until {until}."


def _overlap_words(owner: Person, person: Person, kind: str, times: Times) -> str:
    if kind == "forwarding":
        return f"{owner.name}'s mail is already being forwarded to {person.name} for some of that time. Choose times that do not overlap"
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
    warnings: list[tuple[int, str, str]] = field(default_factory=list)  # (row number, "access", the words)


def _row_people(session: Session, agent: User, owner: Person, row: AgentRow) -> tuple[Person, Person]:
    person = _other_person(session, agent, row)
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
        raise MailboxFormError(TOO_MANY_CHANGES)
    total = len(rows)
    for number, row in enumerate(rows, 1):
        if row.kind not in KINDS:
            raise in_row(MailboxFormError("Choose what kind of change to set up"), number, total, "Change")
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
    requester = _owner(session, agent, ticket, form)  # the one mailbox of the card: the requester's, or the person picked (fetched again)
    people = []
    for number, row in enumerate(rows, 1):
        try:
            people.append(_row_people(session, agent, requester, row))
        except MailboxFormError as error:
            raise in_row(error, number, total, "Change")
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
            raise in_row(error, number, total, "Change")
    check_rows_together(session, specs, "Change")
    zone = zone_for_user(session, agent)
    groups = group_rows(specs)
    if len(groups) > 1:  # several requests split the ticket: say so now, not after the check has approved the form
        if ticket.split_from_id is not None:
            raise MailboxFormError("This ticket is itself a part of a split, so it cannot be split again. Set up one request on it")
        if ticket.category_id is None or (takes_priority(ticket.type) and (ticket.impact is None or ticket.urgency is None)):
            raise MailboxFormError(
                "This ticket has no category, impact and urgency to give its parts, so it cannot be split" if takes_priority(ticket.type)
                else "This ticket has no category to give its parts, so it cannot be split"
            )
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
        if _overlapping(session, owner.mail, times, kind, person.mail):
            raise MailboxFormError(_overlap_words(owner, person, kind, times))
    return RowSpec(number=number, owner=owner, own=False, person=person, kinds=kinds, times=times)


def _warnings(specs: list[RowSpec], zone: str) -> list[tuple[int, str, str]]:
    found = []
    for spec in specs:
        if spec.kinds != ["forwarding"]:  # forwarding needs no confirmation: the person always keeps a copy (#403)
            until = format_moment(spec.times.ends_at, zone)
            found.append((spec.number, "access", access_warning(spec.owner.name, spec.person.name, spec.kinds, until)))
    return found


def submit(
    session: Session, agent: User, ticket: Ticket, form: AgentMailboxForm, now: Optional[datetime] = None,
) -> list[MailboxChange]:
    """Writes the changes (a change for each person and kind, so Full access and Send As together are two, each on its own) and
    schedules them. Rows with the same owner and window are one request; with one request the changes go on this ticket, as ever; with
    several the ticket is split (`app/splitting.py`) and each part holds one request's changes. Every check is `prepare`'s; the
    confirmations are insisted on here. Raises MailboxFormError (ConfirmAccess for the warning) with nothing
    written. Does not commit; on a refusal the caller rolls back."""
    prepared = prepare(session, agent, ticket, form, now)
    confirmed = form.confirmed and form.confirm_token == fingerprint(form)
    if prepared.warnings and not confirmed:
        total = len(form.rows())
        text = " ".join((f"Row {n}: {words}" if total > 1 else words) for n, _, words in prepared.warnings)
        raise ConfirmAccess(text)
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
                    match = _matching_type(session, next(iter(kinds)))  # only when there is one: never leave a part with no type
                    if match is not None:
                        part.request_type_id = match.id
                        session.add(part)
                        recalculate_deadlines(session, part)  # the kind of request is where a service request's targets come from
                        record_event(session, part, EVENT_REQUEST_TYPE, agent.email, to_value=match.name, detail="set up as a mailbox change")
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
                    owner_name=spec.owner.name, target_name=spec.person.name,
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
    recalculate_deadlines(session, ticket)  # the kind of request is where a service request's targets come from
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
            kind=_at(values, "kind", i, FORWARDING), target_object_id=_at(values, "target_object_id", i).strip(),
            target_name=_at(values, "target_name", i).strip(),
            start_mode=LATER if _at(values, "start_mode", i) == LATER else NOW, start_date=_at(values, "start_date", i),
            start_time=_at(values, "start_time", i), end_date=_at(values, "end_date", i), end_time=_at(values, "end_time", i),
        )
        for i in range(max(count, 1))
    ]


def form_from_lists(values: dict, note: str = "", confirmed: bool = False, confirm_token: str = "") -> AgentMailboxForm:
    """The card's form from what it posted: the first row is the form itself, the rest are `more`."""
    rows = read_rows(values)
    first = rows[0]
    typed = values.get("owner_email") or ""
    picked = values.get("owner_object_id") or ""
    if isinstance(picked, list):
        picked = next((str(v) for v in picked if str(v).strip()), "")
    return AgentMailboxForm(
        **{f.name: getattr(first, f.name) for f in fields(AgentRow) if f.name not in _CARD_FIELDS}, note=note, confirmed=confirmed,
        confirm_token=confirm_token, more=rows[1:], owner_object_id=str(picked)[:MAX_FIELD].strip(),
        owner_name=str(typed)[:MAX_FIELD].strip() if not str(picked).strip() else "",
    )


def check_view(prepared: Prepared, requester_addresses: set[str]) -> dict:
    """What the check shows in the card: for each request the rows make (a part of the ticket, when there are several), whose mailbox
    and when, and who gets what; and the confirmations to give."""
    zone = prepared.zone
    return {
        "groups": [
            {
                "owner": g.owner, "owner_is_other": g.owner.mail.strip().lower() not in requester_addresses,
                "start": "now" if g.times.starts_now else format_moment(g.times.starts_at, zone),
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
