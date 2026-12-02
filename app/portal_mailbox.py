"""The portal's mailbox forms (#309; tracker #305): ask for your own mail to be forwarded to a colleague, and see and end it.

`submit_forwarding` is the one place the form is read and checked, in this order: who the other person is (the object id the
people picker stored, fetched again: `app.people_directory.resolve`), the times (read in the person's own zone through
`time_zones.parse_local_moment`), and last the keep-a-copy warning (a request that turns the copy off is refused until
`confirm_no_copy` is sent, so a refusal for any other reason is shown first). Then the request is raised through
`app.raising.raise_ticket` (a portal Service Request of a type that triages itself) and the change is written with
`app.mailbox_changes.create_mailbox_change`. Nothing is committed here: the route does that.

The mailbox is the signed-in person's unless the form says "Someone else's" (#311): then the owner is a second person picked with the
people picker and fetched again like the first, the request type must offer it (`request_types.offers_someone_elses`: it has an
approval group), the change is written before triage so the approval knows whose mailbox it is, and the approval flow
(`app/approvals.py`) decides: the owner or an IT approver. For forwarding the target then defaults to the requester and can be changed;
Full access and Send As are always for the requester. `view` is the plain-words card the request page shows, with what the requester
may still do (Cancel before the start, Stop forwarding now while it is on).
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

import logging

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from app import identity
from app.approvals import mailbox_owner_address, mailbox_owner_voter
from app.mailbox_changes import (
    DECLINED_LINE, ENDED_LINE, has_ended,
    MailboxChangeError, changes_for_ticket, create_mailbox_change, failed_phase, finish_on_behalf, lock_owner, was_declined,
)
from app.mailbox_executor import is_enabled
from app.models import (
    MAILBOX_ACTIVE, MAILBOX_APPLYING, MAILBOX_CANCELLED, MAILBOX_ENDED, MAILBOX_FAILED, MAILBOX_REMOVING, MAILBOX_SCHEDULED,
    MailboxChange, RelatedTicket, RequestType, Ticket, TicketStatus, User,
)
from app.people_directory import DirectoryError, Person, resolve
from app.raising import MAX_SUBJECT_LENGTH, RaiseError, raise_ticket
from app.request_types import offers_someone_elses
from app.settings_store import MAILBOX_CHANGE_MAX_DAYS, count_setting
from app.time_zones import MomentError, format_moment, parse_local_moment, zone_for_user

log = logging.getLogger("app.people")

QUARTER_HOUR = 15
QUARTER_TIMES = [f"{hour:02d}:{minute:02d}" for hour in range(24) for minute in range(0, 60, QUARTER_HOUR)]
NOW, LATER = "now", "later"
MINE, OTHER = "mine", "other"  # whose mailbox (#311)

ACCESS_ACTIONS = ("full_access", "send_as")  # a request type with either of these opens the one "give someone access" form

NOT_AVAILABLE = "Forwarding your mail is not available right now. Please contact IT Support."
OTHER_NOT_AVAILABLE = "Requests for someone else's mailbox are not available for this kind of request. Please contact IT Support."


class MailboxFormError(ValueError):
    """A reason the request cannot be made, worded for the person filling in the form. `row` is the row of the form it is about (from
    1), set when the form has rows (#397)."""

    row: Optional[int] = None


class TargetRefused(MailboxFormError):
    """The chosen person cannot be used: the form forgets them, so the person is asked to choose again."""


class OwnerRefused(MailboxFormError):
    """The chosen mailbox owner cannot be used (#311): the form forgets them, so the person is asked to choose again."""


class ConfirmAccess(MailboxFormError):
    """Everything else is fine but access to the mailbox has not been confirmed (#310): the warning always comes first, so this
    is the answer to every request that does not carry `confirm_access`."""


class ConfirmNoCopy(MailboxFormError):
    """Everything else is fine but the copy is off and has not been confirmed: the warning is shown (a modal with scripts, a
    confirm block without)."""


@dataclass
class ForwardingForm:
    """What the form holds, as typed (strings), so a refusal can show it again."""

    target_object_id: str = ""
    target_name: str = ""  # shown only; the person is always fetched again by id
    whose: str = MINE  # "mine" or "other": whose mailbox the request is about (#311)
    owner_object_id: str = ""  # "other" only: the owner of the mailbox, picked with the people picker
    owner_name: str = ""  # shown only
    keep_copy: bool = True
    start_mode: str = NOW
    start_date: str = ""
    start_time: str = "09:00"
    end_date: str = ""
    end_time: str = "17:00"
    confirm_no_copy: bool = False


@dataclass
class AccessForm(ForwardingForm):
    """The "give someone access to my mailbox" form (#310): the same person and times as forwarding, and which permissions."""

    full_access: bool = False
    send_as: bool = False
    confirm_access: bool = False


@dataclass(frozen=True)
class Times:
    starts_at: datetime
    ends_at: datetime
    starts_now: bool


def _quarter(text: str, what: str) -> str:
    text = (text or "").strip()
    if text not in QUARTER_TIMES:
        raise MailboxFormError(f"Choose the {what} time in 15-minute steps, such as 09:00, 09:15, 09:30 or 09:45")
    return text


def read_times(session: Session, user: User, form: ForwardingForm, now: Optional[datetime] = None, what: str = "Forwarding") -> Times:
    """The start and end as UTC, from the dates and quarter-hour times typed in the person's own zone. Refuses a time that is not
    a quarter hour or does not exist (the clocks skip it), a start already past (Now is the way to start straight away), an end
    that is not after the start and a span over the `mailbox_change_max_days` setting."""
    now = now or datetime.now(timezone.utc)
    zone = zone_for_user(session, user)
    try:
        if form.start_mode == LATER:
            if not form.start_date.strip():
                raise MailboxFormError("Choose the start date, or choose Now")
            starts_at = parse_local_moment(f"{form.start_date.strip()}T{_quarter(form.start_time, 'start')}", zone)
            if starts_at < now:
                raise MailboxFormError("The start time has already passed. Choose a later time, or choose Now")
        else:
            starts_at = now
        if not form.end_date.strip():
            raise MailboxFormError(f"Choose the end date: {what.lower()} always has an end")
        ends_at = parse_local_moment(f"{form.end_date.strip()}T{_quarter(form.end_time, 'end')}", zone)
    except MomentError as error:
        raise MailboxFormError(str(error))
    if ends_at <= starts_at:
        raise MailboxFormError("The end must be after the start")
    longest = count_setting(session, MAILBOX_CHANGE_MAX_DAYS)
    if ends_at - starts_at > timedelta(days=longest):
        raise MailboxFormError(f"{what} can last at most {longest} days. Choose an earlier end")
    return Times(starts_at, ends_at, form.start_mode != LATER)


def _myself(user: User) -> Person:
    """The signed-in person as a `Person` (their own mailbox; or the requester as the one a change is made for)."""
    return Person(object_id=(user.entra_object_id or "").lower(), name=user.display_name or user.email, mail=user.email.lower())


def _owner_of(session: Session, user: User, request_type: RequestType, form: ForwardingForm) -> Optional[Person]:
    """Whose mailbox: None for the person's own, else the owner picked with the people picker, fetched again now. "Someone else's" is
    refused for a kind of request that does not offer it (no approval group), whatever the form says. Raises MailboxFormError."""
    if form.whose != OTHER:
        return None
    if not offers_someone_elses(request_type):
        raise MailboxFormError(OTHER_NOT_AVAILABLE)
    if not form.owner_object_id.strip():
        raise OwnerRefused("Choose whose mailbox this is for")
    try:
        return resolve(session, user, form.owner_object_id)
    except DirectoryError as error:
        raise OwnerRefused(_owner_words(str(error)))


def _owner_words(message: str) -> str:
    """The people picker's refusals are worded for the person mail goes to; for the owner of the mailbox asked about they say
    mailbox instead."""
    return (
        message.replace("so mail cannot go to them", "so there is no mailbox to ask about")
        .replace("Mail can only go to people inside the organisation", "Only mailboxes of people inside the organisation can be asked about")
        .replace("That person has no mailbox to send mail to", "That person has no mailbox")
        .replace("Mail cannot be sent to that address", "That address cannot be asked about")
        .replace("You cannot send your mail to yourself. Choose someone else.", "That is your own mailbox: choose Mine instead.")
    )


def _subject(person: Person, owner: Optional[Person] = None) -> str:
    if owner is not None:
        return f"Forward {owner.name}'s mail to {person.name}"[:MAX_SUBJECT_LENGTH]
    return f"Forward my mail to {person.name}"[:MAX_SUBJECT_LENGTH]


def _description(person: Person, times: Times, zone: str, keep_copy: bool, owner: Optional[Person] = None) -> str:
    start = "now" if times.starts_now else f"from {format_moment(times.starts_at, zone)}"
    if owner is not None:
        return (
            f"Please forward the mail sent to {owner.name} ({owner.mail}) to {person.name} ({person.mail}) {start} until "
            f"{format_moment(times.ends_at, zone)}. "
            + (f"A copy will stay in {owner.name}'s mailbox." if keep_copy else f"No copy will be kept in {owner.name}'s mailbox: it goes only to {person.name}.")
            + " This is someone else's mailbox, so it needs approval from the mailbox owner or IT Support."
        )
    return (
        f"Please forward the mail sent to me to {person.name} ({person.mail}) {start} until {format_moment(times.ends_at, zone)}. "
        + ("A copy will stay in my mailbox." if keep_copy else "No copy will be kept in my mailbox: it goes only to them.")
    )


def copy_off_warning(name: str, until: str, owner: Optional[str] = None) -> str:
    """The words of the keep-a-copy warning, shown by the modal, the no-script confirm block and the refusal. `owner` is given for
    someone else's mailbox (#311)."""
    if owner is not None:
        return (
            f"{owner}'s mail will not be kept. Mail sent to {owner} will go only to {name}. Nothing will arrive in their own mailbox "
            f"until {until}, if the request is approved."
        )
    return f"Your mail will not be kept. Mail sent to you will go only to {name}. Nothing will arrive in your own mailbox until {until}."


def _forwards_back(session: Session, owner: Person, owner_addresses: set[str], person: Person, times: Times) -> bool:
    """Whether the chosen person's own mail is already forwarded to the owner of the mailbox being set up (`owner`, and any other
    address the same person has: `owner_addresses`), through the app, at any time in the span (a loop: each would send the other's
    mail back). Counts the same changes as `_overlapping`. A chain (A to B, B to C) is not a loop."""
    owner_is_target = MailboxChange.owner_address == person.mail.strip().lower()
    if person.object_id:
        owner_is_target = or_(owner_is_target, MailboxChange.owner_object_id == person.object_id)
    to_owner = MailboxChange.target_address.in_(sorted(owner_addresses | {owner.mail.strip().lower()}))
    if owner.object_id:
        to_owner = or_(to_owner, MailboxChange.target_object_id == owner.object_id)
    query = select(MailboxChange.id).where(
        MailboxChange.kind == "forwarding", owner_is_target, to_owner, _live_state(),
        MailboxChange.starts_at < times.ends_at, MailboxChange.ends_at > times.starts_at,
    )
    return session.exec(query).first() is not None


def _live_state():
    """Rows that are waiting, starting, on or stopping, or whose removal failed (made, so `applied_at` is set, and Exchange may still
    hold them)."""
    live = (MAILBOX_SCHEDULED, MAILBOX_APPLYING, MAILBOX_ACTIVE, MAILBOX_REMOVING)
    return or_(MailboxChange.state.in_(live), and_(MailboxChange.state == MAILBOX_FAILED, MailboxChange.applied_at.is_not(None)))


def _overlapping(session: Session, owner_address: str, times: Times, kind: str, target_address: Optional[str] = None) -> bool:
    """Whether this mailbox (`owner_address`; the person's own, or the one asked about, #311) already has a change of this kind that is waiting, starting, on or stopping at any time in the same span.
    Exchange holds one forwarding setting per mailbox, so a second would overwrite the first and the first one's removal would
    switch the second off early. For Full access and Send As (`target_address` given) it is the same permission for the same
    other person: the first one's removal would take the second one's away early. (It also stops a double click making two.)"""
    state = _live_state()  # a failed removal counts as live (#310 review, #325)
    lock_owner(session, owner_address)  # two submits for one mailbox take turns: the second sees the first's rows (#325)
    query = select(MailboxChange.id).where(
        MailboxChange.owner_address == owner_address.strip().lower(), MailboxChange.kind == kind, state,
        MailboxChange.starts_at < times.ends_at, MailboxChange.ends_at > times.starts_at,
    )
    if target_address is not None:
        query = query.where(MailboxChange.target_address == target_address.strip().lower())
    return session.exec(query).first() is not None


# ---- Giving someone access to my mailbox (#310) ------------------------------------------------------------------

ACCESS_LABELS = {"full_access": "Full access", "send_as": "Send As"}
KIND_NAMES = {**ACCESS_LABELS, "forwarding": "mail forwarding"}
ACCESS_NOT_AVAILABLE = "Giving someone access to your mailbox is not available right now. Please contact IT Support."


def access_warning(name: str, kinds: list[str], until: str, owner: Optional[str] = None, grantee: Optional[str] = None) -> str:
    """The words of the access warning, shown by the modal (the script builds the same sentences), the no-script confirm block
    and the refusal. One sentence for each permission chosen. `owner` is given for someone else's mailbox (#311): the access is
    for the person asking, or, when `grantee` is given (#325), for that other person."""
    if owner is not None:
        who = grantee or "You"
        parts = []
        if "full_access" in kinds:
            parts.append(f"{who} will be able to read all mail already in {owner}'s mailbox.")
        if "send_as" in kinds:
            parts.append(f"{who} will be able to send email that appears to come from {owner}.")
        return " ".join(parts) + f" This lasts until {until}, if the request is approved."
    parts = []
    if "full_access" in kinds:
        parts.append(f"{name} will be able to read all mail already in your mailbox.")
    if "send_as" in kinds:
        parts.append(f"{name} will be able to send email that appears to come from you.")
    return " ".join(parts) + f" This lasts until {until}."


def _access_subject(person: Person, owner: Optional[Person] = None, for_requester: bool = True) -> str:
    if owner is not None:
        if not for_requester:
            return f"Give {person.name} access to {owner.name}'s mailbox"[:MAX_SUBJECT_LENGTH]
        return f"Access to {owner.name}'s mailbox"[:MAX_SUBJECT_LENGTH]
    return f"Give {person.name} access to my mailbox"[:MAX_SUBJECT_LENGTH]


def _access_description(
    person: Person, kinds: list[str], times: Times, zone: str, owner: Optional[Person] = None, for_requester: bool = True,
) -> str:
    start = "now" if times.starts_now else f"from {format_moment(times.starts_at, zone)}"
    words = " and ".join(ACCESS_LABELS[k] for k in kinds)
    if owner is not None:
        who = "me" if for_requester else f"{person.name} ({person.mail})"
        return (
            f"Please give {who} {words} on {owner.name}'s mailbox ({owner.mail}) {start} until {format_moment(times.ends_at, zone)}. "
            "This is someone else's mailbox, so it needs approval from the mailbox owner or IT Support."
        )
    return f"Please give {person.name} ({person.mail}) {words} on my mailbox {start} until {format_moment(times.ends_at, zone)}."


# ---- Several changes on one form (#397) -----------------------------------------------------------------------------
#
# Both forms (this portal's and the agent's Set up mailbox change card, app/agent_mailbox.py) are a table of rows. Every row gets
# every check below, in this order, and nothing is written until all of them pass:
#   1. the row's own checks (`_check_forwarding_row` and `_check_access_row` here; the agent's reader is in app/agent_mailbox.py and
#      calls the same shared functions): the people, the times, the locks, the loop check and the overlap check against what the
#      mailbox already has;
#   2. `check_rows_together`: the overlap and loop rules between the rows of the same form (two rows are not in the database yet);
#   3. the confirmations (`warnings_for`): keep-a-copy off, and always for Full access and Send As.
# `group_rows` then groups the rows into requests by (mailbox owner, From, To); the caller writes one request for each group.

MAX_ROWS = 10  # the most rows one form holds
MAX_FIELD = 200  # the longest text a row's field is read as
TOO_MANY_ROWS = f"A form can have at most {MAX_ROWS} rows. Put the rest in another request"
NO_ROWS = "Add at least one row"


@dataclass
class RowSpec:
    """One row after its checks: who, what, and when, all fetched again from the directory. `own` is the signed-in person's own mailbox
    (the portal's Mine). `number` is its place on the form, from 1, for the words of a refusal."""

    number: int
    owner: Person
    own: bool
    person: Person
    kinds: list[str]
    times: Times
    keep_copy: bool = True
    for_requester: bool = True
    confirmed: bool = False  # the confirmation this row needs (keep-a-copy off, or access) was given


@dataclass
class RequestGroup:
    """The rows of one request: the same mailbox owner and the same window."""

    owner: Person
    own: bool
    times: Times
    rows: list[RowSpec] = field(default_factory=list)


def in_row(error: MailboxFormError, number: int, total: int) -> MailboxFormError:
    """The same refusal for row `number`: worded "Row 2: ..." when the form has several rows (the words of a one-row form stay as they
    were). `row` says which row to clear when the person has to be chosen again."""
    if total > 1:
        error = type(error)(f"Row {number}: {error}")
    error.row = number
    return error


def _same_mailbox(a: Person, b: Person) -> bool:
    return a.mail.strip().lower() == b.mail.strip().lower() or bool(a.object_id and a.object_id == b.object_id)


def _overlap(a: Times, b: Times) -> bool:
    return a.starts_at < b.ends_at and b.starts_at < a.ends_at


def _loops(session: Session, a: RowSpec, b: RowSpec) -> bool:
    """Whether row `b` sends the mail that row `a` forwards to its person back to the owner of row `a`: `b` forwards the mailbox of a's
    person to (any address of) a's owner. The same test as `_forwards_back` makes against the database."""
    if "forwarding" not in a.kinds or "forwarding" not in b.kinds or not _overlap(a.times, b.times):
        return False
    if not _same_mailbox(b.owner, a.person):
        return False
    owner_addresses = identity.addresses_of(session, a.owner.mail) | {a.owner.mail.strip().lower()}
    return b.person.mail.strip().lower() in owner_addresses or bool(b.person.object_id and b.person.object_id == a.owner.object_id)


def _whose(spec: RowSpec) -> str:
    return "your" if spec.own else f"{spec.owner.name}'s"


def check_rows_together(session: Session, specs: list[RowSpec]) -> None:
    """The overlap and loop rules between the rows of one form: what `_overlapping` and `_forwards_back` do against the database,
    for rows that are not in it yet. Two rows overlap when they are about the same mailbox, ask for the same thing (forwarding; or
    the same access for the same person) and their times share any moment; a loop is two forwarding rows sending each other's mail
    back. Raises MailboxFormError naming both rows."""
    for position, a in enumerate(specs):
        for b in specs[position + 1:]:
            pair = f"Rows {a.number} and {b.number}"
            if _same_mailbox(a.owner, b.owner) and _overlap(a.times, b.times):
                if "forwarding" in a.kinds and "forwarding" in b.kinds:
                    raise in_row(MailboxFormError(
                        f"{pair} both forward {_whose(a)} mail for some of the same time. Choose times that do not overlap"
                    ), b.number, 1)
                for kind in sorted((set(a.kinds) & set(b.kinds)) - {"forwarding"}):
                    if a.person.mail.strip().lower() == b.person.mail.strip().lower():
                        raise in_row(MailboxFormError(
                            f"{pair} both give {a.person.name} {ACCESS_LABELS[kind]} on {_whose(a)} mailbox for some of the same time. "
                            "Choose times that do not overlap"
                        ), b.number, 1)
            if _loops(session, a, b) or _loops(session, b, a):
                raise in_row(MailboxFormError(
                    f"{pair} would create a loop: each forwards the other's mail back during the same time"
                ), b.number, 1)


def lock_rows(session: Session, addresses: list[str]) -> None:
    """The locks of the mailboxes a row touches, in one fixed order: two forms for the same mailboxes (a double click, two tabs, two
    agents) take turns (#325)."""
    for address in sorted({a.strip().lower() for a in addresses}):
        lock_owner(session, address)


def group_rows(specs: list[RowSpec]) -> list[RequestGroup]:
    """The requests the rows make: rows with the same mailbox owner, From and To are one request (several people in one window); a
    different window, or a different owner, is another. In the order of each group's first row."""
    groups: dict[tuple, RequestGroup] = {}
    for spec in specs:
        key = (spec.owner.mail.strip().lower(), spec.times.starts_at, spec.times.ends_at)
        if key not in groups:
            groups[key] = RequestGroup(owner=spec.owner, own=spec.own, times=spec.times)
        groups[key].rows.append(spec)
    return list(groups.values())


@dataclass
class Prepared:
    """A form that passed every check except the confirmations, and the requests it would make."""

    specs: list[RowSpec]
    groups: list[RequestGroup]
    zone: str
    warnings: list[tuple[int, str, str]] = field(default_factory=list)  # (row number, "copy" or "access", the words)


def warnings_for(specs: list[RowSpec], zone: str) -> list[tuple[int, str, str]]:
    """The confirmations the rows need, in the words of the old modal: keep-a-copy off for forwarding, and always for Full access and
    Send As. A row that was confirmed is left out."""
    found = []
    for spec in specs:
        if spec.confirmed:
            continue
        until = format_moment(spec.times.ends_at, zone)
        owner = None if spec.own else spec.owner.name
        if spec.kinds == ["forwarding"]:
            if not spec.keep_copy:
                found.append((spec.number, "copy", copy_off_warning(spec.person.name, until, owner)))
        else:
            found.append((
                spec.number, "access",
                access_warning(spec.person.name, spec.kinds, until, owner, None if spec.for_requester else spec.person.name),
            ))
    return found


def warning_error(found: list[tuple[int, str, str]], total: int) -> MailboxFormError:
    """The refusal for rows that were not confirmed: every row's warning in one."""
    text = " ".join((f"Row {n}: {words}" if total > 1 else words) for n, _, words in found)
    return ConfirmNoCopy(text) if all(kind == "copy" for _, kind, _ in found) else ConfirmAccess(text)


def prepare(
    session: Session, user: User, request_type: RequestType, rows: list[ForwardingForm], now: Optional[datetime] = None,
) -> Prepared:
    """Every check for every row, then the groups: nothing written, nothing confirmed. Raises MailboxFormError (`row` says which row
    caused it). The check page shows this; `submit_rows` writes it."""
    forwarding = request_type.mailbox_action == "forwarding"
    if request_type.mailbox_action not in (*ACCESS_ACTIONS, "forwarding") or not is_enabled():
        raise MailboxFormError(NOT_AVAILABLE if forwarding else ACCESS_NOT_AVAILABLE)
    if not rows:
        raise MailboxFormError(NO_ROWS)
    if len(rows) > MAX_ROWS:
        raise MailboxFormError(TOO_MANY_ROWS)
    now = now or datetime.now(timezone.utc)  # one moment for every row, so rows that all start Now share a start and group together
    people = []
    for number, form in enumerate(rows, 1):
        try:
            people.append(_people_of_row(session, user, request_type, form, forwarding))
        except MailboxFormError as error:
            raise in_row(error, number, len(rows))
    # Every mailbox the form touches is locked in one fixed order before any time or overlap is looked at: two forms for the same
    # mailboxes (a double click, two tabs) take turns and cannot wait on each other (#325).
    lock_rows(session, [m for p in people for m in ((p.owner or _myself(user)).mail, p.person.mail)])
    specs = []
    for number, (form, who) in enumerate(zip(rows, people), 1):
        try:
            specs.append(
                _check_forwarding_row(session, user, form, who, now, number) if forwarding
                else _check_access_row(session, user, form, who, now, number)
            )
        except MailboxFormError as error:
            raise in_row(error, number, len(rows))
    check_rows_together(session, specs)
    zone = zone_for_user(session, user)
    return Prepared(specs, group_rows(specs), zone, warnings_for(specs, zone))


def submit_rows(
    session: Session, user: User, request_type: RequestType, rows: list[ForwardingForm], now: Optional[datetime] = None,
) -> list[Ticket]:
    """Checks every row (`prepare`), insists on the confirmations (ConfirmNoCopy or ConfirmAccess, with every row's warning), and raises
    one request for each group of rows (self-triaged; someone else's mailbox goes through approval, once for each request), linked to
    each other as related tickets. Raises MailboxFormError with nothing written. Does not commit; on any refusal the caller rolls back."""
    prepared = prepare(session, user, request_type, rows, now)
    if prepared.warnings:
        raise warning_error(prepared.warnings, len(rows))
    try:
        tickets = [_write_group(session, user, request_type, group, prepared.zone) for group in prepared.groups]
    except RaiseError as error:
        raise MailboxFormError(str(error))
    except MailboxChangeError as error:
        log.warning("mailbox change refused for %s: %s", user.email, error)  # the detail is for the log, not the requester
        raise MailboxFormError("This request could not be set up right now. Please contact IT Support.")
    link_requests(session, tickets)
    return tickets


def link_requests(session: Session, tickets: list[Ticket]) -> None:
    """The requests one form made are related tickets of each other (the plain link, `RelatedTicket`; the later ticket is the newer
    one, as when a closed ticket is followed up), so each page shows the others."""
    session.flush()
    for later_index, later_ticket in enumerate(tickets):
        for earlier in tickets[:later_index]:
            session.add(RelatedTicket(ticket_id=later_ticket.id, related_ticket_id=earlier.id))
    session.flush()


def _names(people: list[str]) -> str:
    unique = list(dict.fromkeys(people))
    return unique[0] if len(unique) == 1 else ", ".join(unique[:-1]) + " and " + unique[-1]


def _write_group(session: Session, user: User, request_type: RequestType, group: RequestGroup, zone: str) -> Ticket:
    """One request for one group of rows: the ticket (raised like any portal request) and a change for each person and kind."""
    forwarding = request_type.mailbox_action == "forwarding"
    owner = None if group.own else group.owner
    single = len(group.rows) == 1
    first = group.rows[0]
    names = _names([r.person.name for r in group.rows])
    if forwarding:
        if single:
            subject = _subject(first.person, owner)
        else:
            subject = (f"Forward {owner.name}'s mail to {names}" if owner is not None else f"Forward my mail to {names}")[:MAX_SUBJECT_LENGTH]
        description = "\n".join(_description(r.person, group.times, zone, r.keep_copy, owner) for r in group.rows)
    else:
        if single:
            subject = _access_subject(first.person, owner, first.for_requester)
        elif owner is not None:
            asking = all(r.for_requester for r in group.rows)
            subject = (f"Access to {owner.name}'s mailbox" if asking else f"Give {names} access to {owner.name}'s mailbox")[:MAX_SUBJECT_LENGTH]
        else:
            subject = f"Give {names} access to my mailbox"[:MAX_SUBJECT_LENGTH]
        description = "\n".join(_access_description(r.person, r.kinds, group.times, zone, owner, r.for_requester) for r in group.rows)

    def write_changes(ticket: Ticket) -> None:
        for row in group.rows:
            for kind in row.kinds:
                create_mailbox_change(
                    session, ticket, kind=kind, owner_address=group.owner.mail, target_address=row.person.mail,
                    starts_at=group.times.starts_at, ends_at=group.times.ends_at, created_by=user.email,
                    owner_object_id=group.owner.object_id, target_object_id=row.person.object_id,
                    keep_copy=row.keep_copy if kind == "forwarding" else True, before_triage=owner is not None,
                )

    ticket = raise_ticket(
        session, user, subject=subject, description=description, request_type=request_type,
        after_create=write_changes if owner is not None else None,
    )
    session.flush()
    if owner is not None:
        finish_on_behalf(session, ticket)
    else:
        write_changes(ticket)
    return ticket


def submit_forwarding(
    session: Session, user: User, request_type: RequestType, form: ForwardingForm, now: Optional[datetime] = None,
) -> Ticket:
    """One row of forwarding: `submit_rows` for a form with a single row. Raises MailboxFormError (ConfirmNoCopy for the warning) with
    nothing written. Does not commit."""
    if request_type.mailbox_action != "forwarding":
        raise MailboxFormError(NOT_AVAILABLE)
    return submit_rows(session, user, request_type, [form], now)[0]


def submit_access(
    session: Session, user: User, request_type: RequestType, form: AccessForm, now: Optional[datetime] = None,
) -> Ticket:
    """One row of access (Full access, Send As, or both): `submit_rows` for a form with a single row. Raises MailboxFormError
    (ConfirmAccess for the warning) with nothing written. Does not commit."""
    if request_type.mailbox_action not in ACCESS_ACTIONS:
        raise MailboxFormError(ACCESS_NOT_AVAILABLE)
    return submit_rows(session, user, request_type, [form], now)[0]


def _person_of_row(session: Session, user: User, owner: Optional[Person], form: ForwardingForm) -> Person:
    """Who it goes to or is given to: the person picked, fetched again; for someone else's mailbox with none picked, the requester."""
    if owner is not None and not form.target_object_id.strip():
        return _myself(user)
    try:
        return resolve(session, user, form.target_object_id)
    except DirectoryError as error:
        raise TargetRefused(str(error))


@dataclass
class _People:
    """A row's people, fetched again, before any time or lock: `owner` is None for the signed-in person's own mailbox."""

    owner: Optional[Person]
    person: Person
    kinds: list[str]
    for_requester: bool = True


def _people_of_row(session: Session, user: User, request_type: RequestType, form: ForwardingForm, forwarding: bool) -> _People:
    """The first of a row's checks, in the order they always had: whose mailbox, who it goes to, that it is not the owner, and (access)
    which permissions. Nothing is locked or written."""
    owner = _owner_of(session, user, request_type, form)
    person = _person_of_row(session, user, owner, form)
    if owner is not None and person.mail == owner.mail:
        raise TargetRefused(
            "The mail cannot go to the person whose mailbox it is. Choose someone else." if forwarding
            else "The access cannot go to the person whose mailbox it is. Choose someone else."
        )
    if forwarding:
        return _People(owner, person, ["forwarding"])
    kinds = [kind for kind, chosen in (("full_access", form.full_access), ("send_as", form.send_as)) if chosen]
    if not kinds:
        raise MailboxFormError("Choose Full access, Send As, or both")
    return _People(owner, person, kinds, for_requester=owner is None or person.mail in identity.requester_emails(user))


def _check_forwarding_row(
    session: Session, user: User, form: ForwardingForm, people: _People, now: datetime, number: int,
) -> RowSpec:
    """The rest of one row of forwarding, once the locks are held: the times, the loop and the overlap. The confirmation is the caller's."""
    owner, person = people.owner, people.person
    times = read_times(session, user, form, now)
    owner_party = owner or _myself(user)
    if _forwards_back(session, owner_party, identity.requester_emails(user) if owner is None else set(), person, times):
        mine = owner is None
        raise MailboxFormError(
            f"{person.name}'s mail is already forwarded to {'you' if mine else owner_party.name} during that time, so this would create a loop."
        )
    if _overlapping(session, owner_party.mail, times, "forwarding"):
        raise MailboxFormError(
            (f"{owner.name}'s mail already has forwarding set up for some of that time. Choose times that do not overlap, or ask IT Support"
             if owner is not None else
             "You already have forwarding set up for some of that time. Cancel or stop it on its request page first, or choose times that do not overlap")
        )
    return RowSpec(
        number=number, owner=owner_party, own=owner is None, person=person, kinds=["forwarding"], times=times, keep_copy=form.keep_copy,
        confirmed=form.confirm_no_copy,
    )


def _check_access_row(
    session: Session, user: User, form: AccessForm, people: _People, now: datetime, number: int,
) -> RowSpec:
    """The rest of one row of access, once the locks are held: the times and the overlap for each permission. The confirmation (always)
    is the caller's."""
    owner, person = people.owner, people.person
    times = read_times(session, user, form, now, what="Access")
    owner_party = owner or _myself(user)
    for kind in people.kinds:
        if _overlapping(session, owner_party.mail, times, kind, person.mail):
            raise MailboxFormError(
                (f"{'You already have' if people.for_requester else person.name + ' already has'} {ACCESS_LABELS[kind]} on {owner.name}'s mailbox for some "
                 "of that time. Cancel or stop it on its request page first, or choose times that do not overlap")
                if owner is not None else
                f"{person.name} already has {ACCESS_LABELS[kind]} on your mailbox for some of that time. Cancel or stop it on its "
                "request page first, or choose times that do not overlap"
            )
    return RowSpec(
        number=number, owner=owner_party, own=owner is None, person=person, kinds=people.kinds, times=times,
        for_requester=people.for_requester, confirmed=form.confirm_access,
    )


# ---- The request page ---------------------------------------------------------------------------------------------

STATE_LABELS = {
    MAILBOX_SCHEDULED: ("Scheduled", "blue"),
    MAILBOX_APPLYING: ("Starting", "blue"),
    MAILBOX_ACTIVE: ("On", "green"),
    MAILBOX_REMOVING: ("Stopping", "blue"),
    MAILBOX_ENDED: ("Stopped", "gray"),
    MAILBOX_CANCELLED: ("Cancelled", "gray"),
}


@dataclass
class ChangeView:
    heading: str
    change_id: int = 0
    rows: list[tuple[str, str]] = field(default_factory=list)
    state: str = ""
    tone: str = "gray"
    line: str = ""
    can_cancel: bool = False
    can_stop: bool = False
    # What the stop step says (it differs per kind: forwarding stops "forwarding", the others remove the access).
    stop_summary: str = "Stop forwarding now"
    stop_text: str = "Stop now? Your mail goes back to arriving only in your own mailbox. IT Support will confirm by email when it has stopped."
    stop_button: str = "Yes, stop forwarding"
    cancel_summary: str = "Cancel this request"
    cancel_text: str = "Cancel before it starts? Nothing will be changed on your mailbox."


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


HEADINGS = {"forwarding": "Forwarding my mail", "full_access": "Full access to my mailbox", "send_as": "Send As on my mailbox"}


def _described(session: Session, address: str) -> str:
    person = identity.person_for_address(session, address)
    return f"{person.display_name} ({address})" if person is not None and person.display_name else address


def _view_of(session: Session, change: MailboxChange, user: User, now: datetime, ticket: Optional[Ticket] = None) -> ChangeView:
    zone = zone_for_user(session, user)
    person = identity.person_for_address(session, change.target_address)
    target = f"{person.display_name} ({change.target_address})" if person is not None and person.display_name else change.target_address
    phase = failed_phase(change)
    on_behalf = change.owner_address not in identity.requester_emails(user, session)  # someone else's mailbox (#311)
    owner_name = identity.person_for_address(session, change.owner_address)
    owner_name = owner_name.display_name if owner_name is not None and owner_name.display_name else change.owner_address
    declined = ticket is not None and change.state == MAILBOX_CANCELLED and was_declined(session, ticket)
    waiting_for_approval = on_behalf and ticket is not None and ticket.status == TicketStatus.AWAITING_APPROVAL and change.state == MAILBOX_SCHEDULED
    box = f"{owner_name}'s mailbox" if on_behalf else "your mailbox"
    if declined:
        label, tone = "Declined", "red"
    elif waiting_for_approval:
        label, tone = "Waiting for approval", "blue"
    elif change.state == MAILBOX_FAILED:
        # A failed removal is the team's to fix and the requester is told nothing until it is: the change still reads as stopping.
        label, tone = ("Could not be set up", "red") if phase == "start" else ("Stopping", "blue")
    else:
        label, tone = STATE_LABELS.get(change.state, (change.state.replace("_", " ").capitalize(), "gray"))
    starts, ends = format_moment(change.starts_at, zone), format_moment(change.ends_at, zone)
    result = ChangeView(heading=HEADINGS.get(change.kind, "Mailbox change"), change_id=change.id or 0, state=label, tone=tone)
    if on_behalf:
        result.heading = {
            "forwarding": f"Forwarding {owner_name}'s mail", "full_access": f"Full access to {owner_name}'s mailbox",
            "send_as": f"Send As on {owner_name}'s mailbox",
        }.get(change.kind, "Mailbox change")
    if change.kind == "forwarding":
        result.rows = ([("Mailbox", _described(session, change.owner_address))] if on_behalf else []) + [
            ("Forwarded to", target),
            (
                f"A copy in {owner_name}'s mailbox" if on_behalf else "A copy in my mailbox",
                "Kept" if change.keep_copy else ("Not kept: their mail goes only to the other person" if on_behalf else "Not kept: my mail goes only to them"),
            ),
            ("From", starts), ("Until", ends),
        ]
        if on_behalf:
            result.stop_text = f"Stop now? {owner_name}'s mail goes back to arriving only in their own mailbox. IT Support will confirm by email when it has stopped."
    else:
        word = ACCESS_LABELS.get(change.kind, "Access")
        result.rows = ([("Mailbox", _described(session, change.owner_address))] if on_behalf else []) + [("Given to", target), ("From", starts), ("Until", ends)]
        result.stop_summary = f"Remove {word} now"
        holder = "you" if on_behalf and person is not None and identity.requester_emails(user, session) & {change.target_address} else (
            person.display_name if person is not None and person.display_name else change.target_address
        )
        result.stop_text = (
            f"Remove {word} now? {holder} will no longer have it. IT Support will confirm by email when it has been removed."
        )
        result.stop_button = f"Yes, remove {word}"
        result.cancel_summary = f"Cancel {word}"
    if on_behalf:
        result.cancel_text = f"Cancel before it starts? Nothing will be changed on {owner_name}'s mailbox."
    noun = "forwarding" if change.kind == "forwarding" else "access"
    if declined:
        result.line = DECLINED_LINE
    elif waiting_for_approval:
        result.line = (
            f"This needs approval first. It will start at {starts} or, if it is approved after that, at the next check once it is "
            f"approved, and end at {ends}."
        )
    elif change.state in (MAILBOX_SCHEDULED, MAILBOX_APPLYING):
        result.line = f"This will start at {starts} and end at {ends}."
    elif change.state == MAILBOX_ACTIVE:
        result.line = f"This is on now and ends at {ends}."
    elif change.state == MAILBOX_ENDED:
        result.line = f"This has stopped. {box[0].upper() + box[1:]} is back to normal."
    elif change.state == MAILBOX_CANCELLED:
        result.line = "This was cancelled. Nothing was changed on the mailbox."
    elif change.state == MAILBOX_FAILED and phase == "start":
        result.line = "IT Support could not set this up. Nothing was changed on the mailbox, and the team has been told."
    else:
        result.line = f"This {noun} is being stopped."
    # A request still waiting for approval is taken back with Withdraw (which ends the approval), not with Cancel.
    result.can_cancel = change.state == MAILBOX_SCHEDULED and _aware(change.starts_at) > now and not waiting_for_approval
    result.can_stop = change.state == MAILBOX_ACTIVE
    return result


def filled_again(session: Session, user: User, ticket: Ticket) -> Optional[ForwardingForm]:
    """The form for "Make a new request" on a finished mailbox request (#363): the same kind, whose mailbox, the same person and
    the copy setting, with the times left blank for the person to choose. Read from the requester's own request, never from the
    address; the person is only an object id, fetched again when the form is sent like on any form. None for a ticket that is not
    the signed-in requester's or has no mailbox change."""
    if not identity.is_requester(ticket, user):
        return None
    changes = changes_for_ticket(session, ticket)
    if not changes:
        return None
    first = changes[0]
    kinds = {c.kind for c in changes}
    on_behalf = first.owner_address not in identity.requester_emails(user, session)
    common = dict(
        whose=OTHER if on_behalf else MINE,
        owner_object_id=(first.owner_object_id or "") if on_behalf else "",
        owner_name=_plain_name(session, first.owner_address) if on_behalf else "",
        start_mode=NOW, start_date="", end_date="",
    )
    if kinds & set(ACCESS_ACTIONS):
        if "forwarding" in kinds:
            return None
        return AccessForm(
            **common, target_object_id=first.target_object_id or "", target_name=_plain_name(session, first.target_address),
            full_access="full_access" in kinds, send_as="send_as" in kinds,
        )
    return ForwardingForm(
        **common, target_object_id=first.target_object_id or "", target_name=_plain_name(session, first.target_address),
        keep_copy=first.keep_copy,
    )


def _plain_name(session: Session, address: str) -> str:
    person = identity.person_for_address(session, address)
    return person.display_name if person is not None and person.display_name else address


def ended_line(session: Session, ticket: Ticket) -> str:
    """"This change has ended..." for a request an agent has reopened after every change ended (#363), else nothing."""
    return ENDED_LINE if ticket.status not in (TicketStatus.RESOLVED, TicketStatus.CLOSED) and has_ended(session, ticket) else ""


def views(session: Session, ticket: Ticket, user: User, now: Optional[datetime] = None) -> list[ChangeView]:
    """The mailbox changes this request made, in plain words for its requester, oldest first (one for forwarding; Full access and
    Send As asked together are two, each with its own state and buttons). Empty for any other ticket (and for the incident raised
    for a failed removal, which is the team's, not the requester's). Only the requester sees them, for their own mailbox or, with
    approval, someone else's (#311)."""
    now = now or datetime.now(timezone.utc)
    if not identity.is_requester(ticket, user):
        return []  # the owner of a mailbox that someone else asked about is told by email, and has no page for it
    return [_view_of(session, change, user, now, ticket) for change in changes_for_ticket(session, ticket)]


def approval_note(session: Session, ticket: Ticket) -> str:
    """What the request page says about who can approve a request for someone else's mailbox while it waits (#311): the owner or an IT
    approver, either one; or, when the owner has no account in the app, that only the IT approvers decide. Empty for any other ticket."""
    address = mailbox_owner_address(session, ticket)
    if address is None or ticket.status != TicketStatus.AWAITING_APPROVAL:
        return ""
    person = identity.person_for_address(session, address)
    name = person.display_name if person is not None and person.display_name else address
    if mailbox_owner_voter(session, ticket) is not None:
        return f"{name}, the owner of the mailbox, or an IT approver can approve this. Either one is enough."
    return f"{name} does not have an account in this app, so they cannot vote: only the IT approvers decide this request."


def view(session: Session, ticket: Ticket, user: User, now: Optional[datetime] = None) -> Optional[ChangeView]:
    """The first of `views`, or None."""
    found = views(session, ticket, user, now)
    return found[0] if found else None


def approval_summary(session: Session, ticket: Ticket) -> str:
    """What a voter is told about a request for someone else's mailbox (#311), on the vote page, the approvals list and the card: whose
    mailbox, what, and when. Empty for any other ticket."""
    changes = changes_for_ticket(session, ticket)
    address = mailbox_owner_address(session, ticket)
    if address is None or not changes:
        return ""
    owner = identity.person_for_address(session, address)
    name = owner.display_name if owner is not None and owner.display_name else address
    what = " and ".join(sorted({ACCESS_LABELS.get(c.kind, "mail forwarding") if c.kind != "forwarding" else "mail forwarding" for c in changes}))
    first = changes[0]
    zone = zone_for_user(session, owner) if owner is not None else "UTC"
    if first.target_address.strip().lower() not in identity.addresses_of(session, ticket.requester_email):
        grantee = identity.person_for_address(session, first.target_address)  # asked for a third person (#325): say who gets it
        what += f" for {grantee.display_name if grantee is not None and grantee.display_name else first.target_address}"
    people = list(dict.fromkeys(c.target_address.strip().lower() for c in changes))
    if len(people) > 1:  # several people on one request (#397): the approver is told about every one of them
        lines = "; ".join(
            f"{_plain_name(session, a)}: {' and '.join(sorted(KIND_NAMES.get(c.kind, c.kind) for c in changes if c.target_address.strip().lower() == a))}"
            for a in people
        )
        what = f"{what} for several people ({lines})"
    return (
        f"This is about {name}'s mailbox ({address}): {what}, from {format_moment(first.starts_at, zone)} until "
        f"{format_moment(first.ends_at, zone)}. {name} is told once, when it is set up, whoever approves it."
    )


# ---- Reading the form, and the check page (#397) ---------------------------------------------------------------------------


def _at(values: dict[str, list[str]], name: str, index: int, default: str = "") -> str:
    found = values.get(name) or []
    return found[index][:MAX_FIELD] if index < len(found) else default  # a field is never long


def read_rows(access: bool, values: dict[str, list[str]]) -> list[ForwardingForm]:
    """The rows of the form from the lists it posts (one entry for each row, in the same order for every field). A field that is
    missing, or shorter than the others, reads as blank (never as another row's value). Whose mailbox is "other" only when it says
    so; the copy is on only for "1" or "on"; the access is Full access, Send As or both. Strings as typed: the checks are `prepare`'s."""
    count = min(max((len(v) for v in values.values()), default=0), MAX_ROWS + 1)  # one over, so the form says it is too many
    rows: list[ForwardingForm] = []
    for i in range(max(count, 1)):
        common = dict(
            target_object_id=_at(values, "target_object_id", i).strip(), target_name=_at(values, "target_name", i).strip(),
            whose=OTHER if _at(values, "whose", i) == OTHER else MINE, owner_object_id=_at(values, "owner_object_id", i).strip(),
            owner_name=_at(values, "owner_name", i).strip(), keep_copy=_at(values, "keep_copy", i) in ("1", "on"),
            start_mode=LATER if _at(values, "start_mode", i) == LATER else NOW, start_date=_at(values, "start_date", i),
            start_time=_at(values, "start_time", i), end_date=_at(values, "end_date", i), end_time=_at(values, "end_time", i),
        )
        if access:
            chosen = _at(values, "access", i)
            rows.append(AccessForm(**common, full_access=chosen in ("full_access", "both"), send_as=chosen in ("send_as", "both")))
        else:
            rows.append(ForwardingForm(**common))
    return rows


def fingerprint(rows: list[ForwardingForm]) -> str:
    """What the check page was shown for: every field of every row. Confirm posts it back, and the server accepts the confirmation only
    when the rows still hold the same values, so a row changed after the check (the copy turned off, another person or access) is
    checked and warned about again."""
    import hashlib

    parts = []
    for row in rows:
        parts.extend((
            row.whose, row.owner_object_id.strip().lower(), row.target_object_id.strip().lower(), str(bool(row.keep_copy)), row.start_mode,
            row.start_date, row.start_time, row.end_date, row.end_time, str(getattr(row, "full_access", "")), str(getattr(row, "send_as", "")), "|",
        ))
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def confirmed_rows(rows: list[ForwardingForm]) -> list[ForwardingForm]:
    """The rows as the person confirmed them on the check page: the warnings it showed (keep-a-copy off; access) are agreed to."""
    for row in rows:
        row.confirm_no_copy = True
        if isinstance(row, AccessForm):
            row.confirm_access = True
    return rows


def forget_person(rows: list[ForwardingForm], error: MailboxFormError) -> None:
    """A refused person (or owner) is forgotten in their row, so the form asks for them again."""
    index = (error.row or 1) - 1
    if index >= len(rows):
        return
    if isinstance(error, TargetRefused):
        rows[index].target_object_id = rows[index].target_name = ""
    if isinstance(error, OwnerRefused):
        rows[index].owner_object_id = rows[index].owner_name = ""


def check_view(prepared: Prepared) -> dict:
    """What the check page shows: for each request the form would make, whose mailbox and when, and for each change who gets what."""
    zone = prepared.zone
    groups = []
    for group in prepared.groups:
        groups.append({
            "owner": group.owner, "own": group.own, "start": "now" if group.times.starts_now else format_moment(group.times.starts_at, zone),
            "end": format_moment(group.times.ends_at, zone),
            "rows": [
                {"number": r.number, "person": r.person, "what": " and ".join(ACCESS_LABELS.get(k, "Forward mail") for k in r.kinds)}
                for r in group.rows
            ],
        })
    return {"groups": groups, "warnings": prepared.warnings}


def set_up_together(session: Session, ticket: Ticket) -> int:
    """How many requests the form that made this one made in all (itself included): the mailbox requests it is related to, raised by
    the same person. 1 for a request on its own."""
    related = session.exec(
        select(Ticket).join(
            RelatedTicket,
            or_(
                and_(RelatedTicket.ticket_id == ticket.id, RelatedTicket.related_ticket_id == Ticket.id),
                and_(RelatedTicket.related_ticket_id == ticket.id, RelatedTicket.ticket_id == Ticket.id),
            ),
        ).where(Ticket.requester_email == ticket.requester_email, Ticket.id.in_(select(MailboxChange.ticket_id)))
    ).all()
    return 1 + len(related)
